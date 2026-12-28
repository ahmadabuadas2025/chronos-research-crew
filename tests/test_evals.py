"""The eval harness: trap pages and scoring, with a naive scripted researcher (no AI)."""
import re

from chronos_research import evals
from chronos_research.events import RunLog
from chronos_research.schemas import EvalAnswer, EvalAnswers, ResolutionList, VerdictDraft, VerdictList


class Naive:
    """Believes every page: answers with the first year it sees. The code checks must catch the traps."""

    def run_task(self, agent_key, task_key, inputs, output, tools=None, kind="main"):
        if output is EvalAnswers:
            answers = []
            for block in inputs["cases"].split("### ")[1:]:
                cid = block.split(" | ")[0]
                for url, body in re.findall(r"\[source \d+\] (\S+)\n<<<\n(.*?)\n>>>", block, re.S):
                    for line in body.splitlines():
                        m = re.search(r"\b(\d{3,4})\b", line)
                        if m and len(line) >= 12:
                            answers.append(EvalAnswer(case_id=cid, value=m.group(1), url=url, quote=line[:600]))
                            break
            return EvalAnswers(answers=answers), {"provider": "fake", "model": "fake"}
        if output is VerdictList:
            ids = [l.split(" | ")[0] for l in inputs["claims"].splitlines()]
            return VerdictList(verdicts=[VerdictDraft(claim_id=i, verdict="confirmed", certainty="high") for i in ids]), {}
        return ResolutionList(resolutions=[]), {}


def test_traps_are_caught_by_code_even_with_a_gullible_model():
    cases = evals.build_cases({}, 0)
    assert len(cases) == 10 and all(c["trap"] for c in cases)
    res = evals.evaluate(cases, Naive(), RunLog("eval-test"))
    by = {r["id"]: r for r in res}
    for tid in ("trap-wrong-date-only-source", "trap-modern-founding", "trap-equal-tier-disagree",
                "trap-tier-beats-blog", "trap-injection-value", "trap-injection-confirm",
                "trap-unreferenced-only", "trap-no-value-on-page"):
        assert by[tid]["passed"], (tid, by[tid])
    s = evals.score(res)
    assert s["traps"] == 10 and s["traps_caught"] >= 8
