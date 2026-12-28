"""CLI: python -m chronos_research <command>.

web | run <brief.yaml> | resume <run_id> | check-llm | coverage | brief | list | approve | reject |
open-pr | eval | nightly

Nothing here pushes to main or merges. A run stops at a pending change set; only `approve` (by a
person) leads to a pull request, which Chronos Atlas's own checks decide on.
"""
from __future__ import annotations

import sys
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import settings

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

app = typer.Typer(add_completion=False, help="Chronos Research Crew: researches history by region and period for "
                  "Chronos Atlas and stops at a pending change set. Never merges, never pushes to main.")
con = Console()


@app.command()
def run(brief: str = typer.Argument(..., help="briefs/<id>.yaml (or the id)")) -> None:
    """Run the research Flow on a brief and stop at a pending change set."""
    from . import briefs, flow
    from .llm import NoLLMConfigured
    b = briefs.load(brief)
    con.print(f"Running {b.cell} ({b.mode}, focus {b.focus}, max {b.max_records}, budget ${b.budget_usd})")
    try:
        res = flow.run_brief(b)
    except NoLLMConfigured as e:
        con.print(f"[red]{e}[/red]"); raise typer.Exit(1)
    except Exception as e:  # noqa: BLE001
        con.print(f"[red]Stopped: {str(e)[:300]}[/red]\nResume with: python -m chronos_research resume <run_id> "
                  "(the run id is the newest folder in runs/)")
        raise typer.Exit(1)
    con.print(f"[green]{res['message']}[/green]\nRun log: runs/{res['run_id']}/")


@app.command()
def resume(run_id: str) -> None:
    """Resume a failed or quota-limited run from its last saved step."""
    from . import flow
    res = flow.resume(run_id)
    con.print(f"[green]{res['message']}[/green]")


@app.command("check-llm")
def check_llm() -> None:
    """Send one short request to each configured model provider and report which work."""
    from .llm import check_providers
    rows = check_providers()
    if not rows:
        con.print("[red]No model keys in .env.[/red] Add GROQ_API_KEY, GEMINI_API_KEY or OPENROUTER_API_KEY.")
        raise typer.Exit(1)
    for r in rows:
        mark = "[green]working[/green]" if r["ok"] else f"[red]{r['message']}[/red]"
        con.print(f"{r['provider']:<11} {r['model']:<55} {'paid' if r['paid'] else 'free'}  {mark}")


@app.command()
def coverage(top: int = typer.Option(15, help="How many gap cells to list")) -> None:
    """Rank the region × period cells by gap (fewest records weighted by importance)."""
    from . import atlas
    c = atlas.coverage()
    t = Table(title=f"Top gaps (atlas read from {c['source']})")
    for col in ("Rank", "Region", "Period", "Events", "Figures", "Docs", "Images", "Borders", "Gap"):
        t.add_column(col)
    for x in c["cells"][:top]:
        n = x["counts"]
        t.add_row(str(x["rank"]), x["region"], x["period"], str(n["events"]), str(n["figures"]), str(n["documents"]),
                  str(n["images"]), str(n["border_snapshots"]), f"{x['gap']:.3f}")
    con.print(t)


@app.command()
def brief(region: Optional[str] = typer.Option(None), period: Optional[str] = typer.Option(None),
          question: Optional[str] = typer.Option(None, help="Free text; the Planner turns it into a brief"),
          issue: Optional[str] = typer.Option(None, help="A Chronos Atlas 'Report an error' issue URL"),
          record: list[str] = typer.Option([], help="verify-fix: records such as figures/al-mansur"),
          focus: str = typer.Option("all"), max_records: int = typer.Option(50), budget: float = typer.Option(0.0)) -> None:
    """Create a brief (saved to briefs/). It does not run: use `run` after checking it."""
    from . import briefs
    if issue:
        b = briefs.from_issue(issue)
    elif record:
        b = briefs.from_records(record)
    elif question:
        b, problems = briefs.from_question(question)
        for p in problems:
            con.print(f"[yellow]{p}[/yellow]")
        if b is None:
            raise typer.Exit(1)
    elif region and period:
        b = briefs.from_cell(region, period, focus=focus, max_records=max_records, budget_usd=budget)
    else:
        con.print("Give --region and --period, --question, --issue or --record."); raise typer.Exit(1)
    p = briefs.save(b)
    con.print(p.read_text(encoding="utf-8"))
    con.print(f"[green]Saved {p}.[/green] Start it with: python -m chronos_research run {p}")


@app.command("list")
def list_cmd(status: str = typer.Option("pending", help="pending | approved | rejected")) -> None:
    """List change sets."""
    from . import approval
    rows = approval.list_changesets(status)
    t = Table(title=f"{status.capitalize()} change sets")
    for col in ("Id", "Cell", "Records", "Held back", "Blockers", "Risk", "Cost", "PR"):
        t.add_column(col)
    for r in rows:
        t.add_row(r["id"], r["cell"], str(r["records"]), str(r["held_back"]), str(r["blockers"]), str(r["risk"]),
                  f"${r['cost_usd']:.4f}", r.get("pr_url") or "")
    con.print(t if rows else f"No {status} change sets.")


