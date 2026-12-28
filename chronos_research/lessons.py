"""Learning from rejections.

- A rejection reason you type becomes a short rule in knowledge/lessons.yaml; the Planner,
  Researchers and Verifier get the relevant lessons in their prompts.
- Approval rates per agent, model and source domain (knowledge/stats.json, rebuilt from
  changesets/approvals.jsonl). Domains with a low approval rate are SUGGESTED for demotion one
  tier; nothing changes until you confirm on the Settings tab.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone

import yaml

from . import settings

LOW_RATE = 0.5
MIN_DECISIONS = 5


def load() -> list[dict]:
    if not settings.LESSONS.exists():
        settings.ensure_dirs()
    if not settings.LESSONS.exists():
        return []
    return (yaml.safe_load(settings.LESSONS.read_text(encoding="utf-8")) or {}).get("lessons") or []


def _save(items: list[dict]) -> None:
    head = []
    if settings.LESSONS.exists():
        for line in settings.LESSONS.read_text(encoding="utf-8").splitlines():
            if line.startswith("#"):
                head.append(line)
            else:
                break
    body = yaml.safe_dump({"lessons": items}, allow_unicode=True, sort_keys=False, width=120)
    settings.LESSONS.write_text("\n".join(head) + ("\n" if head else "") + body, encoding="utf-8")
    settings.load_yaml.cache_clear()


def to_rule(reason: str) -> str:
    """A rejection reason as one short rule sentence (no model: the reason is the rule)."""
    r = " ".join(reason.split()).strip().rstrip(".")
    if not r:
        return ""
    r = r[0].upper() + r[1:]
    return (r[:220] + "…") if len(r) > 220 else r + "."


def add_from_rejection(reason: str, *, region: str = "", period: str = "", kind: str = "",
                       applies_to: list[str] | None = None, source: str = "") -> dict | None:
    rule = to_rule(reason)
    if not rule:
        return None
    items = load()
    if any(i.get("rule", "").lower() == rule.lower() for i in items):
        return None
    lid = re.sub(r"[^a-z0-9]+", "-", rule.lower())[:48].strip("-") or "lesson"
    item = {"id": f"{lid}-{len(items) + 1}", "rule": rule,
            "applies_to": applies_to or ["planner", "researcher", "verifier"],
            "scope": {k: v for k, v in {"region": region, "period": period, "kind": kind}.items() if v},
            "source": source or "rejection", "added": datetime.now(timezone.utc).date().isoformat()}
    items.append(item)
    _save(items)
    return item


def for_agent(agent: str, region: str = "", kind: str = "") -> list[str]:
    out = []
    for l in load():
        if agent not in (l.get("applies_to") or []):
            continue
        sc = l.get("scope") or {}
        if sc.get("region") and region and sc["region"].lower() != region.lower():
            continue
        if sc.get("kind") and kind and sc["kind"] != kind:
            continue
        out.append(l["rule"])
    return out


def prompt_block(agent: str, region: str = "") -> str:
    rules = for_agent(agent, region)
    if not rules:
        return ""
    return "Lessons from earlier reviews (follow them):\n" + "\n".join(f"- {r}" for r in rules)


# ---------------------------------------------------------------- approval rates


def _decisions() -> list[dict]:
    if not settings.APPROVALS_LOG.exists():
        return []
    out = []
    for line in settings.APPROVALS_LOG.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def rebuild_stats() -> dict:
    """Approval rate per agent, per model and per source domain, from every decision logged."""
    tallies = {k: defaultdict(lambda: {"approved": 0, "rejected": 0}) for k in ("agent", "model", "domain")}
    for d in _decisions():
        if d.get("action") not in ("approve", "reject", "reject_record"):
            continue
        outcome = "approved" if d["action"] == "approve" else "rejected"
        for k, values in (d.get("attribution") or {}).items():
            if k in tallies:
                for v in set(values):
                    tallies[k][v][outcome] += 1
    stats: dict = {"updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    for k, t in tallies.items():
        rows = []
        for name, c in t.items():
            n = c["approved"] + c["rejected"]
            rows.append({"name": name, **c, "rate": round(c["approved"] / n, 2) if n else None})
        stats[k] = sorted(rows, key=lambda r: (r["rate"] if r["rate"] is not None else 1, r["name"]))
    stats["demotion_suggestions"] = demotion_suggestions(stats)
    settings.STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    return stats


def demotion_suggestions(stats: dict) -> list[dict]:
    demoted = set(settings.demoted_domains())
    out = []
    for r in stats.get("domain", []):
        n = r["approved"] + r["rejected"]
        if n >= MIN_DECISIONS and r["rate"] is not None and r["rate"] < LOW_RATE and r["name"] not in demoted:
            out.append({"domain": r["name"], "rate": r["rate"], "decisions": n,
                        "suggestion": f"Move {r['name']} down one tier (approval rate {int(r['rate'] * 100)}% over {n} decisions)"})
    return out


def load_stats() -> dict:
    if settings.STATS.exists():
        try:
            return json.loads(settings.STATS.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            pass
    return rebuild_stats()


def confirm_demotion(domain: str, by: str) -> None:
    """Only called when a person confirms a suggestion on the Settings tab."""
    demoted = settings.demoted_domains()
    if domain not in demoted:
        demoted.append(domain)
    settings.DEMOTED.parent.mkdir(parents=True, exist_ok=True)
    settings.DEMOTED.write_text("# Source domains demoted one tier after a low approval rate (confirmed on Settings).\n"
                                + yaml.safe_dump({"demoted": sorted(set(demoted))}), encoding="utf-8")
    settings.APPROVALS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(settings.APPROVALS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), "action": "demote_domain",
                            "by": by, "domain": domain}) + "\n")
