"""The work of each Flow step. Code does everything that can be code (fetching and caching,
quote matching, schema validation, duplicate removal, coordinates, licence checks); agents
(through llm.StepRunner) only do what needs judgement. Every agent step has a built-in-rules
fallback, so a run that runs out of models still ends cleanly at a pending change set.

The state is a plain JSON dict, saved after every step (runs/<run_id>/state.json).
"""
from __future__ import annotations

import hashlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from typing import Any

from . import atlas, checks, events, fetch, lessons, settings, tiers
from .events import RunLog
from .llm import Ledger, StepRunner
from .quote import find_quote, excerpt_around, quote_in
from .schemas import (Claim, ClaimList, Conflict, ConflictValue, Evidence, ImagePickList, ManagerReview, Plan,
                      PlanQuestion, RecordChange, ResearchBrief, ResearchResult, ResolutionList, TranslationList,
                      VerdictList, ChangeSet)
from .sources import web, wikidata
from .tools import build_tools

STEPS = ["plan", "research", "checks", "verify", "resolve", "translate", "package"]
FIELD_BY_PROP = {"event": {"P585": "when", "P580": "start", "P582": "end"},
                 "city": {"P571": "founded"},
                 "figure": {"P569": "born", "P570": "died"},
                 "document": {"P577": "when", "P571": "when"}}
KIND_TABLE = {"event": "events", "city": "events", "figure": "figures", "document": "documents"}
MILITARY = {"battle", "siege", "naval battle", "military campaign", "war", "conquest", "invasion", "sack",
            "war of succession"}
SCHOLAR_WORDS = ("scholar", "poet", "historian", "jurist", "theologian", "philosopher", "mathematician",
                 "astronomer", "physician", "grammarian", "writer", "translator", "muhaddith", "faqih",
                 "geographer", "chemist", "alchemist", "scientist", "linguist", "musician", "calligrapher")
RULER_WORDS = ("caliph", "sultan", "emir", "amir", "king", "monarch", "ruler", "vizier", "governor", "shah",
               "emperor", "khan")
MILITARY_WORDS = ("military", "general", "commander", "soldier")
LANG_BY_QID = {"Q13955": "ar", "Q9168": "fa", "Q35497": "grc", "Q397": "la", "Q9288": "he", "Q33538": "syc",
               "Q256": "tr", "Q36155": "ota", "Q1860": "en", "Q150": "fr"}


def today() -> str:
    return date.today().isoformat()


