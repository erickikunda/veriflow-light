"""Server-rendered console pages; every value is escaped and no script is ever sent."""

import json
from html import escape
from urllib.parse import urlencode

NOTICE = (
    "Candidates and unverified model output — never a security verdict. "
    "Zero candidates does not mean a change is safe."
)
STATE_CLASS = {
    "completed": "ok",
    "posted": "ok",
    "updated": "ok",
    "passed": "ok",
    "not_passed": "warn",
    "active": "ok",
    "disabled": "bad",
    "advisory_unverified": "ok",
    "completed_with_gaps": "warn",
    "no_supported_cwe": "warn",
    "partial": "warn",
    "skipped_newer_run": "warn",
    "evidence_rejected": "warn",
    "budget_exhausted": "warn",
    "request_limit_exhausted": "warn",
    "rate_limited": "warn",
    "failed": "bad",
    "rejected": "bad",
    "unknown": "bad",
    "scan_error": "bad",
    "queued": "info",
    "running": "info",
    "cancelled": "muted",
}
NAV = [
    ("/", "Overview"),
    ("/scans", "Scans"),
    ("/insights", "Insights"),
    ("/principals", "Principals"),
]


def e(value):
    return escape("—" if value is None or value == "" else str(value))


def usd(micro):
    return f"${(micro or 0) / 1_000_000:,.4f}"


def ts(value):
    return e(value[:19].replace("T", " ") + " UTC" if value else None)


def seconds(value):
    if value is None:
        return "—"
    value = float(value)
    return f"{value:.1f} s" if value < 120 else f"{value / 60:.1f} min"


def short(sha, size=10):
    return e(sha[:size] if sha else None)


def selected(filters, key, value):
    return " selected" if filters.get(key) == value else ""


def fields(event):
    return {k: v for k, v in event.items() if k not in {"ts", "step", "status", "repo_id"}}


def gate_cell(passed, status):
    label = {True: "passed", False: "not_passed"}.get(passed)
    if label is None:
        return e(status)
    return badge(label) + (f" <small>{e(status)}</small>" if status else "")


def badge(state):
    text = state or "unknown"
    return f'<span class="badge {STATE_CLASS.get(text, "muted")}">{e(text)}</span>'


def link(href, text, external=False):
    if external:
        if not isinstance(href, str) or not href.startswith("https://"):
            return e(text)
        return f'<a href="{escape(href)}" rel="noopener noreferrer" target="_blank">{e(text)}</a>'
    return f'<a href="{escape(href)}">{e(text)}</a>'


def meter(value, maximum):
    maximum = max(maximum or 0, 1)
    return f'<meter min="0" max="{maximum}" value="{value or 0}">{e(value)}</meter>'


def table(headers, rows, empty="Nothing to show."):
    if not rows:
        return f'<p class="empty">{e(empty)}</p>'
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return (
        f'<div class="scroll"><table><thead><tr>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def card(label, value, note=None, tone=""):
    extra = f'<div class="note">{e(note)}</div>' if note else ""
    return (
        f'<div class="card {tone}"><div class="label">{e(label)}</div>'
        f'<div class="value">{value}</div>{extra}</div>'
    )


def section(title, body, note=None):
    hint = f'<p class="hint">{e(note)}</p>' if note else ""
    return f"<section><h2>{e(title)}</h2>{hint}{body}</section>"


def definition(pairs):
    return "<dl>" + "".join(f"<dt>{e(k)}</dt><dd>{v}</dd>" for k, v in pairs) + "</dl>"


def page(title, body, active, context):
    nav = "".join(
        f'<a href="{href}" class="{"active" if href == active else ""}">{e(label)}</a>'
        for href, label in NAV
    )
    schema = context["schema"]
    banner = (
        ""
        if schema["current"]
        else f'<div class="banner bad">Schema {e(schema["recorded"])} differs from '
        f"{e(schema['expected'])}. Back up the state directory and run "
        "<code>veriflow init</code> before relying on this view.</div>"
    )
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{e(title)} · VeriFlow Light</title>"
        '<link rel="stylesheet" href="/static/console.css"></head><body>'
        f'<header><div class="brand">VeriFlow Light <span>console</span></div><nav>{nav}</nav>'
        f'<div class="root" title="State directory">{e(context["root"])} · read-only</div></header>'
        f"<main>{banner}<h1>{e(title)}</h1>{body}</main>"
        f"<footer>{e(NOTICE)}</footer></body></html>"
    )


# Pages


