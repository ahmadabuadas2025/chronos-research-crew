"""Three ways to create a ResearchBrief; all produce the same model, saved as briefs/<id>.yaml.

1. from_cell: a click on the Coverage heatmap (gap-fill with defaults).
2. from_question: free text; the Gap Planner turns it into a brief that is shown for confirmation.
   Nothing runs until a person clicks Start.
3. from_issue / from_records: a Chronos Atlas "Report an error" issue, or records you select,
   become a verify-fix brief that re-checks those records only.
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from . import atlas, fetch, settings
from .schemas import ResearchBrief, parse_period


def _id(*parts: str) -> str:
    base = "-".join(re.sub(r"[^a-z0-9]+", "-", p.lower()).strip("-") for p in parts if p)
    return f"{base[:60]}-{datetime.now().strftime('%m%d%H%M')}-{hashlib.sha1(base.encode()).hexdigest()[:4]}"


def save(brief: ResearchBrief) -> Path:
    settings.BRIEFS.mkdir(parents=True, exist_ok=True)
    p = settings.BRIEFS / f"{brief.id}.yaml"
    p.write_text(yaml.safe_dump(brief.model_dump(mode="json", exclude_none=True), allow_unicode=True, sort_keys=False),
                 encoding="utf-8")
    return p


def load(path_or_id: str) -> ResearchBrief:
    p = Path(path_or_id)
    if not p.exists():
        p = settings.BRIEFS / (path_or_id if path_or_id.endswith(".yaml") else f"{path_or_id}.yaml")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    data.setdefault("id", p.stem)
    return ResearchBrief.model_validate(data)


def from_cell(region: str, period: str, **overrides) -> ResearchBrief:
    atlas.region(region)
    a, b = parse_period(period)
    data = {"id": _id("gap", region, f"{a}-{b}"), "mode": "gap-fill", "region": atlas.region(region)["name"],
            "period": f"{a}–{b}", "origin": "heatmap"}
    data.update({k: v for k, v in overrides.items() if v is not None})
    return ResearchBrief.model_validate(data)


class BriefDraft(BaseModel):
    region: str = Field(description="One region name from the list")
    period: str = Field(description="start–end years, e.g. 800–900 (BCE negative)")
    focus: str = Field(default="all", description="all, islamic or prophets")
    want: list[str] = Field(default_factory=lambda: ["events", "figures"])
    mode: str = Field(default="deep-dive", description="gap-fill or deep-dive")


def _rules_brief(text: str) -> dict:
    t = text.lower()
    reg = next((r["name"] for r in atlas.regions() if r["name"].lower() in t), None)
    if reg is None:
        # look for well-known places inside a region
        places = {"baghdad": "Mesopotamia", "basra": "Mesopotamia", "kufa": "Mesopotamia", "samarra": "Mesopotamia",
                  "cairo": "Egypt", "fustat": "Egypt", "alexandria": "Egypt", "damascus": "Levant",
                  "jerusalem": "Levant", "aleppo": "Levant", "mecca": "Arabia", "medina": "Arabia",
                  "isfahan": "Persia", "nishapur": "Persia", "bukhara": "Central Asia", "samarkand": "Central Asia",
                  "cordoba": "Iberia", "córdoba": "Iberia", "granada": "Iberia", "kairouan": "Maghreb", "fez": "Maghreb",
                  "constantinople": "Italy and the Balkans", "istanbul": "Italy and the Balkans", "delhi": "Indian subcontinent"}
        reg = next((v for k, v in places.items() if k in t), None)
    yrs = [int(y) for y in re.findall(r"(?<!\d)(\d{3,4})(?!\d)", t)]
    period = f"{min(yrs)}–{max(yrs)}" if len(yrs) >= 2 and min(yrs) < max(yrs) else None
    want = [w for w, keys in {"figures": ("scholar", "ruler", "caliph", "people", "figure", "poet", "sultan"),
                              "events": ("battle", "event", "war", "siege", "revolt", "treaty"),
                              "cities": ("city", "cities", "found"), "documents": ("book", "document", "text", "chronicle"),
                              "images": ("image", "picture")}.items() if any(k in t for k in keys)]
    focus = "islamic" if any(k in t for k in ("islam", "muslim", "caliph", "scholar", "fiqh", "hadith")) else "all"
    return {"region": reg, "period": period, "want": want or ["events", "figures"], "focus": focus}


def from_question(text: str, use_ai: bool = True) -> tuple[ResearchBrief | None, list[str]]:
    """Returns (brief for confirmation, problems). The brief is NOT run here."""
    problems: list[str] = []
    data = _rules_brief(text)
    if use_ai and (data["region"] is None or data["period"] is None):
        try:
            from .events import RunLog
            from .llm import Ledger, StepRunner
            run = RunLog("brief", label=text[:60])
            sr = StepRunner(run, Ledger(), 0)
            regions = ", ".join(r["name"] for r in atlas.regions())
            sr.task_cfg["brief_task"] = {"description": (
                f"Turn this request into a research brief. Request: {text!r}. Regions (pick exactly one): {regions}. "
                "Give region, period as start–end years (BCE negative), focus (all, islamic or prophets), want "
                "(events, figures, cities, documents, images) and mode (gap-fill or deep-dive)."),
                "expected_output": "A BriefDraft."}
            out, _ = sr.run_task("planner", "brief_task", {}, BriefDraft)
            if out:
                data.update({k: v for k, v in out.model_dump().items() if v and not data.get(k)})
        except Exception as e:  # noqa: BLE001
            problems.append(f"Planner unavailable: {str(e)[:120]}")
    if not data.get("region"):
        problems.append("Could not tell the region: name one of " + ", ".join(r["name"] for r in atlas.regions()))
        return None, problems
    if not data.get("period"):
        problems.append("Could not tell the period: give years, e.g. 800–900")
        return None, problems
    try:
        b = ResearchBrief.model_validate({
            "id": _id("q", data["region"], data["period"].replace("–", "-")), "mode": data.get("mode") if data.get("mode") in ("gap-fill", "deep-dive") else "deep-dive",
            "region": atlas.region(data["region"])["name"], "period": data["period"],
            "focus": data["focus"] if data["focus"] in ("all", "islamic", "prophets") else "all",
            "want": [w for w in data["want"] if w in ("events", "figures", "cities", "documents", "images", "borders")] or ["events", "figures"],
            "question": text, "origin": "question"})
    except Exception as e:  # noqa: BLE001
        problems.append(str(e)[:200])
        return None, problems
    return b, problems


def from_records(refs: list[str], origin: str = "record", issue_url: str | None = None) -> ResearchBrief:
    hits = [atlas.record_by_ref(r) for r in refs]
    hits = [h for h in hits if h]
    if not hits:
        raise ValueError("none of these records is in the atlas")
    table, rec = hits[0]
    reg, per = atlas.place_record(table, rec)
    year = atlas.year_of(table, rec)
    if not per and year is not None:
        per = f"{year - 1 if year - 1 != 0 else year - 2}–{year + 1}"
    return ResearchBrief.model_validate({
        "id": _id("fix", refs[0].replace("/", "-")), "mode": "verify-fix", "region": reg or "Mesopotamia",
        "period": per or "1–2026", "target_records": [f"{t}/{r['id']}" for t, r in hits], "origin": origin,
        "issue_url": issue_url, "max_records": len(hits)})


def from_issue(url: str) -> ResearchBrief:
    """A Chronos Atlas 'Report an error' issue (read-only GET) -> verify-fix brief."""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/issues/(\d+)", url.strip())
    if not m:
        raise ValueError("give a GitHub issue URL")
    j = fetch.get_json(f"https://api.github.com/repos/{m.group(1)}/issues/{m.group(2)}", ttl_days=0.01)
    refs = re.findall(r"`((?:events|figures|documents)/[a-z0-9-]+)`", j.get("body") or "")
    if not refs:
        raise ValueError("the issue names no record (expected **Record:** `table/id`)")
    b = from_records(list(dict.fromkeys(refs)), origin="issue", issue_url=url)
    report = re.search(r"\*\*Report:\*\*\n((?:>.*\n?)+)", j.get("body") or "")
    if report:
        b.question = re.sub(r"^> ?", "", report.group(1), flags=re.M).strip()[:500]
    return b