class Ctx:
    """Everything one run needs: the brief, its log, its state and the model chain."""

    def __init__(self, brief: ResearchBrief, run: RunLog, state: dict | None = None, steps: StepRunner | None = None):
        self.brief = brief
        self.run = run
        self.state = state or {"run_id": run.run_id, "brief": brief.model_dump(mode="json"), "done": [],
                               "status": "running", "ledger": None}
        budget = min(brief.budget_usd, settings.run_budget_usd()) if brief.budget_usd > 0 else 0.0
        self.state["budget_usd"] = budget
        self.ledger = Ledger(self.state.get("ledger"))
        self.steps = steps or StepRunner(run, self.ledger, budget)
        self.bbox = atlas.region(brief.region)["bbox"]

    def checkpoint(self, step: str) -> None:
        if step not in self.state["done"]:
            self.state["done"].append(step)
        self.state["ledger"] = self.ledger.data
        self.state["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.run.write_json("state.json", self.state)
        self.run.emit("checkpoint", f"Saved state after {step}", step=step, done=self.state["done"])

    def done(self, step: str) -> bool:
        return step in self.state["done"]

    def model_name(self, cfg: dict | None) -> str:
        if not cfg:
            return "built-in rules"
        return cfg["model"] if cfg["model"].startswith(cfg["provider"]) else f"{cfg['provider']}/{cfg['model']}"

    def used(self, cfg: dict | None) -> None:
        name = self.model_name(cfg)
        self.state.setdefault("models_used", [])
        if name not in self.state["models_used"]:
            self.state["models_used"].append(name)


# ================================================================= plan


def sub_cells(start: int, end: int, size: int = 100) -> list[str]:
    if end - start <= size + 20:
        return [f"{start}–{end}"]
    out, a = [], start
    while a < end:
        b = min(end, a + size)
        if end - b < size // 3:
            b = end
        out.append(f"{a}–{b}")
        a = b
    return out


def rules_plan(brief: ResearchBrief, subs: list[str]) -> Plan:
    qs = []
    for s in subs:
        if "events" in brief.want:
            qs.append(PlanQuestion(kind="event", sub_cell=s, question=f"Major battles, treaties and revolts in {brief.region} {s}"))
        if "figures" in brief.want:
            qs.append(PlanQuestion(kind="figure", sub_cell=s, question=f"Rulers and scholars who died in {brief.region} {s}"))
        if "cities" in brief.want:
            qs.append(PlanQuestion(kind="city", sub_cell=s, question=f"Cities founded in {brief.region} {s}"))
        if "documents" in brief.want:
            qs.append(PlanQuestion(kind="document", sub_cell=s, question=f"Major written works from {brief.region} {s}"))
    return Plan(questions=qs, notes="planned by the built-in rules")


def step_plan(ctx: Ctx) -> None:
    b = ctx.brief
    subs = [b.period] if b.mode == "verify-fix" else sub_cells(b.start, b.end)
    existing = atlas.existing_in_cell(b.region, b.start, b.end)
    ctx.state["sub_cells"] = subs
    ctx.state["existing"] = existing
    if b.mode == "verify-fix":
        ctx.state["plan"] = Plan(questions=[PlanQuestion(kind="event", question=f"Re-check {r}") for r in b.target_records],
                                 notes="verify-fix: re-check the target records only").model_dump()
        return
    inputs = {"brief": b.model_dump_json(include={"mode", "region", "period", "focus", "want", "question"}),
              "cell": b.cell, "focus": b.focus, "want": ", ".join(b.want), "max_records": b.max_records,
              "sub_cells": ", ".join(subs), "question": b.question or "",
              "existing": "; ".join(f"{k}: {', '.join(v[:25]) or 'none'}" for k, v in existing.items()),
              "lessons": lessons.prompt_block("planner", b.region), "max_questions": 4 * len(subs) + 2}
    out, cfg = ctx.steps.run_task("planner", "plan_task", inputs, Plan)
    ctx.used(cfg)
    plan = out if isinstance(out, Plan) and out.questions else rules_plan(b, subs)
    ctx.state["plan"] = plan.model_dump()
    ctx.run.write_json("01_plan.json", plan)


# ================================================================= research


def _claim_id(subject: str, field: str, value: str, url: str) -> str:
    return "c" + hashlib.sha1(f"{subject}|{field}|{value}|{url}".encode()).hexdigest()[:8]


def evidence_from(url: str, quote: str, found_by: str = "researcher") -> Evidence:
    """Fill an Evidence from the crew's own stored snapshot of the URL (never from a model)."""
    snap = fetch.snapshot_for_url(url)
    ev = Evidence(url=snap["url"] if snap else url, quote=quote.strip(), found_by=found_by)
    if not snap:
        ev.quote_found = False
        return ev
    ev.snapshot_sha256 = snap["sha256"]
    ev.snapshot_path = f"snapshots/{snap['sha256']}.txt"
    m = find_quote(snap["text"], ev.quote)
    ev.quote_found = m is not None
    if m:
        ev.excerpt = excerpt_around(snap["text"], m)
    ev.retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    ev.source_tier = tiers.tier_of(ev.url, ev.quote, ev.excerpt or "")
    return ev


def _year_text(v: str) -> int | None:
    m = re.fullmatch(r"\s*(-?\d{1,4})\s*", v or "")
    return int(m.group(1)) if m and int(m.group(1)) != 0 else None


def harvest(ctx: Ctx, sub: str) -> list[dict]:
    """Candidates for a sub-cell from Wikidata SPARQL (code), with each item's statements snapshot."""
    b = ctx.brief
    from .schemas import parse_period
    s, e = parse_period(sub)
    per = max(6, b.max_records // max(1, len(ctx.state["sub_cells"])))
    jobs = []
    if "events" in b.want:
        jobs.append(("event", lambda: wikidata.harvest_events(ctx.bbox, s, e, per)))
    if "figures" in b.want:
        jobs.append(("figure", lambda: wikidata.harvest_figures(ctx.bbox, s, e, per, b.focus)))
    if "cities" in b.want:
        jobs.append(("city", lambda: wikidata.harvest_cities(ctx.bbox, s, e, max(4, per // 3))))
    if "documents" in b.want:
        jobs.append(("document", lambda: wikidata.harvest_documents(ctx.bbox, s, e, max(4, per // 3))))
    rows: list[dict] = []
    for kind, fn in jobs:
        try:
            got = fn()
            ctx.run.emit("tool_call", f"Wikidata query: {kind}s in {b.region} {sub} → {len(got)}", agent="researcher",
                         tool="wikidata_sparql", kind=kind, count=len(got))
            rows += got
        except Exception as ex:  # noqa: BLE001
            ctx.run.emit("warning", f"Wikidata {kind} query failed for {sub}: {str(ex)[:160]}", agent="researcher")
    out = []
    seen = set()
    for r in rows:
        if r["qid"] in seen:
            continue
        seen.add(r["qid"])
        table = KIND_TABLE[r["kind"]]
        if atlas.find_existing(table, r["qid"], "", None):
            ctx.state.setdefault("already_in_atlas", []).append(r["qid"])
            continue
        try:
            it = wikidata.item(r["qid"])
        except Exception as ex:  # noqa: BLE001
            ctx.run.emit("warning", f"Could not read {r['qid']}: {str(ex)[:120]}", agent="researcher")
            continue
        facts = []
        for st in wikidata.statement_lines(it["text"]):
            field = FIELD_BY_PROP[r["kind"]].get(st["prop"])
            if field:
                facts.append({"prop": st["prop"], "field": field, "value": st["value"], "year": _year_text(st["value"]),
                              "referenced": st["referenced"], "line": st["line"]})
        lines = wikidata.statement_lines(it["text"])
        occ = [l["value"] for l in lines if l["prop"] in ("P106", "P39")]
        out.append({**r, "label_en": it["label_en"], "label_ar": it["label_ar"], "sitelinks": it["sitelinks"],
                    "url": it["url"], "sha256": it["sha256"], "coords": it["coords"] or ((r["lon"], r["lat"]) if r.get("lon") is not None else None),
                    "coords_prop": "P625" if it["coords"] else ("P276" if r.get("lon") is not None else None),
                    "gender": it["gender"], "facts": facts, "occupations": occ[:6],
                    "instance_of": it["instance_of"][:4],
                    "citizenship": [re.match(r"(Q\d+)", l["value"]).group(1) for l in lines
                                    if l["prop"] == "P27" and re.match(r"Q\d+", l["value"])],
                    "languages": [re.match(r"(Q\d+)", l["value"]).group(1) for l in lines
                                  if l["prop"] == "P407" and re.match(r"Q\d+", l["value"])],
                    "authors": [re.match(r"(Q\d+)", l["value"]).group(1) for l in lines
                                if l["prop"] == "P50" and re.match(r"Q\d+", l["value"])],
                    "companion": any("companion" in l["line"].lower() or "sahab" in l["line"].lower() for l in lines),
                    "sub_cell": sub})
    return out


def candidate_table(cands: list[dict]) -> str:
    rows = []
    for c in cands:
        f = "; ".join(f"{x['field']}={x['value']} (refs: {'yes' if x['referenced'] else 'no'})" for x in c["facts"][:4]) or "no date"
        rows.append(f"{c['qid']} | {c['kind']} | {c['label_en']} | {c.get('class') or ''} | {c['sitelinks']} | {f}")
    return "\n".join(rows)


def claims_from_candidate(c: dict, model: str) -> list[Claim]:
    out = []
    for f in c["facts"]:
        if f["year"] is None:
            continue
        quote = f["line"][:600]
        ev = evidence_from(c["url"], quote)
        out.append(Claim(id=_claim_id(c["qid"], f["field"], str(f["year"]), c["url"] + quote), subject=c["label_en"] or c["qid"],
                         subject_qid=c["qid"], kind=c["kind"], field=f["field"], value=str(f["year"]),
                         evidence=[ev], sub_cell=c["sub_cell"], researcher_model=model,
                         coords=tuple(c["coords"]) if c.get("coords") else None, label_ar=c.get("label_ar")))
    return out


def corroborate_name(ctx: Ctx, c: dict) -> list[Claim]:
    """Code: find a tier-1/2 page that names a figure (and ideally its death year) and quote the
    sentence. Only readable, allowed hosts; nothing is guessed."""
    name = c.get("label_en") or ""
    if not name:
        return []
    died = next((f["year"] for f in c["facts"] if f["field"] == "died" and f["year"]), None)
    q = f'"{name}"' + (f" {died}" if died else "") + " history"
    try:
        results = web.web_search(q, 8)
    except Exception:  # noqa: BLE001
        return []
    out: list[Claim] = []
    for r in sorted(results, key=lambda x: x["tier"]):
        if r["tier"] > 2 or not r["readable"]:
            continue
        try:
            page = web.read_source(r["url"])
        except Exception:  # noqa: BLE001
            continue
        sent = _sentence_with(page["text"], name, str(died) if died else None)
        if not sent:
            continue
        ev = evidence_from(page["url"], sent)
        if not ev.quote_found:
            continue
        out.append(Claim(id=_claim_id(c["qid"], "name", name, page["url"]), subject=name, subject_qid=c["qid"],
                         kind=c["kind"], field="name", value=name, evidence=[ev], sub_cell=c["sub_cell"],
                         researcher_model="code (search + quote match)"))
        if died and str(died) in sent:
            out.append(Claim(id=_claim_id(c["qid"], "died", str(died), page["url"]), subject=name, subject_qid=c["qid"],
                             kind=c["kind"], field="died", value=str(died), evidence=[ev.model_copy()],
                             sub_cell=c["sub_cell"], researcher_model="code (search + quote match)"))
        break
    return out


def _sentence_with(text: str, name: str, year: str | None) -> str | None:
    best = None
    for sent in re.split(r"(?<=[.!?])\s+|\n", text):
        s = sent.strip()
        if not (12 <= len(s) <= 600) or not quote_in(s, name):
            continue
        if year and re.search(rf"(?<!\d){year}(?!\d)", s):
            return s
        best = best or s
    return best


def research_sub(ctx: Ctx, sub: str) -> dict:
    """One Regional Researcher for one sub-cell: code harvest, then the agent selects and adds sources."""
    events.bind(ctx.run)
    b = ctx.brief
    cands = harvest(ctx, sub)
    ctx.run.emit("handoff", f"Code found {len(cands)} new candidates for {sub}; handing to the researcher",
                 agent="researcher", sub_cell=sub, candidates=len(cands))
    qs = [q for q in ctx.state["plan"]["questions"] if not q.get("sub_cell") or q["sub_cell"] == sub]
    max_keep = max(4, b.max_records // max(1, len(ctx.state["sub_cells"])))
    inputs = {"region": b.region, "sub_cell": sub, "focus": b.focus,
              "questions": "\n".join(f"- [{q['kind']}] {q['question']}" for q in qs) or "- the most important items",
              "candidates": candidate_table(cands[:40]) or "(none found)",
              "lessons": lessons.prompt_block("researcher", b.region),
              "existing": "; ".join(sum(ctx.state["existing"].values(), [])[:30]) or "none",
              "max_keep": max_keep, "max_claims": 12}
    out, cfg = ctx.steps.run_task("researcher", "research_task", inputs, ResearchResult,
                                  tools=build_tools(["wikidata_item", "wikidata_search", "read_source", "web_search",
                                                     "wikipedia_sources", "pleiades_search", "check_quote"]))
    ctx.used(cfg)
    model = ctx.model_name(cfg)
    known = {c["qid"]: c for c in cands}
    if isinstance(out, ResearchResult) and out.keep:
        keep = [q for q in out.keep if q in known][:max_keep]
    else:
        keep = [c["qid"] for c in cands][:max_keep]
        ctx.run.emit("agent_thought", "Kept the best-known candidates by the built-in rules", agent="researcher")
    claims: list[Claim] = []
    for q in keep:
        claims += claims_from_candidate(known[q], model)
        if known[q]["kind"] == "figure":
            claims += corroborate_name(ctx, known[q])
    for d in (out.claims if isinstance(out, ResearchResult) else []):
        ev = evidence_from(d.url, d.quote)
        c = Claim(id=_claim_id(d.subject_qid or d.subject, d.field, d.value, d.url), subject=d.subject,
                  subject_qid=d.subject_qid if d.subject_qid and re.fullmatch(r"Q\d+", d.subject_qid) else None,
                  kind=d.kind, field=d.field, value=d.value.strip(), evidence=[ev], sub_cell=sub, researcher_model=model)
        cand = known.get(c.subject_qid or "")
        if cand:
            c.coords = tuple(cand["coords"]) if cand.get("coords") else None
            c.label_ar = cand.get("label_ar")
        claims.append(c)
    return {"sub_cell": sub, "candidates": cands, "kept": keep, "claims": [c.model_dump() for c in claims],
            "model": model}


def step_research(ctx: Ctx) -> None:
    if ctx.brief.mode == "verify-fix":
        return step_research_verify_fix(ctx)
    results = ctx.state.setdefault("research", {})
    todo = [s for s in ctx.state["sub_cells"] if s not in results]
    with ThreadPoolExecutor(max_workers=min(settings.research_parallel(), max(1, len(todo)))) as pool:
        for res in pool.map(lambda s: research_sub(ctx, s), todo):
            results[res["sub_cell"]] = res
            ctx.run.write_json(f"02_research_{res['sub_cell'].replace('–', '-')}.json", res)
            ctx.state["ledger"] = ctx.ledger.data
            ctx.run.write_json("state.json", ctx.state)  # partial checkpoint per researcher
    claims = [c for r in results.values() for c in r["claims"]]
    ctx.state["claims"] = claims
    ctx.state["candidates"] = {c["qid"]: {k: c[k] for k in ("qid", "kind", "label_en", "label_ar", "sitelinks", "class",
                                                            "coords", "coords_prop", "gender", "occupations",
                                                            "citizenship", "languages", "authors", "companion",
                                                            "sub_cell", "instance_of")}
                               for r in results.values() for c in r["candidates"]}


def step_research_verify_fix(ctx: Ctx) -> None:
    claims, cands, targets = [], {}, []
    for ref in ctx.brief.target_records:
        hit = atlas.record_by_ref(ref)
        if not hit:
            ctx.run.emit("warning", f"{ref} is not in the atlas", agent="researcher")
            continue
        table, rec = hit
        targets.append({"ref": ref, "table": table, "record": rec})
        qid = rec.get("wikidata_qid")
        if not qid:
            continue
        kind = "figure" if table == "figures" else "document" if table == "documents" else "event"
        try:
            it = wikidata.item(qid)
        except Exception as ex:  # noqa: BLE001
            ctx.run.emit("warning", f"Could not read {qid}: {ex}", agent="researcher")
            continue
        facts = [{"prop": st["prop"], "field": FIELD_BY_PROP[kind][st["prop"]], "value": st["value"],
                  "year": _year_text(st["value"]), "referenced": st["referenced"], "line": st["line"]}
                 for st in wikidata.statement_lines(it["text"]) if st["prop"] in FIELD_BY_PROP[kind]]
        c = {"qid": qid, "kind": kind, "label_en": atlas.name_of(table, rec), "label_ar": it["label_ar"],
             "url": it["url"], "facts": facts, "coords": it["coords"], "sub_cell": ctx.brief.period,
             "sitelinks": it["sitelinks"]}
        cands[qid] = c
        claims += [x.model_dump() for x in claims_from_candidate(c, "code (verify-fix)")]
    ctx.state["targets"] = targets
    ctx.state["claims"] = claims
    ctx.state["candidates"] = cands
    ctx.state["research"] = {}


# ================================================================= deterministic checks


def subject_key(c: dict) -> str:
    return c.get("subject_qid") or atlas.fold_name(c["subject"])


def step_checks(ctx: Ctx) -> None:
    """Quote check, tiers, duplicates (within the run and against the atlas), coordinates."""
    merged: dict[tuple, dict] = {}
    for c in ctx.state["claims"]:
        key = (subject_key(c), c["field"], c["value"])
        if key in merged:
            urls = {e["url"] + e["quote"] for e in merged[key]["evidence"]}
            merged[key]["evidence"] += [e for e in c["evidence"] if e["url"] + e["quote"] not in urls]
        else:
            merged[key] = json.loads(json.dumps(c))
    out = []
    for c in merged.values():
        reasons = []
        for e in c["evidence"]:
            r = checks.quote_check(e)
            e["quote_found"] = r is None
            if r:
                e["check"] = r
        good = [e for e in c["evidence"] if e.get("quote_found")]
        if not good:
            reasons.append("quote_check: " + (c["evidence"][0].get("check") or "no source") if c["evidence"] else "no source")
        if c["field"] not in ("name", "title", "place") and _year_text(c["value"]) is None:
            reasons.append(f"value {c['value']!r} is not a single year")
        c["rejected_reason"] = "; ".join(reasons) or None
        out.append(c)
    ctx.state["claims"] = out
    n_bad = sum(1 for c in out if c["rejected_reason"])
    ctx.run.emit("checks", f"Deterministic checks: {len(out)} claims, {n_bad} failed the quote/value checks",
                 claims=len(out), failed=n_bad)


# ================================================================= verify


def _claim_line(c: dict) -> str:
    srcs = []
    for i, e in enumerate([e for e in c["evidence"] if e.get("quote_found")][:3], 1):
        srcs.append(f"[{i}] {e['url']} (tier {e.get('source_tier')}): \"{e['quote'][:400]}\"")
    return f"{c['id']} | {c['subject']} | {c['field']} = {c['value']} | " + " ".join(srcs)


def step_verify(ctx: Ctx, batch: int = 10) -> None:
    claims = [c for c in ctx.state["claims"] if not c.get("rejected_reason")]
    verdicts: dict[str, dict] = ctx.state.setdefault("verdicts", {})
    todo = [c for c in claims if c["id"] not in verdicts]
    tools = build_tools(["read_source", "web_search", "wikidata_item", "check_quote"])
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        inputs = {"claims": "\n".join(_claim_line(c) for c in chunk),
                  "lessons": lessons.prompt_block("verifier", ctx.brief.region)}
        out, cfg = ctx.steps.run_task("verifier", "verify_task", inputs, VerdictList, tools=tools, kind="verifier")
        ctx.used(cfg)
        got = {v.claim_id: v for v in (out.verdicts if isinstance(out, VerdictList) else [])}
        for c in chunk:
            v = got.get(c["id"])
            verdicts[c["id"]] = apply_verdict(c, v, ctx.model_name(cfg))
        ctx.state["ledger"] = ctx.ledger.data
        ctx.run.write_json("state.json", ctx.state)  # partial checkpoint per batch
    n_ok = sum(1 for v in verdicts.values() if v["verdict"] == "confirmed")
    ctx.run.emit("verified", f"Verifier: {n_ok} of {len(verdicts)} claims confirmed", agent="verifier",
                 confirmed=n_ok, total=len(verdicts))


def apply_verdict(c: dict, v: Any, model: str) -> dict:
    """Merge the agent's verdict with the deterministic rules. The agent can only make it stricter."""
    note, checks_done = "", {}
    if v is None:
        return {"verdict": "rejected", "certainty": "low", "note": "no verdict from the verifier (rejected)",
                "model": model, "checks": {}}
    if v.second_url and v.second_quote:
        try:
            web.read_source(v.second_url) if not fetch.snapshot_for_url(v.second_url) else None
            ev = evidence_from(v.second_url, v.second_quote, "verifier")
            if ev.quote_found:
                c["evidence"].append(ev.model_dump())
                checks_done["second_source"] = "pass"
            else:
                checks_done["second_source"] = "quote not found on the second page"
        except Exception as ex:  # noqa: BLE001
            checks_done["second_source"] = f"unreadable: {str(ex)[:80]}"
    rule = checks.source_rule([e for e in c["evidence"] if e.get("quote_found")])
    checks_done["quote_check"] = "pass"
    checks_done["source_rule"] = rule or "pass"
    verdict = v.verdict
    if verdict == "confirmed" and rule:
        verdict, note = "rejected", f"source rule: {rule}"
    elif verdict == "uncertain":
        verdict, note = "rejected", "the verifier could not confirm it"
    return {"verdict": verdict, "certainty": v.certainty, "note": "; ".join(x for x in (v.note, note) if x),
            "model": model, "checks": checks_done}


# ================================================================= resolve conflicts


def find_conflicts(ctx: Ctx) -> list[Conflict]:
    groups: dict[tuple, dict[str, list[dict]]] = {}
    for c in ctx.state["claims"]:
        if ctx.state["verdicts"].get(c["id"], {}).get("verdict") != "confirmed":
            continue
        groups.setdefault((subject_key(c), c["field"]), {}).setdefault(c["value"], []).append(c)
    out = []
    for (key, field), vals in groups.items():
        if len(vals) < 2:
            continue
        values = []
        for value, cs in vals.items():
            evs = [e for c in cs for e in c["evidence"] if e.get("quote_found")]
            best = min((max(tiers.tier_of(e["url"], e["quote"], e.get("excerpt") or ""),
                            tiers.atlas_tier_of(e["url"], e["quote"], e.get("excerpt") or "")) for e in evs), default=3)
            values.append(ConflictValue(value=value, claim_ids=[c["id"] for c in cs],
                                        urls=sorted({e["url"] for e in evs}), best_tier=best))
        cid = "x" + hashlib.sha1(f"{key}|{field}".encode()).hexdigest()[:7]
        out.append(Conflict(id=cid, subject=next(iter(vals.values()))[0]["subject"], field=field, values=values))
    return out


def tier_rule(conf: Conflict) -> Conflict:
    """Code decides: one value with the single best tier wins; equal tiers -> disputed, no pick."""
    best = min(v.best_tier for v in conf.values)
    top = [v for v in conf.values if v.best_tier == best]
    if len(top) == 1:
        conf.chosen = top[0].value
        conf.status = "resolved"
        conf.resolved_by = conf.resolved_by or "tier rule (code)"
    else:
        conf.chosen = None
        conf.status = "disputed"
        conf.resolved_by = ""
    return conf


def step_resolve(ctx: Ctx) -> None:
    confs = find_conflicts(ctx)
    if confs:
        inputs = {"conflicts": "\n".join(
            f"{c.id} | {c.subject} | {c.field} | " + "; ".join(f"{v.value} (tier {v.best_tier}: {', '.join(v.urls[:2])})"
                                                               for v in c.values) for c in confs)}
        out, cfg = ctx.steps.run_task("resolver", "resolve_task", inputs, ResolutionList, kind="verifier")
        ctx.used(cfg)
        got = {r.conflict_id: r for r in (out.resolutions if isinstance(out, ResolutionList) else [])}
        for c in confs:
            r = got.get(c.id)
            if r:
                c.rationale = r.rationale
                c.resolved_by = "conflict resolver + tier rule"
            tier_rule(c)
            if r and r.chosen and c.chosen and r.chosen != c.chosen:
                c.rationale += f" (The resolver preferred {r.chosen}; the tier rule keeps {c.chosen}.)"
            if r and r.chosen and c.status == "disputed":
                c.rationale += f" (The resolver suggested {r.chosen}, but the sources are equally strong: a person decides.)"
    ctx.state["conflicts"] = [c.model_dump() for c in confs]
    ctx.run.emit("conflicts", f"{len(confs)} conflicts: {sum(1 for c in confs if c.status == 'resolved')} resolved by tier, "
                 f"{sum(1 for c in confs if c.status == 'disputed')} disputed", agent="resolver")


# ================================================================= build records (before translation)


def _importance(sitelinks: int) -> int:
    return 4 if sitelinks >= 80 else 3 if sitelinks >= 40 else 2 if sitelinks >= 15 else 1


def _figure_kind(occ: list[str]) -> str:
    blob = " ".join(occ).lower()
    if any(w in blob for w in RULER_WORDS):
        return "ruler"
    if any(w in blob for w in SCHOLAR_WORDS):
        return "scholar"
    if any(w in blob for w in MILITARY_WORDS):
        return "military"
    return "other"


def _roles(occ: list[str]) -> list[str]:
    out = []
    for o in occ:
        m = re.match(r"Q\d+ \((.+)\)$", o)
        lab = (m.group(1) if m else o).strip()
        if lab and lab != "?":
            s = checks.slug(lab)
            if s not in out:
                out.append(s)
    return out[:3]


def build_drafts(ctx: Ctx) -> None:
    """Confirmed facts -> draft atlas records (English only; Arabic comes from the Translator)."""
    model_by_subject: dict[str, set] = {}
    disputed = {(c["subject"], c["field"]): c for c in ctx.state.get("conflicts", [])}
    chosen = {}
    for c in ctx.state.get("conflicts", []):
        for v in c["values"]:
            for cid in v["claim_ids"]:
                chosen[cid] = (c, v["value"])
    facts: dict[str, dict[str, list[dict]]] = {}
    subj_info: dict[str, dict] = {}
    for c in ctx.state["claims"]:
        vd = ctx.state["verdicts"].get(c["id"])
        if not vd or vd["verdict"] != "confirmed":
            continue
        key = subject_key(c)
        conf = chosen.get(c["id"])
        if conf and conf[0]["status"] == "resolved" and conf[0]["chosen"] != c["value"]:
            continue  # an alternative: kept in the conflict record, not in the field
        facts.setdefault(key, {}).setdefault(c["field"], []).append({**c, "verdict": vd})
        subj_info.setdefault(key, {"subject": c["subject"], "qid": c.get("subject_qid"), "kind": c["kind"],
                                   "coords": c.get("coords"), "label_ar": c.get("label_ar")})
        model_by_subject.setdefault(key, set()).update({c["researcher_model"], vd["model"]})
    drafts, held = [], []
    cands = ctx.state.get("candidates", {})
    rid = ctx.run.run_id
    for key, fs in facts.items():
        info = subj_info[key]
        cand = cands.get(info["qid"] or "", {})
        kind = info["kind"]
        table = KIND_TABLE[kind]
        name = cand.get("label_en") or info["subject"]
        reasons, blockers, disputed_here = [], [], []
        for field in fs:
            dc = disputed.get((info["subject"], field))
            if dc and dc["status"] == "disputed":
                disputed_here.append({**dc, "evidence_by_value": {
                    v["value"]: _entry(FIELD_MAP.get(field, field), v["value"],
                                       [x for x in fs[field] if x["value"] == v["value"]], rid)
                    for v in dc["values"]}})
                blockers.append(f"disputed {field}: " + " vs ".join(v["value"] for v in dc["values"]) +
                                " — pick one in Edit (sources are equally strong)")
            elif dc:
                disputed_here.append(dc)  # resolved by the tier rule: alternatives kept on record

        def is_disputed(field: str) -> bool:
            return any(d["field"] == field and d["status"] == "disputed" for d in disputed_here)

        def guess(field: str) -> int | None:
            """For dedupe and tagging only: the earliest disputed value (never written to the record)."""
            ys = [_year_text(v["value"]) for d in disputed_here if d["field"] == field for v in d["values"]]
            ys = [y for y in ys if y is not None]
            return min(ys) if ys else None

        def val(field: str) -> int | None:
            if is_disputed(field):
                return None
            vs = fs.get(field) or []
            return _year_text(vs[0]["value"]) if vs else None

        year = None
        rec: dict[str, Any]
        if kind in ("event", "city"):
            if kind == "event":
                at, st, en = val("when"), val("start"), val("end")
                if at is None and st is None and not is_disputed("when"):
                    reasons.append("no confirmed date")
                when = ({"kind": "point", "at": {"year": at}} if at is not None else
                        {"kind": "span", "start": {"year": st}, "end": {"year": en}} if st is not None and en is not None and en >= st
                        else {"kind": "point", "at": {"year": st}} if st is not None else None)
                shown = at or st
                year = shown or guess("when")
                cls = cand.get("class") or ""
                category = "military" if cls in MILITARY else "treaty" if "treaty" in cls else "political"
                title = name
            else:
                year = val("founded")
                if year is None and not is_disputed("founded"):
                    reasons.append("no confirmed founding year")
                when = {"kind": "point", "at": {"year": year}} if year is not None else None
                shown = year
                year = year or guess("founded")
                category, title = "cultural", f"Founding of {name}"
            place = None
            if info.get("coords") or cand.get("coords"):
                lon, lat = info.get("coords") or cand.get("coords")
                place = {"name": None, "lon": round(lon, 4), "lat": round(lat, 4), "scale": "site", "certainty": None,
                         "source": {"wikidata": info["qid"], "property": cand.get("coords_prop") or "P625"},
                         "region": None} if info["qid"] else None
            rec = {"id": checks.slug(f"{title}"), "title": {"en": title, "ar": "", "ar_reviewed": False}, "when": when,
                   "category": category, "tags": [], "importance": _importance(cand.get("sitelinks", 0)),
                   "religious": False, "quran_refs": [], "polity_ids": [], "figure_ids": [], "place": place,
                   "color": None, "wikidata_qid": info["qid"],
                   "summary": {"en": f"{title}, {shown}." if shown else f"{title}.", "ar": "", "ar_reviewed": False}, "body": None}
        elif kind == "figure":
            if not fs.get("name"):
                reasons.append("name has no confirmed tier-1 (or two tier-2) source")
            born, died = val("born"), val("died")
            if born is None and died is None and not (is_disputed("born") or is_disputed("died")):
                reasons.append("no confirmed birth or death year")
            if cand.get("gender") not in ("male", "female"):
                reasons.append("gender not stated in the sources read")
            year = died or born or guess("died") or guess("born")
            fkind = _figure_kind(cand.get("occupations", []))
            companion = bool(cand.get("companion"))
            polities = [p["id"] for p in atlas.load("polities") if p.get("wikidata_qid") in set(cand.get("citizenship", []))]
            life = (f"{born}–{died}" if born and died else f"died {died}" if died else f"born {born}" if born
                    else "dates disputed")
            rec = {"id": checks.slug(name), "name": {"en": name, "ar": "", "ar_reviewed": False}, "kind": fkind,
                   "is_companion": companion, "roles": _roles(cand.get("occupations", [])), "gender": cand.get("gender") or "male",
                   "born": {"year": born} if born else None, "died": {"year": died} if died else None,
                   "dating": "historical", "polity_ids": polities[:2], "reigns": [], "tags": [], "image_id": None,
                   "religious": companion, "wikidata_qid": info["qid"], "openiti_id": None,
                   "sitelinks": {"count": cand.get("sitelinks", 0), "retrieved": today()} if info["qid"] else None,
                   "summary": {"en": f"{name} ({life}).", "ar": "", "ar_reviewed": False}, "body": None}
        else:  # document
            year = val("when")
            if year is None and not is_disputed("when"):
                reasons.append("no confirmed date")
            langs = [LANG_BY_QID[q] for q in cand.get("languages", []) if q in LANG_BY_QID]
            rec = {"id": checks.slug(name), "title": {"en": name, "ar": "", "ar_reviewed": False},
                   "kind": "chronicle" if "chronicle" in (cand.get("class") or "") else "treaty" if "treaty" in (cand.get("class") or "")
                   else "inscription" if "inscription" in (cand.get("class") or "") else "other",
                   "when": {"kind": "point", "at": {"year": year}} if year else None, "author_figure_id": None,
                   "language": langs[0] if langs else "und", "quran_refs": [], "religious": False, "tags": [],
                   "wikidata_qid": info["qid"], "openiti_id": None,
                   "summary": {"en": f"{name}, {year}." if year else name, "ar": "", "ar_reviewed": False}, "body": None}
        lonlat = tuple(info["coords"]) if info.get("coords") else None
        if ctx.brief.focus == "islamic" and lonlat and year and atlas.muslim_ruled(lonlat[0], lonlat[1], year):
            rec["tags"] = ["islam"]
        dup = atlas.find_existing(table, info["qid"], name if kind != "city" else f"Founding of {name}", year, lonlat)
        if dup:
            reasons.append(f"already in the atlas as {table}/{dup['id']}")
        evid = evidence_entries(rec, table, kind, fs, rid, disputed_here)
        entry = {"table": table, "kind": kind, "record": rec, "facts": {k: [x["id"] for x in v] for k, v in fs.items()},
                 "evidence": evid, "disputed": disputed_here, "blockers": blockers,
                 "models": sorted(m for m in model_by_subject.get(key, set()) if m),
                 "label_ar": info.get("label_ar") or cand.get("label_ar"), "sitelinks": cand.get("sitelinks", 0)}
        (held if reasons else drafts).append({**entry, "reasons": reasons} if reasons else entry)
    # unique ids inside the change set
    seen: set[str] = set()
    for d in drafts:
        base = d["record"]["id"]
        i = 2
        while d["record"]["id"] in seen or any(r["id"] == d["record"]["id"] for r in atlas.load(d["table"])):
            yr = atlas.year_of(d["table"], d["record"])
            d["record"]["id"] = f"{base}-{yr if yr and i == 2 else i}".replace("--", "-")
            i += 1
        seen.add(d["record"]["id"])
        for e in d["evidence"]:
            e["record"] = f"{d['table']}/{d['record']['id']}"
            e["id"] = f"ev-{d['record']['id']}-{e['field'].replace('.', '-')}"
    drafts.sort(key=lambda d: -d["sitelinks"])
    cap = ctx.brief.max_records
    for d in drafts[cap:]:
        held.append({**d, "reasons": [f"over the brief's max_records ({cap})"]})
    ctx.state["drafts"] = drafts[:cap]
    ctx.state["held_back"] = [{"table": h["table"], "id": h["record"]["id"], "name": atlas.name_of(h["table"], h["record"]),
                               "qid": h["record"].get("wikidata_qid"), "reasons": h["reasons"]} for h in held]


RANK = {"high": 0, "medium": 1, "low": 2}


FIELD_MAP = {"when": "when.at", "start": "when.start", "end": "when.end", "founded": "when.at",
             "born": "born", "died": "died", "name": "name", "reign.start": "reign.start", "reign.end": "reign.end"}


def _entry(af: str, value: str, cl: list[dict], run_id: str, conflict: dict | None = None) -> dict | None:
    """One atlas evidence entry for a field value, from the confirmed claims behind it."""
    sources, seen = [], set()
    for c in cl:
        if str(c["value"]) != value and af != "name":
            continue
        for e in c["evidence"]:
            if not e.get("quote_found") or (e["url"], e["quote"]) in seen:
                continue
            seen.add((e["url"], e["quote"]))
            sources.append({"source_id": source_id_for(e["url"]), "url": e["url"], "quote": e["quote"],
                            "excerpt": e["excerpt"], "snapshot_sha256": e["snapshot_sha256"],
                            "archive_url": None, "retrieved_at": e["retrieved_at"], "found_by": e["found_by"]})
    if not sources:
        return None
    cert = max((c["verdict"]["certainty"] for c in cl), key=lambda x: RANK.get(x, 2))
    notes = " | ".join(c["verdict"]["note"] for c in cl if c["verdict"].get("note")) or None
    return {"id": "", "record": "", "field": af, "value": value, "sources": sources,
            "source_ids": sorted({s["source_id"] for s in sources}), "verdict": "confirmed",
            "certainty": cert, "conflict": conflict, "verifier_note": notes, "run_id": run_id,
            "agent_model": ", ".join(sorted({c["verdict"]["model"] for c in cl})), "updated_at": today()}


def evidence_entries(rec: dict, table: str, kind: str, fs: dict, run_id: str,
                     conflicts: list[dict] | None = None) -> list[dict]:
    """Atlas data/evidence.json entries (figures and events only; documents stay drafts)."""
    if table not in ("figures", "events"):
        return []
    out = []
    for field, cl in fs.items():
        af = FIELD_MAP.get(field)
        if not af:
            continue
        if table == "figures" and af == "name":
            value = rec["name"]["en"]
        elif af in ("born", "died"):
            v = rec.get(af)
            if not v:
                continue
            value = str(v["year"])
        elif af.startswith("when."):
            w = rec.get("when") or {}
            part = af.split(".")[1]
            v = (w.get(part) or {}) if w else {}
            if not v:
                if w.get("kind") == "point" and part == "start":
                    v, af = w.get("at") or {}, "when.at"
                else:
                    continue
            value = str(v.get("year"))
        else:
            continue
        conflict = None
        for dc in conflicts or []:
            if dc["field"] == field and dc["status"] == "resolved":
                conflict = {"note": "Sources disagree: " + "; ".join(
                    f"{x['value']} (tier {x['best_tier']}: {', '.join(x['urls'][:2])})" for x in dc["values"]) +
                    f". Kept {dc['chosen']}. {dc.get('rationale') or ''}".strip(), "resolved_by": dc["resolved_by"]}
        e = _entry(af, value, cl, run_id, conflict)
        if e:
            out.append(e)
    return out


def source_id_for(url: str) -> str:
    if tiers.registrable_domain(url) == "wikidata.org":
        return "wikidata"
    site = re.sub(r"[^a-z0-9]+", "-", tiers.registrable_domain(url))
    return f"web-{site}-{hashlib.sha256(url.encode()).hexdigest()[:8]}"


# ================================================================= translate


def step_translate(ctx: Ctx, batch: int = 12) -> None:
    build_drafts(ctx)
    drafts = ctx.state["drafts"]
    trans = ctx.state.setdefault("translations", {})
    todo = [d for d in drafts if d["record"]["id"] not in trans]
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        lines = []
        for d in chunk:
            r = d["record"]
            nm = (r.get("name") or r.get("title"))["en"]
            lines.append(f"{r['id']} | {nm} | {r['summary']['en']} | {d.get('label_ar') or '-'}")
        out, cfg = ctx.steps.run_task("translator", "translate_task", {"records": "\n".join(lines)}, TranslationList)
        ctx.used(cfg)
        for t in (out.translations if isinstance(out, TranslationList) else []):
            trans[t.record_id] = t.model_dump() | {"model": ctx.model_name(cfg)}
        ctx.run.write_json("state.json", ctx.state)
    for d in drafts:
        r = d["record"]
        key = "name" if "name" in r else "title"
        t = trans.get(r["id"])
        name_ar = (t or {}).get("name_ar") or d.get("label_ar")
        if d["kind"] == "city" and name_ar and t is None:
            name_ar = f"تأسيس {name_ar}"
        summary_ar = (t or {}).get("summary_ar")
        r[key]["ar"] = name_ar or checks.placeholder(f"Arabic name of {r[key]['en']}")
        r["summary"]["ar"] = summary_ar or checks.placeholder(f"Arabic summary of {r[key]['en']}")
        r[key]["ar_reviewed"] = False
        r["summary"]["ar_reviewed"] = False
        problems = checks.arabic_check(r[key]["ar"]) + checks.arabic_check(r["summary"]["ar"])
        ar_digits = r["summary"]["ar"].translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
        allowed = [str(atlas.year_of(d["table"], r) or "")] + re.findall(r"-?\d+", r["summary"]["en"])
        bad = checks.summary_numbers_ok(ar_digits, allowed)
        if problems:
            d["blockers"].append("Arabic code points: " + ", ".join(problems))
        if bad:
            d["blockers"].append(f"Arabic summary has numbers not in the verified facts: {', '.join(bad)}")
        d["uncertain_terms"] = (t or {}).get("uncertain_terms", [])
        d["translator_model"] = (t or {}).get("model")


# ================================================================= images + package


def scout_images(ctx: Ctx, limit: int = 8) -> list[dict]:
    if "images" not in ctx.brief.want:
        return []
    picks_in = []
    for d in ctx.state["drafts"][:limit]:
        r = d["record"]
        if d["table"] not in ("figures", "events"):
            continue
        if d["table"] == "figures" and (r.get("kind") == "prophet" or r.get("is_companion") or r.get("religious")):
            continue  # never images of prophets or companions (also enforced by checks.image_check)
        nm = (r.get("name") or r.get("title"))["en"]
        try:
            found = web.commons_search(nm, 6)
        except Exception:  # noqa: BLE001
            continue
        ok = []
        for f in found:
            f["caption_en"] = ""
            why = checks.image_check(f, r, d["table"])
            if why is None:
                ok.append(f)
        if ok:
            picks_in.append((d, ok[:4]))
    if not picks_in:
        return []
    text = "\n".join(f"{d['record']['id']} ({(d['record'].get('name') or d['record'].get('title'))['en']}): " +
                     " || ".join(f"{f['file']} [{f['license_name']}] {f['description'][:160]}" for f in fl)
                     for d, fl in picks_in)
    out, cfg = ctx.steps.run_task("image_scout", "image_task", {"candidates": text}, ImagePickList)
    ctx.used(cfg)
    imgs = []
    by_id = {d["record"]["id"]: (d, fl) for d, fl in picks_in}
    for p in (out.picks if isinstance(out, ImagePickList) else []):
        if p.subject_id not in by_id:
            continue
        d, fl = by_id[p.subject_id]
        f = next((x for x in fl if x["file"] == p.file), None)
        if not f:
            continue
        f = {**f, "caption_en": p.caption_en}
        why = checks.image_check(f, d["record"], d["table"])  # re-check with the caption
        if why:
            ctx.run.emit("warning", f"Image {p.file} refused: {why}", agent="image_scout")
            continue
        img_id = f"img-{d['record']['id']}"[:80]
        rec = {"id": img_id, "file": f["file"], "page_url": f["page_url"], "thumb_url": f["thumb_url"],
               "alt": {"en": p.caption_en.strip() or f["file"], "ar": p.caption_ar.strip() or checks.placeholder("Arabic caption"),
                       "ar_reviewed": False},
               "credit": f["credit"] or "Unknown author",
               "license": {"name": f["license_name"], "url": f["license_url"] if (f.get("license_url") or "").startswith("https://") else None},
               "subject": {"kind": "figure" if d["table"] == "figures" else "event", "id": d["record"]["id"]},
               "source_ids": ["wikimedia-commons"]}
        if d["table"] == "figures":
            d["record"]["image_id"] = img_id
        imgs.append({"record": rec, "model": ctx.model_name(cfg), "subject_table": d["table"]})
    return imgs


def provenance(rec: dict, table: str, model: str, certainty: str | None = None, religious_draft: bool = False) -> dict:
    out = {**rec, "created_by": "agent", "agent_model": model, "verified_by": None,
           "review_status": "draft" if religious_draft else "agent_verified", "updated_at": today()}
    if table != "sources":
        out["certainty"] = certainty or "medium"
    return out


def source_record(url: str, title: str, model: str) -> dict:
    host = tiers.host_of(url)
    return {"id": source_id_for(url), "kind": "web", "title": (title or url)[:160], "authors": [], "year": None,
            "publisher": host, "url": url, "doi": None, "license": None, "version": None,
            "accessed": date.today().year, "created_by": "agent", "agent_model": model, "verified_by": None,
            "review_status": "agent_verified", "updated_at": today()}


def code_risk(drafts: list[dict], conflicts: list[dict]) -> int:
    if not drafts:
        return 0
    single = sum(1 for d in drafts if sum(len(e["sources"]) for e in d["evidence"]) <= 1)
    low = sum(1 for d in drafts for e in d["evidence"] if e["certainty"] == "low")
    disputed = sum(1 for c in conflicts if c["status"] == "disputed")
    return min(100, int(100 * single / len(drafts) * 0.5) + 5 * low + 10 * disputed)


def step_package(ctx: Ctx) -> ChangeSet:
    b = ctx.brief
    drafts = ctx.state["drafts"]
    images = scout_images(ctx)
    changes: list[RecordChange] = []
    sources: dict[str, dict] = {}
    for d in drafts:
        model = ", ".join(d["models"]) or "built-in rules"
        cert = max((e["certainty"] for e in d["evidence"]), key=lambda x: RANK.get(x, 2), default="medium")
        rec = provenance(d["record"], d["table"], model, cert)
        rec, forced = checks.force_religious_draft(d["table"], rec)
        if d["table"] == "documents":
            rec["review_status"] = "draft"  # the atlas evidence file covers figures and events only
        rec["source_ids"] = sorted({s for e in d["evidence"] for s in e["source_ids"]}) or ["wikidata"]
        for e in d["evidence"]:
            for s in e["sources"]:
                s["archive_url"] = fetch.archive_url(s["url"], wait=2)
                if s["source_id"] != "wikidata" and s["source_id"] not in sources:
                    sources[s["source_id"]] = source_record(s["url"], s["excerpt"].split("\n")[0], model)
        blockers = list(d["blockers"])
        errs = checks.schema_check(d["table"], rec)
        blockers += [f"schema: {x}" for x in errs]
        ph = checks.placeholders_in(rec)
        blockers += [f"placeholder: {p}" for p in ph]
        verdicts = [{"claim_id": cid, "field": f, **{k: v for k, v in ctx.state["verdicts"].get(cid, {}).items()}}
                    for f, ids in d["facts"].items() for cid in ids]
        changes.append(RecordChange(table=d["table"], op="add", record=rec, evidence=d["evidence"],
                                    disputed=d["disputed"], verdicts=verdicts, blockers=blockers))
        if forced:
            ctx.run.emit("checks", f"{d['table']}/{rec['id']} is religious: forced to draft", agent="manager")
    for im in images:
        sub = next((c for c in changes if c.record["id"] == im["record"]["subject"]["id"]), None)
        rec = provenance(im["record"], "images", im["model"], "high",
                         religious_draft=bool(sub and checks.is_religious(sub.table, sub.record)))
        blockers = [f"schema: {x}" for x in checks.schema_check("images", rec)]
        blockers += [f"placeholder: {p}" for p in checks.placeholders_in(rec)]
        changes.append(RecordChange(table="images", op="add", record=rec, blockers=blockers))
    for sid, s in sources.items():
        changes.append(RecordChange(table="sources", op="add", record=s,
                                    blockers=[f"schema: {x}" for x in checks.schema_check("sources", s)]))
    if b.mode == "verify-fix":
        changes = verify_fix_changes(ctx) + [c for c in changes if c.table == "sources"]
    det_blockers = sorted({f"{c.table}/{c.record['id']}: {x}" for c in changes for x in c.blockers})
    cs_id = f"{date.today().strftime('%Y%m%d')}-{checks.slug(b.region)}-{b.start}-{b.end}-{ctx.run.run_id[-6:]}"
    digest = "\n".join(f"{c.table}/{c.record['id']}: {(c.record.get('name') or c.record.get('title') or c.record.get('alt') or {}).get('en', '')}"
                       f" | sources {len({s['url'] for e in c.evidence for s in e['sources']})}"
                       f" | {c.record.get('review_status')}" for c in changes if c.table != "sources")
    held = ctx.state.get("held_back", [])
    digest += f"\nHeld back by the checks: {len(held)}"
    review_inputs = {"cell": b.cell, "mode": b.mode, "digest": digest[:6000] or "(empty)",
                     "blockers": "\n".join(det_blockers[:60]) or "none"}
    out, cfg = ctx.steps.run_task("manager", "review_task", review_inputs, ManagerReview)
    ctx.used(cfg)
    risk = code_risk(drafts, ctx.state.get("conflicts", []))
    summary = f"{len([c for c in changes if c.table != 'sources'])} records for {b.cell}; {len(held)} held back."
    extra = []
    if isinstance(out, ManagerReview):
        summary = out.summary.strip() or summary
        risk = max(risk, out.risk_score)  # the manager can only raise risk
        extra = [f"manager: {x}" for x in out.extra_blockers if x.strip()]
    warnings = []
    if not changes:
        warnings.append("No record passed every check: nothing to add for this cell yet.")
    cs = ChangeSet(id=cs_id, brief_id=b.id, run_id=ctx.run.run_id, cell=b.cell, mode=b.mode, changes=changes,
                   conflicts=[Conflict(**c) for c in ctx.state.get("conflicts", [])], summary=summary,
                   risk_score=risk, blockers=det_blockers + extra, warnings=warnings, held_back=held,
                   stats={"claims": len(ctx.state["claims"]),
                          "claims_failed_checks": sum(1 for c in ctx.state["claims"] if c.get("rejected_reason")),
                          "confirmed": sum(1 for v in ctx.state["verdicts"].values() if v["verdict"] == "confirmed"),
                          "rejected": sum(1 for v in ctx.state["verdicts"].values() if v["verdict"] != "confirmed"),
                          "already_in_atlas": len(ctx.state.get("already_in_atlas", [])),
                          "records": {t: sum(1 for c in changes if c.table == t) for t in
                                      ("events", "figures", "documents", "images", "sources")},
                          "tokens": ctx.ledger.data.get("by_model", {})},
                   providers_used=ctx.state.get("models_used", []), cost_usd=round(ctx.ledger.cost, 4))
    from .package import write_pending
    write_pending(cs, ctx.run)
    ctx.state["changeset_id"] = cs.id
    return cs


def verify_fix_changes(ctx: Ctx) -> list[RecordChange]:
    """verify-fix: compare each target record with the confirmed facts; propose edits only where a
    confirmed value differs. Never edits a record a person verified without saying so."""
    out = []
    confirmed: dict[tuple, list[dict]] = {}
    for c in ctx.state["claims"]:
        if ctx.state["verdicts"].get(c["id"], {}).get("verdict") == "confirmed":
            confirmed.setdefault((c.get("subject_qid"), c["field"]), []).append(c)
    for t in ctx.state.get("targets", []):
        rec, table = t["record"], t["table"]
        qid = rec.get("wikidata_qid")
        new = json.loads(json.dumps(rec))
        notes, changed = [], False
        for field, path in (("born", "born"), ("died", "died"), ("when", "when"), ("founded", "when")):
            cl = confirmed.get((qid, field))
            if not cl:
                continue
            v = _year_text(cl[0]["value"])
            if path in ("born", "died") and table == "figures":
                cur = (rec.get(path) or {}).get("year")
                if v is not None and cur != v:
                    new[path] = {"year": v}
                    changed = True
                    notes.append(f"{path}: {cur} → {v}")
            elif path == "when" and table == "events":
                cur = atlas.when_year(rec.get("when"))
                if v is not None and cur != v and (rec.get("when") or {}).get("kind") == "point":
                    new["when"] = {"kind": "point", "at": {"year": v}}
                    changed = True
                    notes.append(f"when: {cur} → {v}")
        if changed:
            new["updated_at"] = today()
            blockers = [f"schema: {x}" for x in checks.schema_check(table, new)]
            if rec.get("review_status") in ("verified", "approved"):
                blockers.append(f"{t['ref']} was verified by {rec.get('verified_by')}: the edit needs their review "
                                f"(approve with a note naming them)")
            new, _ = checks.force_religious_draft(table, new)
            out.append(RecordChange(table=table, op="edit", record=new, before=rec, blockers=blockers,
                                    verdicts=[{"note": "; ".join(notes)}]))
        else:
            ctx.run.emit("verified", f"{t['ref']}: no confirmed fact differs from the record", agent="verifier")
    return out