def overview(data):
    a = data["attention"]
    items = [
        (a["running_long"], "scans running for more than one hour", "/scans?state=running"),
        (a["failed_recent"], "failed scans in the last 7 days", "/scans?state=failed"),
        (
            a["failed_attempts_recent"],
            "failed Joern profile runs in the last 7 days",
            "/insights?days=7",
        ),
        (
            a["triage_stops_recent"],
            "triage calls stopped (budget, limit, unknown or 429) in 7 days",
            "/insights?days=7",
        ),
        (a["comment_failures_recent"], "PR comments that failed in the last 7 days", "/scans"),
    ]
    attention = [
        f'<li class="warn">{link(href, f"{count} {text}")}</li>'
        for count, text, href in items
        if count
    ]
    attention_html = (
        f'<ul class="attention">{"".join(attention)}</ul>'
        if attention
        else '<p class="ok-line">Nothing needs attention right now.</p>'
    )
    states = data["requests"]
    cards = "".join(
        [
            card("Queued / running", f"{data['queued']} / {data['running']}", "API scans"),
            card(
                "Finished API scans",
                str(sum(v for k, v in states.items() if k not in {"queued", "running"})),
                ", ".join(f"{k} {v}" for k, v in sorted(states.items())) or "none yet",
            ),
            card("CLI runs", str(data["cli_runs"]), f"{data['runs']} runs in total"),
            card("Candidates", str(data["candidates"]), f"{data['attempts']} profile runs"),
            card(
                "Model spend",
                usd(data["spend"]["total"]),
                f"{usd(data['spend']['week'])} in 7 days",
            ),
            card("Repositories", str(data["repositories"])),
        ]
    )
    return (
        section("Needs attention", attention_html)
        + f'<div class="cards">{cards}</div>'
        + section(
            "Recent scans",
            scan_table(data["recent"]) + "<p>" + link("/scans", "All scans →") + "</p>",
        )
    )


def scan_table(items):
    rows = [
        [
            link(f"/scans/{item['id']}", item["id"][:8]),
            e(item["kind"].upper()),
            e(item["repository"]) + (f" #{e(item['number'])}" if item.get("number") else ""),
            short(item.get("head_sha")),
            badge(item["state"]),
            e(item["candidates"]),
            seconds(item.get("duration_seconds")),
            ts(item["created_at"]),
            e(item.get("principal")),
        ]
        for item in items
    ]
    return table(
        [
            "Scan",
            "Kind",
            "Pull request",
            "Head",
            "State",
            "Candidates",
            "Duration",
            "Created",
            "By",
        ],
        rows,
        "No scans in this state directory yet.",
    )


def scans(listing, filters):
    states = [
        "",
        "queued",
        "running",
        "completed",
        "completed_with_gaps",
        "no_supported_cwe",
        "failed",
        "cancelled",
    ]
    state_options = "".join(
        f'<option value="{s}"{selected(filters, "state", s)}>{e(s or "any state")}</option>'
        for s in states
    )
    kind_options = "".join(
        f'<option value="{k}"{" selected" if filters.get("kind") == k else ""}>{e(label)}</option>'
        for k, label in [("", "API and CLI"), ("api", "API only"), ("cli", "CLI only")]
    )
    form = (
        '<form class="filters" method="get" action="/scans">'
        '<input type="search" name="repository" placeholder="host/owner/repo contains…" '
        f'value="{escape(filters.get("repository") or "")}">'
        f'<select name="state">{state_options}</select><select name="kind">{kind_options}</select>'
        '<button type="submit">Filter</button></form>'
    )
    pager = []
    base = {k: v for k, v in filters.items() if v}
    if listing["page"] > 1:
        pager.append(link("/scans?" + urlencode({**base, "page": listing["page"] - 1}), "← Newer"))
    if listing["has_next"]:
        pager.append(link("/scans?" + urlencode({**base, "page": listing["page"] + 1}), "Older →"))
    return form + scan_table(listing["items"]) + f'<p class="pager">{" · ".join(pager)}</p>'


