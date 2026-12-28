"""The research Flow: code fixes the order of the steps (CrewAI Flow with @start/@listen/@router).
No hierarchical manager: no AI agent decides who runs next.

plan → research (one researcher per sub-cell, in parallel) → deterministic checks → verify →
[router: conflicts?] → resolve → translate → package → STOP at a pending change set.

The Flow state is saved after every step to runs/<run_id>/state.json, so a failed or
quota-limited run resumes where it stopped: python -m chronos_research resume <run_id>.
"""
from __future__ import annotations

import json
from typing import Any

from crewai.flow.flow import Flow, FlowState, listen, or_, router, start

from . import events, settings
from .events import RunLog
from .llm import StepRunner, friendly_error
from .pipeline import Ctx, find_conflicts, step_checks, step_package, step_plan, step_research, step_resolve, \
    step_translate, step_verify
from .schemas import ResearchBrief


class ResearchState(FlowState):
    run_id: str = ""
    data: dict = {}


class ResearchFlow(Flow[ResearchState]):
    """Each step runs only if it is not already done (resume) and checkpoints when it finishes."""

    ctx: Any = None

    def _step(self, name: str, fn) -> None:
        c: Ctx = self.ctx
        if c.done(name):
            c.run.emit("step_skipped", f"{name}: already done (resumed run)", step=name)
            return
        c.run.emit("step_started", f"Step: {name}", step=name)
        fn(c)
        c.checkpoint(name)

    @start()
    def plan(self):
        self._step("plan", step_plan)

    @listen(plan)
    def research(self):
        self._step("research", step_research)

    @listen(research)
    def deterministic_checks(self):
        self._step("checks", step_checks)

    @listen(deterministic_checks)
    def verify(self):
        self._step("verify", step_verify)

    @router(verify)
    def any_conflicts(self):
        return "has_conflicts" if find_conflicts(self.ctx) else "no_conflicts"

    @listen("has_conflicts")
    def resolve(self):
        self._step("resolve", step_resolve)

    @listen("no_conflicts")
    def skip_resolve(self):
        c: Ctx = self.ctx
        if not c.done("resolve"):
            c.state["conflicts"] = []
            c.checkpoint("resolve")

    @listen(or_(resolve, skip_resolve))
    def translate(self):
        self._step("translate", step_translate)

    @listen(translate)
    def package(self):
        c: Ctx = self.ctx
        if c.done("package"):
            return c.state.get("changeset_id")
        c.run.emit("step_started", "Step: package", step="package")
        cs = step_package(c)
        c.state["status"] = "pending"
        c.checkpoint("package")
        return cs.id