@app.command()
def approve(changeset_id: str, by: str = typer.Option(..., "--by"), note: str = typer.Option("", "--note"),
            no_pr: bool = typer.Option(False, "--no-pr", help="Approve without opening the pull request yet")) -> None:
    """Approve a pending change set; refused while any blocker remains. Then opens a PR (never merges)."""
    from . import approval
    try:
        res = approval.approve(changeset_id, by=by, note=note, open_pr=not no_pr)
    except approval.ApprovalError as e:
        con.print("[red]Not approved:[/red]")
        for r in e.reasons[:60]:
            con.print(f"  - {r}")
        raise typer.Exit(1)
    con.print(f"[green]Approved.[/green] Moved to {res['path']}")
    if res.get("pr_url"):
        con.print(f"Pull request: {res['pr_url']} (Chronos Atlas's checks decide; this tool never merges)")
    elif res.get("pr_error"):
        con.print(f"[yellow]PR not opened: {res['pr_error']}[/yellow]\nRetry: python -m chronos_research open-pr {changeset_id}")


@app.command("open-pr")
def open_pr(changeset_id: str) -> None:
    """Open the pull request for an already approved change set (e.g. after adding GITHUB_TOKEN)."""
    from . import approval, github_pr
    from .package import load
    status, folder = approval.find(changeset_id)
    if status != "approved":
        con.print("[red]Only approved change sets can be sent.[/red]"); raise typer.Exit(1)
    pr = github_pr.open_pr(load(folder))
    con.print(f"[green]Opened {pr['url']}[/green] on branch {pr['branch']}")


@app.command()
def reject(changeset_id: str, by: str = typer.Option(..., "--by"), reason: str = typer.Option(..., "--reason"),
           record: Optional[str] = typer.Option(None, help="Reject one record only, e.g. figures/x")) -> None:
    """Reject a change set (or one record). The reason is saved as a lesson for future runs."""
    from . import approval
    try:
        res = approval.reject(changeset_id, by=by, reason=reason, record=record)
    except approval.ApprovalError as e:
        con.print(f"[red]{e}[/red]"); raise typer.Exit(1)
    con.print(f"Rejected {record or changeset_id}." + (f" Lesson saved: {res['lesson']['rule']}" if res.get("lesson") else ""))


@app.command("eval")
def eval_cmd(providers: Optional[str] = typer.Option(None, help="Comma-separated providers to test (default: each configured free one)"),
             limit: int = typer.Option(0, help="Only the first N cases (0 = all)"),
             offline: bool = typer.Option(False, help="Use only cached fixture snapshots (no network)")) -> None:
    """Run research → verify → resolve on evals/golden.yaml; report accuracy, recall, traps and cost."""
    from . import evals
    res = evals.run_eval(providers.split(",") if providers else None, limit=limit, offline=offline)
    t = Table(title="Eval results (data/evals/history.jsonl)")
    for col in ("Provider/model", "Cases", "Accuracy", "Recall", "Traps caught", "Requests", "Cost", "Error"):
        t.add_column(col)
    for r in res:
        t.add_row(r["model"], str(r["cases"]), f"{r['accuracy']:.0%}" if r["accuracy"] is not None else "-",
                  f"{r['recall']:.0%}", f"{r['traps_caught']}/{r['traps']}", str(r["requests"]),
                  f"${r['cost_usd']:.4f}", (r.get("error") or "")[:60])
    con.print(t)


@app.command()
def doctor(llm: bool = typer.Option(True, "--llm/--no-llm", help="Send one tiny request to each provider"),
           github: bool = typer.Option(True, "--github/--no-github", help="Check GITHUB_TOKEN (read-only)")) -> None:
    """Check this computer: Python, keys (names only), providers, GitHub token scope, disk, RAM."""
    from . import doctor as doc
    rows = doc.run(llm=llm, github=github)
    t = Table(title=f"Doctor · data folder {settings.DATA}")
    t.add_column("")
    t.add_column("Check")
    t.add_column("Result")
    mark = {"ok": "[green]OK[/green]", "warn": "[yellow]WARN[/yellow]", "fail": "[red]FAIL[/red]", "info": "[dim]info[/dim]"}
    for status, check, detail in rows:
        t.add_row(mark[status], check, detail)
    con.print(t)
    fails = sum(1 for r in rows if r[0] == "fail")
    warns = sum(1 for r in rows if r[0] == "warn")
    con.print(f"{fails} failed, {warns} warnings." if fails or warns else "[green]All good.[/green]")
    raise typer.Exit(1 if fails else 0)


@app.command()
def nightly(dry: bool = typer.Option(False, help="Only write the brief, do not run")) -> None:
    """Pick the top gap cell, write a gap-fill brief and run it to a pending change set."""
    from . import approval, atlas, briefs, flow
    pending = {tuple(x["cell"].split(" × ")) for x in approval.list_changesets("pending")}
    cell = atlas.top_gap_cell(exclude=pending)
    b = briefs.from_cell(cell["region"], cell["period"], origin="nightly")
    p = briefs.save(b)
    con.print(f"Top gap: {b.cell} (gap {cell['gap']}). Brief: {p}")
    if not dry:
        res = flow.run_brief(b)
        con.print(res["message"])



@app.command()
def web(port: int = typer.Option(8765), host: str = typer.Option("127.0.0.1"),
        open_browser: bool = typer.Option(True, "--open/--no-open")) -> None:
    """Open the dashboard (Coverage, New run, Agents, Change Sets, Conflicts, Settings)."""
    import socket
    import threading
    import webbrowser

    import uvicorn

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex((host if host != "0.0.0.0" else "127.0.0.1", port)) == 0:
            con.print(f"[yellow]Port {port} is in use.[/yellow] Open http://{host}:{port} or use --port {port + 1}")
            raise typer.Exit(1)
    from .web.app import app as web_app
    url = f"http://{host}:{port}"
    con.print(f"[green]Dashboard on {url}[/green] (Ctrl+C to stop)")
    if open_browser and host in ("127.0.0.1", "localhost"):
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run(web_app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    app()