def scan(detail, relevance=None):
    request, result, pull = detail["request"], detail["result"] or {}, detail["pull"] or {}
    receipt = detail["receipt_pull"] or {}
    state = request["state"] if request else result.get("state") or f"run {detail['run']['state']}"
    url = pull.get("url") or receipt.get("url")
    facts = [
        ("State", badge(state)),
        ("Kind", e("API scan" if request else "CLI scan")),
        ("Pull request", link(url, url, external=True) if url else "—"),
        (
            "Repository",
            e(
                pull.get("repository")
                or receipt.get("repository")
                or (request or {}).get("repository")
            ),
        ),
        (
            "Head / base",
            f"<code>{short(pull.get('head_sha') or receipt.get('head_sha'), 12)}</code> / "
            f"<code>{short(pull.get('base_sha') or receipt.get('base_sha'), 12)}</code>",
        ),
        (
            "Changed files",
            e(pull.get("changed_files"))
            + (
                ""
                if pull.get("file_list_complete", True)
                else ' <span class="badge warn">list incomplete</span>'
            ),
        ),
        ("Duration", seconds(result.get("duration_seconds"))),
        ("VeriFlow run", f"<code>{e(detail['run_id'])}</code>"),
    ]
    if request:
        facts += [
            ("Requested by", e(request.get("principal"))),
            (
                "Created / started / finished",
                " · ".join(ts(request[k]) for k in ("created_at", "started_at", "finished_at")),
            ),
            ("Attempts", e(request["attempts"])),
            (
                "CWEs",
                e(", ".join(request["request"].get("effective_cwes") or []))
                + f" ({e(request['request'].get('cwe_mode'))})",
            ),
            ("Triage scope", e(request["request"].get("triage_scope"))),
            (
                "PR comment",
                badge(request.get("comment_state") or "not_requested")
                + (
                    " " + link(request["comment_url"], "open", external=True)
                    if request.get("comment_url")
                    else ""
                ),
            ),
        ]
        if request.get("reused_from"):
            facts.append(
                (
                    "Reused result of",
                    link(f"/scans/{request['reused_from']}", request["reused_from"][:8]),
                )
            )
        if request.get("error"):
            facts.append(("Error", f'<span class="bad-text">{e(request["error"])}</span>'))
    if result.get("failure"):
        facts.append(
            (
                "Failure",
                f'<span class="bad-text">{e(result["failure"].get("step"))}: '
                f"{e(result['failure'].get('error'))}</span>",
            )
        )
    if detail["result_source"]:
        facts.append(("Result file", f"<code>{e(detail['result_source'])}</code>"))
    else:
        facts.append(
            (
                "Result file",
                '<span class="muted">not available (scan not finished, or the output '
                "directory is gone)</span>",
            )
        )
    body = section("Summary", definition(facts))

    timing = result.get("timing") or {}
    if timing:
        top = max(timing.values()) or 1
        body += section(
            "Time by stage",
            table(
                ["Stage", "Seconds", ""],
                [[e(k), seconds(v), meter(round(v, 3), round(top, 3))] for k, v in timing.items()],
            ),
        )

    attempts = detail["attempts"]
    body += section(
        "Profiles",
        table(
            ["Language", "Profile", "Status", "Candidates", "Joern time", "Failure", "SARIF"],
            [
                [
                    e(a["language"]),
                    e(a["profile"]),
                    badge(a["status"]),
                    e(a["candidates"]),
                    seconds(
                        sum(v for v in a["stage_seconds"].values() if isinstance(v, int | float))
                        or None
                    ),
                    e(f"{a['failed_stage']} ({a['failure_kind']})" if a["failed_stage"] else None),
                    link(f"/attempts/{a['id']}/sarif", "download") if a["has_sarif"] else "—",
                ]
                for a in attempts
            ],
            "No profile ran for this scan.",
        ),
        "One Joern attempt per (language, profile). A failed or missing profile is a coverage gap.",
    )

    candidates = detail["candidates"]
    counts = {}
    for row in candidates:
        counts[row["relevance"] or "unknown"] = counts.get(row["relevance"] or "unknown", 0) + 1
    filters = [link(f"/scans/{detail['id']}", f"all ({len(candidates)})")] + [
        link(f"/scans/{detail['id']}?relevance={k}", f"{k} ({v})")
        for k, v in sorted(counts.items())
    ]
    shown = [
        r
        for r in candidates
        if relevance in (None, "") or (r["relevance"] or "unknown") == relevance
    ]
    body += section(
        "Candidates",
        f'<p class="pager">{" · ".join(filters)}</p>'
        + table(
            [
                "Candidate",
                "CWE",
                "Rule",
                "Location",
                "Relevance",
                "Triage",
                "Model assessment (unverified)",
                "Gate",
            ],
            [
                [
                    link(f"/candidates/{r['candidate_id']}", r["candidate_id"][:8])
                    if r["candidate_id"]
                    else "—",
                    e(r["cwe"]),
                    f"<code>{e(r['rule_id'])}</code>",
                    f"<code>{e(r['path'])}:{e(r['line'])}</code>",
                    badge(r["relevance"]) if r["relevance"] else "—",
                    badge(r["triage_state"]) if r["triage_state"] else "—",
                    e(r["assessment"]),
                    gate_cell(r["gate_passed"], None),
                ]
                for r in shown
            ],
            "No candidates. This is not a clean result: check the coverage gaps and profiles.",
        ),
        "in_diff: a flow location is on a changed line · touches_diff: in a changed file · "
        "outside_diff: neither.",
    )

    gaps = result.get("coverage_gaps") or []
    body += section(
        "Coverage gaps",
        table(
            ["Kind", "Details"],
            [
                [
                    badge(g.get("kind")),
                    e(", ".join(f"{k}={v}" for k, v in g.items() if k != "kind")),
                ]
                for g in gaps
            ],
            "No gaps recorded." if result else "No result file to read gaps from.",
        ),
        "Every gap is a place where the scan did not look, not a negative finding.",
    )

    usage = detail["usage"]
    if usage:
        budget = usage["budget"]
        rows = [
            [e("triage"), badge(r["state"]), e(r["n"]), usd(r["charged"])] for r in usage["triage"]
        ]
        rows += [
            [e("discovery"), badge(r["state"]), e(r["n"]), usd(r["charged"])]
            for r in usage["discovery"]
        ]
        note = f"Charged {usd(usage['charged'])}; verdict-cache hits {usage['cache_hits']}"
        if budget:
            note += (
                f"; budget {usd(budget['limit_micro_usd'])}, "
                f"at most {budget['max_requests']} requests"
            )
        else:
            note += "; unmetered run"
        body += section(
            "Model calls",
            table(["Kind", "State", "Calls", "Charged"], rows, "No model calls."),
            note,
        )

    if detail["events"]:
        body += section(
            "Events",
            table(
                ["#", "Time", "Event", "Data"],
                [
                    [
                        e(ev["id"]),
                        ts(ev["created_at"]),
                        badge(ev["kind"]),
                        f"<code>{e(ev['data'])}</code>",
                    ]
                    for ev in detail["events"]
                ],
            ),
        )

    steps = detail["steps"]
    if steps:
        finished = [s for s in steps["events"] if s.get("status") != "started"]
        body += section(
            "Step log",
            table(
                ["Time", "Step", "Status", "Seconds", "Detail"],
                [
                    [
                        ts(s.get("ts")),
                        e(s.get("step")),
                        badge(s.get("status")),
                        seconds(s.get("duration_seconds")),
                        e(s.get("reason") or s.get("error") or s.get("state")),
                    ]
                    for s in finished[-200:]
                ],
            )
            + "<p>"
            + link(f"/scans/{detail['id']}/log", "Full step log →")
            + "</p>",
            f"{steps['malformed']} malformed lines skipped." if steps["malformed"] else None,
        )

    body += section(
        "Reports",
        table(
            ["Version", "Language", "Profile", "Candidates", "Published", "View / download"],
            [
                [
                    e(r["version"]),
                    e(r["language"]),
                    e(r["profile"]),
                    e(r["candidate_count"]),
                    ts(r["created_at"]),
                    " · ".join(
                        [link(f"/reports/{r['id']}?format=html", "HTML")]
                        + [
                            link(f"/reports/{r['id']}?format={f}", label)
                            for f, label in [
                                ("markdown", "Markdown"),
                                ("json", "JSON"),
                                ("scan-csv", "scan CSV"),
                                ("candidates-csv", "candidates CSV"),
                            ]
                        ]
                    ),
                ]
                for r in detail["reports"]
            ],
            "No report published for this run.",
        ),
        "Reports are immutable; each link re-checks the report digest.",
    )
    return body