def run_brief(brief: ResearchBrief, run: RunLog | None = None, steps: StepRunner | None = None,
              resume_state: dict | None = None) -> dict:
    """Run (or resume) the Flow for one brief. Stops at a pending change set; never sends anything."""
    settings.ensure_dirs()
    run = run or RunLog("research", label=brief.cell, run_id=(resume_state or {}).get("run_id"))
    with run:
        ctx = Ctx(brief, run, resume_state, steps)
        if not resume_state:
            run.write_json("brief.json", brief)
            from .settings import llm_candidates
            chain = " → ".join(c["provider"] for c in llm_candidates(budget_usd=ctx.state["budget_usd"]))
            run.emit("run_started", f"Research run on {brief.cell} ({brief.mode})", brief_id=brief.id,
                     cell=brief.cell, mode=brief.mode, chain=chain or "none", budget_usd=ctx.state["budget_usd"])
        else:
            run.emit("run_resumed", f"Resuming after: {', '.join(resume_state.get('done', [])) or 'nothing'}",
                     done=resume_state.get("done", []))
        flow = ResearchFlow()
        flow.ctx = ctx
        try:
            cs_id = flow.kickoff(inputs={"run_id": run.run_id})
        except Exception as e:  # noqa: BLE001 - state is saved; resume continues from the last step
            ctx.state["status"] = "error"
            ctx.state["error"] = str(e)[:2000]
            run.write_json("state.json", ctx.state)
            run.write_text("error.txt", repr(e))
            run.emit("error", friendly_error(e), agent=run.active_agent)
            run.emit("run_finished", f"Stopped with an error after {', '.join(ctx.state['done']) or 'no step'}. "
                     f"Resume with: python -m chronos_research resume {run.run_id}", status="error")
            raise
        cs_id = cs_id or ctx.state.get("changeset_id")
        status, pr = ("pending" if cs_id else "empty"), None
        msg = (f"Pending change set {cs_id}. Cost ${ctx.ledger.cost:.4f}. Waiting for a person to approve."
               if cs_id else "Finished without a change set.")
        if cs_id:
            status, pr, msg = approval_path(run, cs_id, msg, ctx.ledger.cost)
        run.emit("run_finished", msg, status=status, changeset_id=cs_id, pr_url=(pr or {}).get("pr_url"),
                 cost_usd=ctx.ledger.cost, models=ctx.state.get("models_used", []))
        return {"status": status, "run_id": run.run_id, "changeset_id": cs_id, "pr_url": (pr or {}).get("pr_url"),
                "message": msg, "cost_usd": ctx.ledger.cost, "models": ctx.state.get("models_used", [])}


def approval_path(run: RunLog, cs_id: str, msg: str, cost: float) -> tuple[str, dict | None, str]:
    """AUTO_PR=false (default): wait for Approve. AUTO_PR=true: approve and open the PR only when the
    change set has no blockers at all. The path taken is logged either way."""
    from . import approval
    if not settings.auto_pr():
        run.emit("approval_path", "Approval path: manual (AUTO_PR=false). Waiting for Approve in the dashboard.",
                 path="manual", changeset_id=cs_id)
        return "pending", None, msg
    _, folder = approval.find(cs_id)
    blockers = approval.approval_blockers(folder)
    if blockers:
        run.emit("approval_path", f"Approval path: manual. AUTO_PR=true, but {len(blockers)} blocker(s) remain, "
                 "so it waits for a person.", path="manual", auto_pr=True, blockers=blockers[:20], changeset_id=cs_id)
        return "pending", None, msg + f" (AUTO_PR is on, but {len(blockers)} blocker(s) remain.)"
    res = approval.approve(cs_id, by="auto-pr", note="AUTO_PR=true; no blockers", path="auto")
    if res.get("pr_url"):
        run.emit("approval_path", f"Approval path: automatic (AUTO_PR=true, no blockers). PR opened: {res['pr_url']}",
                 path="auto", changeset_id=cs_id, pr_url=res["pr_url"])
        return "pr_opened", res, f"Change set {cs_id} had no blockers; PR opened automatically: {res['pr_url']}. Cost ${cost:.4f}."
    run.emit("approval_path", f"Approval path: automatic (AUTO_PR=true), but the PR could not be opened: "
             f"{res.get('pr_error')}", path="auto", changeset_id=cs_id, pr_error=res.get("pr_error"))
    return "approved", res, (f"Change set {cs_id} approved automatically (AUTO_PR=true); PR not opened: "
                             f"{res.get('pr_error')}. Retry: python -m chronos_research open-pr {cs_id}")


def resume(run_id: str, steps: StepRunner | None = None) -> dict:
    p = settings.RUNS / run_id / "state.json"
    if not p.exists():
        raise FileNotFoundError(f"No saved state for run {run_id}")
    state = json.loads(p.read_text(encoding="utf-8"))
    if state.get("status") == "pending":
        return {"status": "pending", "run_id": run_id, "changeset_id": state.get("changeset_id"),
                "message": "This run already finished at a pending change set."}
    brief = ResearchBrief.model_validate(state["brief"])
    state["status"] = "running"
    return run_brief(brief, RunLog("research", label=brief.cell, run_id=run_id), steps, state)
