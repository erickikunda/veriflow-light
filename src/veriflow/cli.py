"""PR-scan operator CLI. JSON output; errors never echo source contents."""

from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy.exc import SQLAlchemyError

from veriflow.domain import VeriFlowError
from veriflow.intake import render_json
from veriflow.persistence import Store

app = typer.Typer(
    no_args_is_help=True,
    help="VeriFlow Light — GitHub pull request scans; candidates, never verdicts",
)


@app.callback()
def configure(
    ctx: typer.Context,
    state_dir: Annotated[
        Path, typer.Option(help="Local state directory; never use shared network storage")
    ] = Path(".veriflow"),
    profile_mode: Annotated[
        str,
        typer.Option(
            envvar="VERIFLOW_PROFILE_MODE",
            help="trusted-directory loads runtime profiles from --profiles-dir; "
            "approved loads only packaged and approved registry profiles",
        ),
    ] = "trusted-directory",
    profiles_dir: Annotated[
        Path | None,
        typer.Option(
            envvar="VERIFLOW_PROFILES_DIR",
            help="Trusted runtime Joern profile folders; default <state-dir>/profiles",
        ),
    ] = None,
):
    from veriflow.joern_profiles import MODES

    if profile_mode not in MODES:
        raise typer.BadParameter(
            "must be trusted-directory or approved", param_hint="--profile-mode"
        )
    ctx.obj = Store(state_dir)
    ctx.obj.profile_mode = profile_mode
    ctx.obj.profiles_dir = profiles_dir
    ctx.call_on_close(ctx.obj.close)


def perform(operation):
    try:
        result = operation()
        if isinstance(result, bytes):
            typer.echo(result, nl=False)
        else:
            typer.echo(result if isinstance(result, str) else render_json(result))
    except VeriFlowError as exc:
        typer.echo(render_json({"error": str(exc)}), err=True)
        raise typer.Exit(1) from exc
    except (OSError, SQLAlchemyError):
        typer.echo(
            render_json(
                {"error": "Local storage operation failed; check paths and initialization"}
            ),
            err=True,
        )
        raise typer.Exit(1) from None


@app.command()
def init(ctx: typer.Context):
    """Initialize or upgrade the local SQLite schema."""

    def operation():
        ctx.obj.initialize()
        return {"state_dir": str(ctx.obj.root), "schema": "0016", "status": "initialized"}

    perform(operation)


@app.command("doctor")
def doctor_command(ctx: typer.Context, joern_home: Path | None = None):
    """Inspect local prerequisites without running tools, migrations, scans or models."""
    from veriflow.doctor import diagnose

    def operation():
        result = diagnose(ctx.obj, joern_home)
        if result["status"] == "blocked":
            typer.echo(render_json(result))
            raise typer.Exit(1)
        return result

    perform(operation)


@app.command("cwes")
def cwes_command(
    ctx: typer.Context,
    default_cwe: Annotated[
        list[str] | None, typer.Option(help="Operator default CWE; repeat for more")
    ] = None,
    cwe: Annotated[list[str] | None, typer.Option(help="Requested CWE; repeat for more")] = None,
    cwe_mode: Annotated[str, typer.Option(help="add or replace")] = "add",
    language: Annotated[
        list[str] | None, typer.Option(help="Changed-source language; repeat for more")
    ] = None,
):
    """Show PR-scan CWE routes, or resolve an effective CWE set; runs no tool."""
    from veriflow.pr_scan_cwes import catalog_summary, resolve, support

    def operation():
        store = ctx.obj if ctx.obj.database.is_file() else None
        if not (default_cwe or cwe or language):
            return catalog_summary(store)
        resolved = resolve(default_cwe or [], cwe, cwe_mode)
        return {
            "schema_version": "1",
            "report_kind": "pr_scan_cwe_resolution",
            "cwes": resolved,
            **support(resolved["effective"], language or [], store),
        }

    perform(operation)


