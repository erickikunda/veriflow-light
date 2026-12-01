"""Loopback-only HTTP server for the console: one-time token, read-only GET routes."""

import hmac
import ipaddress
import re
import secrets
import socket
import sqlite3
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlencode, urlsplit

from veriflow.console import views
from veriflow.console.data import StateReader
from veriflow.domain import VeriFlowError
from veriflow.reports import render_report

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
}
# A rendered HTML report is a whole document; it gets no script and no network.
REPORT_POLICY = "default-src 'none'; style-src 'unsafe-inline'; sandbox"
REPORT_FORMATS = {
    "html": ("text/html; charset=utf-8", None),
    "markdown": ("text/plain; charset=utf-8", None),
    "json": ("application/json", None),
    "scan-csv": ("text/csv; charset=utf-8", "scan.csv"),
    "candidates-csv": ("text/csv; charset=utf-8", "candidates.csv"),
}
ROUTES = [
    (re.compile(r"/"), "overview"),
    (re.compile(r"/scans"), "scans"),
    (re.compile(r"/scans/([0-9a-f-]{36})"), "scan"),
    (re.compile(r"/scans/([0-9a-f-]{36})/log"), "log"),
    (re.compile(r"/candidates/([0-9a-f-]{36})"), "candidate"),
    (re.compile(r"/reports/([0-9a-f]{64})"), "report"),
    (re.compile(r"/attempts/([0-9a-f-]{36})/sarif"), "sarif"),
    (re.compile(r"/insights"), "insights"),
    (re.compile(r"/principals"), "principals"),
]


def loopback_address(host):
    """The address to bind; anything that is not a loopback address is refused."""
    if host == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is None or not address.is_loopback:
        raise VeriFlowError("The console listens on loopback only: 127.0.0.1, ::1 or localhost")
    return str(address)


class Response(Exception):
    def __init__(self, status, body, content_type="text/html; charset=utf-8", headers=None):
        super().__init__(status)
        self.status, self.body, self.content_type = status, body, content_type
        self.headers = headers or {}


class Console:
    """Owns the reader, the token and the listening socket; serve() blocks until close()."""

    def __init__(self, root, host="127.0.0.1", port=8765, token=None):
        self.reader = StateReader(root)
        self.host = loopback_address(host)
        self.token = token or secrets.token_urlsafe(32)
        family = socket.AF_INET6 if ":" in self.host else socket.AF_INET

        class Server(ThreadingHTTPServer):
            address_family = family
            daemon_threads = True

        console = self

        class Handler(ConsoleHandler):
            owner = console

        self.httpd = Server((self.host, port), Handler)
        self.port = self.httpd.server_address[1]
        self.cookie = f"vfconsole_{self.port}"
        names = ["[::1]", "localhost"] if family == socket.AF_INET6 else ["127.0.0.1", "localhost"]
        self.allowed_hosts = {f"{name}:{self.port}" for name in names}

    @property
    def base_url(self):
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{host}:{self.port}"

    @property
    def url(self):
        return f"{self.base_url}/?{urlencode({'token': self.token})}"

    def serve(self):
        self.httpd.serve_forever(poll_interval=0.5)

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def valid(self, presented):
        return isinstance(presented, str) and hmac.compare_digest(
            presented.encode(), self.token.encode()
        )


