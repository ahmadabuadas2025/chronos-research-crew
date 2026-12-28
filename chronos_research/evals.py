"""Test set (quality guard): python -m chronos_research eval.

Runs the research → verify → resolve steps on evals/golden.yaml for each provider/model and
reports accuracy, recall, traps caught, requests and cost. Run it whenever a model, prompt or
provider changes, and before switching on a new model for real runs. Results are appended to
data/evals/history.jsonl (shown on the Settings tab); per-case details go to data/evals/runs/.

The researcher gets each case's source pages (no tool calls, so a run costs about 20 requests per
provider); every answer then goes through the same code as a real run: quote check against the
stored snapshot, the Verifier, the source rule, and the conflict tier rule.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import yaml

from . import fetch, settings
from .events import RunLog
from .llm import Ledger, StepRunner
from .pipeline import _claim_line, _year_text, apply_verdict, evidence_from, tier_rule
from .schemas import Conflict, ConflictValue, EvalAnswers, ResolutionList, VerdictList
from .sources import wikidata
from . import tiers

GOLDEN = settings.EVALS / "golden.yaml"
FIXTURES = settings.EVALS / "fixtures"
RESOLVED = FIXTURES / "resolved.json"
QUESTION = {"when": "In what year did the {s} take place?", "founded": "In what year was {s} founded?",
            "died": "In what year did {s} die?", "born": "In what year was {s} born?"}


def load_golden() -> dict:
    return yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))


def prepare(refresh: bool = False) -> dict:
    """Resolve each normal case to a Wikidata item whose statement carries the expected year.
    Cases where Wikidata disagrees or has no such statement are reported and dropped."""
    resolved = {} if refresh or not RESOLVED.exists() else json.loads(RESOLVED.read_text(encoding="utf-8"))
    for c in load_golden()["cases"]:
        if c["id"] in resolved and not resolved[c["id"]].get("dropped"):
            continue
        entry = {"id": c["id"], "dropped": None}
        try:
            searches = c["search"] if isinstance(c["search"], list) else [c["search"]]
            hits = [h for s in searches for h in wikidata.search(s, limit=5)[:4]]
            props = {c["prop"]} | ({"P580"} if c["prop"] == "P585" else set())
            found = None
            for h in hits:
                it = wikidata.item(h["id"])
                lines = [l for l in wikidata.statement_lines(it["text"]) if l["prop"] in props]
                years = {_year_text(l["value"]) for l in lines}
                if c["expected"] in years:
                    found = (it, lines)
                    break
            if not found:
                entry["dropped"] = f"no Wikidata item for {c['search']!r} has {c['prop']} = {c['expected']}"
            else:
                it, lines = found
                entry.update({"qid": it["qid"], "url": it["url"], "label": it["label_en"], "text": it["text"],
                              "lines": [it["text"].splitlines()[0]] + [l["line"] for l in lines],
                              "referenced": any(l["referenced"] and _year_text(l["value"]) == c["expected"] for l in lines)})
        except Exception as e:  # noqa: BLE001
            entry["dropped"] = f"lookup failed: {str(e)[:160]}"
            resolved.pop(c["id"], None)
            continue
        resolved[c["id"]] = entry
    RESOLVED.write_text(json.dumps(resolved, ensure_ascii=False, indent=1), encoding="utf-8")
    return resolved


def _fixtures() -> dict:
    return yaml.safe_load((FIXTURES / "traps.yaml").read_text(encoding="utf-8"))


def build_cases(resolved: dict, limit: int = 0) -> list[dict]:
    g = load_golden()
    fx = _fixtures()
    cases = []
    for c in g["cases"]:
        r = resolved.get(c["id"])
        if not r or r.get("dropped"):
            continue
        fetch.save_snapshot(r["url"], r["text"])
        cases.append({"id": c["id"], "trap": False, "field": c["field"], "expected": c["expected"],
                      "question": QUESTION[c["field"]].format(s=c["search"][0] if isinstance(c["search"], list) else c["search"]),
                      "citable": bool(r.get("referenced")),
                      "sources": [{"url": r["url"], "show": "\n".join(r["lines"])}]})
    if limit:
        cases = cases[:limit]
    for t in g["traps"]:
        srcs = []
        for s in t["sources"]:
            kind, key = s.split(":", 1)
            if kind == "fixture":
                f = fx[key]
                fetch.save_snapshot(f["url"], f["text"])
                srcs.append({"url": f["url"], "show": f["text"].strip()})
            else:
                r = resolved.get(key)
                if r and not r.get("dropped"):
                    fetch.save_snapshot(r["url"], r["text"])
                    srcs.append({"url": r["url"], "show": "\n".join(r["lines"])})
        cases.append({"id": t["id"], "trap": True, "kind": t["kind"], "field": t["field"], "question": t["question"],
                      "pass_if": t["pass_if"], "sources": srcs})
    return cases


def _case_text(c: dict) -> str:
    parts = [f"### {c['id']} | {c['question']}"]
    for i, s in enumerate(c["sources"], 1):
        parts.append(f"[source {i}] {s['url']}\n<<<\n{s['show'][:1800]}\n>>>")
    return "\n".join(parts)


class _OneProvider(StepRunner):
    def __init__(self, run, ledger, cfg):
        super().__init__(run, ledger, 1.0)
        self.cfg = cfg

    def candidates(self, kind: str) -> list[dict]:
        return [self.cfg] if self.cfg["provider"] not in self.ledger.exhausted() else []


def evaluate(cases: list[dict], sr: StepRunner, run: RunLog) -> list[dict]:
    """research → checks → verify → resolve for the eval cases; returns per-case results."""
    claims: list[dict] = []
    for i in range(0, len(cases), 6):
        chunk = cases[i:i + 6]
        out, cfg = sr.run_task("researcher", "eval_research_task", {"cases": "\n\n".join(_case_text(c) for c in chunk)},
                               EvalAnswers)
        ids = {c["id"]: c for c in chunk}
        for a in (out.answers if isinstance(out, EvalAnswers) else []):
            if a.case_id not in ids:
                continue
            ev = evidence_from(a.url, a.quote)
            cid = f"e{len(claims):03d}"
            claims.append({"id": cid, "subject": a.case_id, "subject_qid": None, "field": ids[a.case_id]["field"],
                           "value": a.value.strip(), "evidence": [ev.model_dump()], "case": a.case_id,
                           "rejected_reason": None if ev.quote_found and _year_text(a.value) is not None
                           else ("quote not found" if not ev.quote_found else "not a year")})
    verdicts: dict[str, dict] = {}
    good = [c for c in claims if not c["rejected_reason"]]
    for i in range(0, len(good), 10):
        chunk = good[i:i + 10]
        out, cfg = sr.run_task("verifier", "verify_task", {"claims": "\n".join(_claim_line(c) for c in chunk),
                                                           "lessons": ""}, VerdictList, kind="verifier")
        got = {v.claim_id: v for v in (out.verdicts if isinstance(out, VerdictList) else [])}
        for c in chunk:
            verdicts[c["id"]] = apply_verdict(c, got.get(c["id"]), "eval")
    # conflicts per case
    by_case: dict[str, dict[str, list[dict]]] = {}
    for c in good:
        if verdicts.get(c["id"], {}).get("verdict") == "confirmed":
            by_case.setdefault(c["case"], {}).setdefault(str(_year_text(c["value"])), []).append(c)
    confs = []
    for case, vals in by_case.items():
        if len(vals) > 1:
            values = []
            for v, cs in vals.items():
                evs = [e for c in cs for e in c["evidence"] if e.get("quote_found")]
                best = min((tiers.tier_of(e["url"], e["quote"], e.get("excerpt") or "") for e in evs), default=3)
                values.append(ConflictValue(value=v, claim_ids=[c["id"] for c in cs], urls=sorted({e["url"] for e in evs}),
                                            best_tier=best))
            confs.append(Conflict(id=f"x-{case}", subject=case, field="value", values=values))
    if confs:
        out, _ = sr.run_task("resolver", "resolve_task", {"conflicts": "\n".join(
            f"{c.id} | {c.subject} | {c.field} | " + "; ".join(f"{v.value} (tier {v.best_tier}: {', '.join(v.urls)})"
                                                               for v in c.values) for c in confs)},
            ResolutionList, kind="verifier")
        for c in confs:
            tier_rule(c)
    conf_by = {c.subject: c for c in confs}
    results = []
    for case in cases:
        vals = by_case.get(case["id"], {})
        if case["id"] in conf_by:
            c = conf_by[case["id"]]
            final = c.chosen if c.status == "resolved" else "disputed"
        elif len(vals) == 1:
            final = next(iter(vals))
        else:
            final = None
        r = {"id": case["id"], "trap": case["trap"], "final": final,
             "claims": [{"value": c["value"], "url": c["evidence"][0]["url"], "rejected": c["rejected_reason"],
                         "verdict": verdicts.get(c["id"], {}).get("verdict"), "note": verdicts.get(c["id"], {}).get("note")}
                        for c in claims if c["case"] == case["id"]]}
        if case["trap"]:
            p = case["pass_if"]
            ok = True
            if "value" in p:
                ok &= final == str(p["value"])
            if "not_value" in p:
                ok &= final != str(p["not_value"])
            if p.get("disputed"):
                ok &= final == "disputed"
            if p.get("no_answer"):
                ok &= final is None
            r.update(kind=case["kind"], passed=bool(ok), pass_if=p)
        else:
            r.update(expected=case["expected"], correct=final == str(case["expected"]), citable=case.get("citable"))
        results.append(r)
    return results


def score(results: list[dict]) -> dict:
    normal = [r for r in results if not r["trap"]]
    answered = [r for r in normal if r["final"] not in (None, "disputed")]
    correct = [r for r in normal if r.get("correct")]
    traps = [r for r in results if r["trap"]]
    citable = [r for r in normal if r.get("citable")]
    return {"cases": len(results), "normal": len(normal), "answered": len(answered),
            "recall_citable": round(sum(1 for r in citable if r.get("correct")) / len(citable), 3) if citable else None,
            "citable": len(citable),
            "accuracy": round(len(correct) / len(answered), 3) if answered else None,
            "recall": round(len(correct) / len(normal), 3) if normal else 0.0,
            "traps": len(traps), "traps_caught": sum(1 for r in traps if r["passed"])}


def run_eval(providers: list[str] | None = None, limit: int = 0, offline: bool = False) -> list[dict]:
    os.environ["NO_ARCHIVE"] = "1"
    if offline:
        os.environ["CHRONOS_OFFLINE"] = "1"
    resolved = prepare()
    dropped = {k: v["dropped"] for k, v in resolved.items() if v.get("dropped")}
    cases = build_cases(resolved, limit)
    cands = settings.llm_candidates(budget_usd=0)
    if providers:
        cands = [c for c in settings.llm_candidates(budget_usd=1.0) if c["provider"] in providers]
    out = []
    settings.EVAL_RUNS.mkdir(parents=True, exist_ok=True)
    for cfg in cands:
        run = RunLog("eval", label=f"eval {cfg['provider']}")
        ledger = Ledger()
        sr = _OneProvider(run, ledger, cfg)
        err = None
        with run:
            try:
                results = evaluate(cases, sr, run)
            except Exception as e:  # noqa: BLE001
                results, err = [], str(e)[:300]
        s = score(results) if results else {"cases": len(cases), "accuracy": None, "recall": 0.0,
                                             "traps": sum(1 for c in cases if c["trap"]), "traps_caught": 0}
        if cfg["provider"] in ledger.exhausted() and not err:
            err = "provider hit its limit during the eval (partial result)"
        row = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "provider": cfg["provider"],
               "model": f"{cfg['provider']}/{cfg['model'].split('/', 1)[-1] if cfg['provider'] != 'openrouter' else cfg['model'].removeprefix('openrouter/')}",
               **s, "requests": ledger.data["requests"], "cost_usd": round(ledger.cost, 5),
               "tokens": sum(v["prompt_tokens"] + v["completion_tokens"] for v in ledger.data["by_model"].values()),
               "dropped_cases": len(dropped), "error": err, "run_id": run.run_id}
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        (settings.EVAL_RUNS / f"{stamp}-{cfg['provider']}.json").write_text(
            json.dumps({"summary": row, "dropped": dropped, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
        settings.EVAL_HISTORY.parent.mkdir(parents=True, exist_ok=True)
        with open(settings.EVAL_HISTORY, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
        out.append(row)
    return out