@app.command("ui")
def ui_command(
    ctx: typer.Context,
    host: Annotated[str, typer.Option(help="Loopback address: 127.0.0.1, ::1 or localhost")] = (
        "127.0.0.1"
    ),
    port: Annotated[int, typer.Option(min=0, max=65535, help="0 picks a free port")] = 8765,
    open_browser: Annotated[bool, typer.Option(help="Open the URL in the default browser")] = False,
):
    """Serve the read-only operator console on loopback; prints a one-time URL with a token."""
    import sys

    from veriflow.console.server import Console

    try:
        console = Console(ctx.obj.root, host, port)
    except VeriFlowError as exc:
        typer.echo(render_json({"error": str(exc)}), err=True)
        raise typer.Exit(1) from exc
    except OSError:
        typer.echo(render_json({"error": f"Cannot listen on {host}:{port}"}), err=True)
        raise typer.Exit(1) from None
    typer.echo(
        render_json(
            {
                "url": console.url,
                "state_dir": str(console.reader.root),
                "notice": "Read-only console on loopback. The token in the URL is new for this "
                "process and is never stored; stop with Ctrl-C.",
            }
        )
    )
    sys.stdout.flush()
    if open_browser:
        import webbrowser

        webbrowser.open(console.url)
    try:
        console.serve()
    except KeyboardInterrupt:
        pass
    finally:
        console.close()


@app.command("acquire-pr")
def acquire_pr_command(
    pr_url: str,
    output: Path,
    config: Annotated[Path, typer.Option(help="PR-scan operator configuration JSON")],
):
    """Acquire one GitHub pull request head as a local archive/CSV; does not scan."""
    from veriflow.github_pr import acquire_pull
    from veriflow.pr_scan_config import read_config

    perform(lambda: acquire_pull(pr_url, read_config(config), output))


@app.command("api-token-create")
def api_token_create_command(
    ctx: typer.Context,
    label: str,
    repo: Annotated[
        list[str], typer.Option(help="Allowed host/owner/repo pattern; owner/repo may be *")
    ],
    may_comment: bool = False,
    rate_limit_per_minute: Annotated[int, typer.Option(min=1, max=10000)] = 60,
):
    """Create a PR-scan API principal and its token; the token is printed once, never stored."""
    from veriflow.pr_scan_service import create_principal

    def operation():
        ctx.obj.initialize()
        return create_principal(ctx.obj, label, repo, may_comment, rate_limit_per_minute)

    perform(operation)


@app.command("api-token-list")
def api_token_list_command(ctx: typer.Context):
    """List PR-scan API principals (token holders and OIDC repositories); no values."""
    from veriflow.pr_scan_service import list_principals

    perform(lambda: list_principals(ctx.obj))


@app.command("api-token-disable")
def api_token_disable_command(ctx: typer.Context, principal_id: str):
    """Disable one PR-scan API principal; it is refused from the next request."""
    from veriflow.pr_scan_service import disable_principal

    perform(lambda: disable_principal(ctx.obj, principal_id))


@app.command("serve")
def serve_command(
    ctx: typer.Context,
    config: Annotated[Path, typer.Option(help="PR-scan configuration with a service section")],
    host: Annotated[str, typer.Option(help="Listen address")] = "127.0.0.1",
    port: Annotated[int, typer.Option(min=1, max=65535)] = 8080,
    ssl_certfile: Path | None = None,
    ssl_keyfile: Path | None = None,
):
    """Serve the PR-scan REST API with one local worker; needs the api extra."""
    from veriflow.pr_scan_config import read_config as read_pr_config
    from veriflow.pr_scan_service import Service

    def operation():
        try:
            import uvicorn

            from veriflow.pr_scan_api import create_app
        except ImportError:
            raise VeriFlowError("Install the api extra to serve: uv sync --extra api") from None
        if (ssl_certfile is None) != (ssl_keyfile is None):
            raise VeriFlowError("Give both --ssl-certfile and --ssl-keyfile, or neither")
        service = Service(ctx.obj, read_pr_config(config))
        service.start()
        try:
            uvicorn.run(
                create_app(service),
                host=host,
                port=port,
                log_level="warning",
                ssl_certfile=str(ssl_certfile) if ssl_certfile else None,
                ssl_keyfile=str(ssl_keyfile) if ssl_keyfile else None,
            )
        finally:
            service.stop(timeout=5)
        return {"status": "stopped"}

    perform(operation)