class ConsoleHandler(BaseHTTPRequestHandler):
    owner: Console
    server_version = "VeriFlowConsole"
    sys_version = ""

    def log_message(self, format, *args):
        # Request lines can carry the one-time token; nothing is logged.
        pass

    def refuse_method(self):
        self.reply(
            Response(405, b"Method not allowed: the console is read-only\n", "text/plain"),
            {"Allow": "GET, HEAD"},
        )

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = refuse_method

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        try:
            response = self.route()
        except Response as response_:
            response = response_
        except VeriFlowError as exc:
            response = self.page_response(500, "Error", views.message("Error", str(exc)), "")
        except sqlite3.Error:
            response = self.page_response(
                500,
                "Database unavailable",
                views.message(
                    "Database unavailable",
                    "The state database could not be read. It may be locked, damaged, or use an "
                    "older schema; back it up and run veriflow init.",
                ),
                "",
            )
        except Exception:
            response = self.page_response(
                500, "Error", views.message("Error", "The page could not be rendered."), ""
            )
        self.reply(response, head=head)

    def reply(self, response, extra=None, head=False):
        self.send_response(response.status)
        headers = {**SECURITY_HEADERS, **response.headers, **(extra or {})}
        headers["Content-Type"] = response.content_type
        headers["Content-Length"] = str(len(response.body))
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        if not head:
            self.wfile.write(response.body)

    def context(self):
        return {"root": str(self.owner.reader.root), "schema": self.owner.reader.schema()}

    def page_response(self, status, title, body, active, context=None):
        try:
            context = context or self.context()
        except Exception:
            context = {
                "root": str(self.owner.reader.root),
                "schema": {"current": True, "recorded": None, "expected": None},
            }
        return Response(status, views.page(title, body, active, context).encode())

    def authorized(self, query):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return False
        morsel = cookie.get(self.owner.cookie)
        return morsel is not None and self.owner.valid(morsel.value)

    def route(self):
        host = (self.headers.get("Host") or "").lower()
        if host not in self.owner.allowed_hosts:
            # Blocks DNS rebinding: a page on another name cannot reach this port.
            raise Response(403, b"Forbidden host\n", "text/plain")
        parts = urlsplit(self.path)
        path = parts.path.rstrip("/") or "/"
        query = parse_qs(parts.query, keep_blank_values=True)
        if path == "/static/console.css":
            css = (files("veriflow.console") / "static" / "console.css").read_bytes()
            return Response(200, css, "text/css; charset=utf-8")
        if "token" in query:
            if not self.owner.valid(query["token"][0]):
                raise self.unauthorized()
            rest = {k: v[0] for k, v in query.items() if k != "token"}
            target = path + (f"?{urlencode(rest)}" if rest else "")
            raise Response(
                303,
                b"",
                "text/plain",
                {
                    "Location": target,
                    "Set-Cookie": f"{self.owner.cookie}={self.owner.token}; HttpOnly; "
                    "SameSite=Strict; Path=/",
                },
            )
        if not self.authorized(query):
            raise self.unauthorized()
        for pattern, name in ROUTES:
            match = pattern.fullmatch(path)
            if match:
                return getattr(self, f"page_{name}")(query, *match.groups())
        return self.page_response(404, "Not found", views.message("Not found", "No such page."), "")

    def unauthorized(self):
        body = views.message(
            "Sign in",
            "Open the full URL that veriflow ui printed in the terminal. The token is new each "
            "time the console starts and is never stored.",
        )
        context = {"root": "", "schema": {"current": True, "recorded": None, "expected": None}}
        return Response(401, views.page("Sign in", body, "", context).encode())

    # Pages

    def page_overview(self, query):
        return self.page_response(
            200, "Overview", views.overview(self.owner.reader.overview()), "/"
        )

    def page_scans(self, query):
        filters = {k: (query.get(k) or [""])[0][:200] for k in ("repository", "state", "kind")}
        try:
            page = max(1, int((query.get("page") or ["1"])[0]))
        except ValueError:
            page = 1
        listing = self.owner.reader.scans(page=page, **{k: v or None for k, v in filters.items()})
        return self.page_response(200, "Scans", views.scans(listing, filters), "/scans")

    def page_scan(self, query, scan_id):
        detail = self.owner.reader.scan(scan_id)
        if detail is None:
            return self.page_response(
                404, "Not found", views.message("", "No such scan."), "/scans"
            )
        relevance = (query.get("relevance") or [""])[0][:40]
        return self.page_response(
            200, f"Scan {scan_id[:8]}", views.scan(detail, relevance or None), "/scans"
        )

    def page_log(self, query, scan_id):
        detail = self.owner.reader.scan(scan_id)
        if detail is None:
            return self.page_response(
                404, "Not found", views.message("", "No such scan."), "/scans"
            )
        return self.page_response(200, f"Step log {scan_id[:8]}", views.log(detail), "/scans")

    def page_candidate(self, query, candidate_id):
        found = self.owner.reader.candidate(candidate_id)
        if found is None:
            return self.page_response(404, "Not found", views.message("", "No such candidate."), "")
        return self.page_response(
            200, f"Candidate {candidate_id[:8]}", views.candidate(found), "/scans"
        )

    def page_report(self, query, report_id):
        fmt = (query.get("format") or ["html"])[0]
        if fmt not in REPORT_FORMATS:
            return self.page_response(
                400, "Bad format", views.message("", "Unknown report format."), ""
            )
        report = self.owner.reader.report(report_id)
        if report is None:
            return self.page_response(404, "Not found", views.message("", "No such report."), "")
        content_type, filename = REPORT_FORMATS[fmt]
        headers = {}
        if fmt == "html":
            headers["Content-Security-Policy"] = REPORT_POLICY
        if filename:
            headers["Content-Disposition"] = f'attachment; filename="{report_id[:12]}-{filename}"'
        return Response(200, render_report(report, fmt).encode(), content_type, headers)

    def page_sarif(self, query, attempt_id):
        raw = self.owner.reader.sarif(attempt_id)
        if raw is None:
            return self.page_response(
                404, "Not found", views.message("", "No SARIF for this run."), ""
            )
        return Response(
            200,
            raw,
            "application/sarif+json",
            {"Content-Disposition": f'attachment; filename="{attempt_id[:8]}-results.sarif"'},
        )

    def page_insights(self, query):
        try:
            days = int((query.get("days") or ["30"])[0])
        except ValueError:
            days = 30
        days = min(max(days, 1), 3650)
        return self.page_response(
            200, "Insights", views.insights(self.owner.reader.insights(days)), "/insights"
        )

    def page_principals(self, query):
        return self.page_response(
            200, "Principals", views.principals(self.owner.reader.principals()), "/principals"
        )