def log(detail):
    steps = detail["steps"] or {"events": [], "malformed": 0}
    return (
        section(
            "Step log",
            table(
                ["Time", "Step", "Status", "Fields"],
                [
                    [
                        ts(s.get("ts")),
                        e(s.get("step")),
                        badge(s.get("status")),
                        f"<code>{e(json.dumps(fields(s), sort_keys=True))}</code>",
                    ]
                    for s in steps["events"]
                ],
                "No step log is available for this scan.",
            ),
        )
        + "<p>"
        + link(f"/scans/{detail['id']}", "← Back to the scan")
        + "</p>"
    )


def candidate(c):
    evidence = c["evidence"]
    location = evidence.get("evidence") or {}
    facts = [
        ("Rule", f"<code>{e(evidence.get('rule_id'))}</code>"),
        ("Message", e(evidence.get("message"))),
        ("Origin", e(evidence.get("origin", "joern"))),
        ("CWE", e(evidence.get("cwe"))),
        ("Location", f"<code>{e(location.get('path'))}:{e(location.get('line'))}</code>"),
        ("Language / profile", f"{e(c['language'])} / {e(c['profile'])}"),
        ("Fingerprint", f"<code>{e(c['fingerprint'])}</code>"),
        ("Adjudication", '<span class="badge muted">unreviewed</span>'),
        ("Scan", link(f"/scans/{c['scan_id']}", c["scan_id"][:8])),
    ]
    body = section(
        "Candidate", definition(facts), "A candidate is a reason to look, not a finding."
    )
    for bundle in c["bundles"][-1:]:
        content = bundle["content"]
        snippets = "".join(
            f"<figure><figcaption><b>{e(s.get('id'))}</b> {e(s.get('role'))} · "
            f"<code>{e(s.get('path'))}:{e(s.get('excerpt_line'))}–{e(s.get('excerpt_end_line'))}</code></figcaption>"
            f"<pre>{e(s.get('text'))}</pre></figure>"
            for s in content.get("snippets") or []
        )
        status = "verified" if bundle["verified"] else "DIGEST MISMATCH"
        body += section(
            "Evidence bundle",
            definition(
                [
                    ("Bundle", f"<code>{short(bundle['id'], 16)}</code> ({e(status)})"),
                    ("Status", badge(content.get("status"))),
                    (
                        "Locations",
                        f"{e(content.get('locations_considered'))} of "
                        f"{e(content.get('locations_total'))}",
                    ),
                    ("Gaps", e(", ".join(map(str, content.get("gaps") or [])) or "none")),
                ]
            )
            + snippets,
            "Excerpts are untrusted source and tool output, shown as plain text.",
        )
    body += section(
        "Triage history",
        table(
            [
                "Time",
                "State",
                "Source",
                "Gate",
                "Model assessment (unverified)",
                "Confidence (uncalibrated)",
                "Explanation (unverified)",
                "Charged",
            ],
            [
                [
                    ts(call["created_at"]),
                    badge(call["state"]),
                    e(call["source"] + (" (replay)" if call["simulated"] else "")),
                    gate_cell(call["gate_passed"], call["gate_status"]),
                    e(call["assessment"]),
                    e(call["confidence"]),
                    f'<div class="prose">{e((call["rationale"] or "")[:2000])}</div>'
                    if call["rationale"]
                    else "—",
                    usd(call["charged"]),
                ]
                for call in c["calls"]
            ],
            "Not triaged.",
        ),
    )
    return body