@app.command("pr-scan")
def pr_scan_command(
    ctx: typer.Context,
    pr_url: str,
    output: Path,
    config: Annotated[Path, typer.Option(help="PR-scan operator configuration JSON")],
    advisory_config: Annotated[Path, typer.Option(help="Model config for advisory triage")],
    joern_home: Annotated[Path, typer.Option(help="Joern installation directory")],
    cwe: Annotated[list[str] | None, typer.Option(help="Requested CWE; repeat for more")] = None,
    cwe_mode: Annotated[str, typer.Option(help="add (to the defaults) or replace")] = "add",
    triage_scope: Annotated[
        str, typer.Option(help="relevant (candidates touching the diff) or all")
    ] = "relevant",
    replay: Annotated[Path | None, typer.Option(help="Replay response for a replay config")] = None,
    llm_discovery: Annotated[
        bool, typer.Option(help="Also run additive LLM discovery for eligible languages")
    ] = False,
    llm_discovery_config: Annotated[
        Path | None, typer.Option(help="Discovery model config; default --advisory-config")
    ] = None,
    llm_discovery_replay: Path | None = None,
    llm_discovery_always: Annotated[
        bool, typer.Option(help="Call the model even when no changed hunk has a CWE marker")
    ] = False,
    verdict_cache: Annotated[
        bool, typer.Option(help="Reuse decisions for identical evidence; the gate still runs")
    ] = True,
    batch_profiles: Annotated[
        bool, typer.Option(help="Run a language's other profiles in one Joern JVM")
    ] = True,
    unmetered: Annotated[
        bool, typer.Option(help="Bypass every budget check; charges are still recorded")
    ] = True,
    budget_micro_usd: Annotated[
        int | None, typer.Option(min=0, help="Per-run budget; required with --no-unmetered")
    ] = None,
    max_requests: Annotated[int | None, typer.Option(min=0, max=10000)] = None,
    triage_concurrency: Annotated[
        int, typer.Option(min=1, max=32, help="Provider triage calls in flight at one time")
    ] = 4,
    joern_repair_dir: Path | None = None,
    rust_home: Path | None = None,
    extraction_timeout: Annotated[int, typer.Option(min=1, max=3600)] = 300,
    query_timeout: Annotated[int, typer.Option(min=1, max=3600)] = 600,
    joern_heap_mb: Annotated[
        int, typer.Option(min=1024, max=262144, help="Heap of each Joern JVM, in MB")
    ] = 2048,
    check_connectivity: Annotated[
        bool, typer.Option(help="Probe live provider endpoints before any scan work")
    ] = True,
):
    """Acquire, scan, discover and triage one GitHub pull request; candidates, never verdicts."""
    from veriflow.llm_discovery import load_options
    from veriflow.models import ReplayAdapter, live_adapter
    from veriflow.models import read_config as read_model_config
    from veriflow.pr_scan import scan_pull_request
    from veriflow.pr_scan_config import read_config as read_pr_config
    from veriflow.pr_scan_stages import PipelineOptions

    outcome = {}

    def operation():
        if unmetered and (budget_micro_usd is not None or max_requests is not None):
            raise VeriFlowError("Budget options require --no-unmetered")
        model = read_model_config(advisory_config)
        if model.provider == "replay":
            if replay is None:
                raise VeriFlowError("Replay policy requires --replay RESPONSE_JSON")
            adapter = ReplayAdapter(replay)
        else:
            if replay is not None:
                raise VeriFlowError("A live policy cannot use a replay fixture")
            adapter = live_adapter(model)
        options = PipelineOptions(
            config=model,
            adapter=adapter,
            joern_home=joern_home,
            joern_repair_dir=joern_repair_dir,
            rust_home=rust_home,
            unmetered=unmetered,
            discovery=load_options(
                llm_discovery,
                llm_discovery_replay,
                "pr-scan" if llm_discovery else None,
                8,
                (llm_discovery_config or advisory_config) if llm_discovery else None,
                unmetered=unmetered,
            ),
            extraction_timeout=extraction_timeout,
            query_timeout=query_timeout,
            budget_micro_usd=budget_micro_usd,
            max_requests=max_requests,
            check_connectivity=check_connectivity,
            triage_concurrency=triage_concurrency,
            joern_heap_mb=joern_heap_mb,
            verdict_cache=verdict_cache,
        )
        ctx.obj.initialize()
        outcome.update(
            scan_pull_request(
                ctx.obj,
                pr_url,
                read_pr_config(config),
                options,
                output,
                cwes=cwe,
                cwe_mode=cwe_mode,
                triage_scope=triage_scope,
                skip_without_marker=not llm_discovery_always,
                batch_profiles=batch_profiles,
            )
        )
        return outcome

    perform(operation)
    if outcome.get("state") == "failed":
        raise typer.Exit(1)