def insights(data):
    days = data["days"]
    choose = " · ".join(
        f"<b>{d} days</b>" if d == days else link(f"/insights?days={d}", f"{d} days")
        for d in (7, 30, 90, 365)
    )
    body = f'<p class="pager">Window: {choose}</p>'
    d = data["durations"]
    cache = data["cache"] or {"calls": 0, "hits": 0}
    gate = {row["outcome"]: row["n"] for row in data["gate"]}
    checked = gate.get("passed", 0) + gate.get("not_passed", 0)
    cards = "".join(
        [
            card("API scans finished", str(sum(n for _, n in data["outcomes"]))),
            card(
                "Median / p90 duration",
                f"{seconds(d['median'])} / {seconds(d['p90'])}" if d else "—",
                f"{d['count']} scans, max {seconds(d['max'])}" if d else "no finished API scans",
            ),
            card(
                "Evidence gate pass rate",
                f"{100 * gate.get('passed', 0) / checked:.0f}%" if checked else "—",
                f"{checked} gated calls",
            ),
            card(
                "Verdict-cache hits",
                f"{cache['hits']} / {cache['calls']}",
                "triage calls answered from the cache",
            ),
            card(
                "Model spend",
                usd(sum(r["charged"] or 0 for r in data["spend_by_day"])),
                f"in {days} days",
            ),
        ]
    )
    body += f'<div class="cards">{cards}</div>'

    def bars(rows, label_key, value_key, labeler=None):
        top = max([r[value_key] or 0 for r in rows] or [1])
        return [
            [labeler(r) if labeler else e(r[label_key]), e(r[value_key]), meter(r[value_key], top)]
            for r in rows
        ]

    outcome_rows = [{"state": k, "n": v} for k, v in data["outcomes"]]
    body += '<div class="grid">'
    body += section(
        "Scan outcomes",
        table(
            ["State", "Scans", ""], bars(outcome_rows, "state", "n", lambda r: badge(r["state"]))
        ),
    )
    body += section(
        "Triage outcomes",
        table(
            ["State", "Calls", ""],
            bars(data["triage_states"], "state", "n", lambda r: badge(r["state"])),
        ),
        "evidence_rejected means the gate refused the model's citations; the candidate stays open.",
    )
    body += section(
        "Model assessments (unverified)",
        table(["Assessment", "Calls", ""], bars(data["assessments"], "verdict", "n")),
    )
    body += section(
        "Candidate origin",
        table(["Origin", "Candidates", ""], bars(data["origins"], "origin", "n")),
    )
    body += "</div>"
    body += section(
        "Candidates by language and profile",
        table(
            ["Language", "Profile", "Profile runs", "Failed runs", "Candidates", ""],
            [
                [
                    e(r["language"]),
                    e(r["profile"]),
                    e(r["attempts"]),
                    e(r["failed"]),
                    e(r["candidates"]),
                    meter(
                        r["candidates"], max([x["candidates"] for x in data["by_profile"]] or [1])
                    ),
                ]
                for r in data["by_profile"]
            ],
        ),
    )
    body += '<div class="grid">'
    body += section(
        "Most frequent rules",
        table(
            ["Rule", "Candidates", ""],
            bars(data["top_rules"], "rule_id", "n", lambda r: f"<code>{e(r['rule_id'])}</code>"),
        ),
    )
    body += section(
        "Hot files",
        table(
            ["Repository", "File", "Candidates"],
            [
                [e(r["repo_id"]), f"<code>{e(r['path'])}</code>", e(r["n"])]
                for r in data["hot_files"]
            ],
        ),
        "Files with the most candidates; a place to review first, not proof of a weakness.",
    )
    body += "</div>"
    body += section(
        "Model spend by day",
        table(
            ["Day", "Calls", "Charged", ""],
            [
                [
                    e(r["day"]),
                    e(r["calls"]),
                    usd(r["charged"]),
                    meter(
                        r["charged"], max([x["charged"] or 0 for x in data["spend_by_day"]] or [1])
                    ),
                ]
                for r in data["spend_by_day"]
            ],
            "No model calls in this window.",
        ),
        "Accounted amounts from the call ledger; they are not provider invoices.",
    )
    body += '<div class="grid">'
    body += section(
        "Profile failures",
        table(
            ["Stage", "Kind", "Runs"],
            [[e(r["stage"]), e(r["kind"]), e(r["n"])] for r in data["failures"]],
            "No failed profile runs.",
        ),
    )
    body += section(
        "Coverage gap kinds",
        table(
            ["Kind", "Occurrences"],
            [[badge(k), e(v)] for k, v in data["gaps"]],
            "No gaps recorded.",
        ),
        f"From the result files of the latest {data['gap_results_read']} API scans in this window.",
    )
    body += "</div>"
    body += section(
        "Repositories",
        table(
            ["Repository", "Runs", "Candidates", "Last run"],
            [
                [e(r["repo_id"]), e(r["runs"]), e(r["candidates"]), ts(r["last_run"])]
                for r in data["repositories"]
            ],
        ),
    )
    return body


def principals(rows):
    return section(
        "API principals",
        table(
            [
                "Principal",
                "Kind",
                "Repository patterns",
                "May comment",
                "Rate limit",
                "State",
                "Scans",
                "Last scan",
                "Created",
            ],
            [
                [
                    f"<code>{e(r['id'][:8])}</code> {e(r['label'])}",
                    e("OIDC repository" if (r["label"] or "").startswith("oidc ") else "API token"),
                    e(", ".join(json.loads(r["repo_patterns"] or "[]"))),
                    e("yes" if r["may_comment"] else "no"),
                    e(f"{r['rate_limit_per_minute']}/min"),
                    badge("disabled" if r["disabled"] else "active"),
                    e(r["scans"]),
                    ts(r["last_scan"]),
                    ts(r["created_at"]),
                ]
                for r in rows
            ],
            "No API principals. Create one with veriflow api-token-create.",
        ),
        "No credential is stored; manage principals with the api-token-* commands.",
    )


def message(title, text):
    return f'<section><p class="message">{e(text)}</p><p>{link("/", "← Overview")}</p></section>'
