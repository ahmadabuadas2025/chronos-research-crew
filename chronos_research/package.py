"""Writes a pending change set: changesets/pending/<id>/ with changeset.json, SUMMARY.md and the brief.

This is the crew's last automatic action. Nothing leaves the machine until a person approves.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

from . import settings
from .events import RunLog, jsonable
from .schemas import ChangeSet


def summary_md(cs: ChangeSet) -> str:
    rec = [c for c in cs.changes if c.table != "sources"]
    lines = [f"# Change set {cs.id}", "", f"status: PENDING", "", f"**Cell:** {cs.cell} ({cs.mode})  ",
             f"**Run:** {cs.run_id}  ", f"**Records:** {len(rec)} ({', '.join(f'{k} {v}' for k, v in cs.stats.get('records', {}).items() if v)})  ",
             f"**Risk:** {cs.risk_score}/100  ", f"**Cost:** ${cs.cost_usd:.4f}  ",
             f"**Models:** {', '.join(cs.providers_used) or 'none'}", "", "## Summary", "", cs.summary, ""]
    lines += ["## Blockers (approval is refused until these are fixed)", ""]
    lines += [f"- {b}" for b in cs.blockers] or ["- none"]
    if cs.warnings:
        lines += ["", "## Warnings", ""] + [f"- {w}" for w in cs.warnings]
    lines += ["", "## Records", ""]
    for c in rec:
        name = (c.record.get("name") or c.record.get("title") or c.record.get("alt") or {}).get("en", "")
        lines.append(f"### {c.op} {c.table}/{c.record['id']}: {name}")
        lines.append(f"review_status: {c.record.get('review_status')}, certainty: {c.record.get('certainty')}, "
                     f"model: {c.record.get('agent_model')}")
        for e in c.evidence:
            lines.append(f"- **{e['field']} = {e['value']}** ({e['certainty']})")
            for s in e["sources"]:
                lines.append(f"  - <{s['url']}>: \"{s['quote'][:300]}\"")
        for d in c.disputed:
            lines.append(f"- DISPUTED {d['field']}: " + "; ".join(f"{v['value']} ({', '.join(v['urls'][:2])})" for v in d["values"]))
        for b in c.blockers:
            lines.append(f"- BLOCKER: {b}")
        lines.append("")
    if cs.conflicts:
        lines += ["## Conflicts", ""]
        for x in cs.conflicts:
            lines.append(f"- {x.subject} / {x.field}: " + "; ".join(f"{v.value} (tier {v.best_tier})" for v in x.values) +
                         f" → {x.chosen or 'DISPUTED (a person decides)'}. {x.rationale}")
    if cs.held_back:
        lines += ["", "## Held back by the checks", ""]
        for h in cs.held_back:
            lines.append(f"- {h['table']}/{h['id']} ({h.get('name')}): {'; '.join(h['reasons'])}")
    return "\n".join(lines) + "\n"


def write_pending(cs: ChangeSet, run: RunLog | None = None) -> Path:
    folder = settings.PENDING / cs.id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "changeset.json").write_text(json.dumps(jsonable(cs), ensure_ascii=False, indent=2), encoding="utf-8")
    (folder / "SUMMARY.md").write_text(summary_md(cs), encoding="utf-8")
    brief = settings.BRIEFS / f"{cs.brief_id}.yaml"
    if brief.exists():
        (folder / "brief.yaml").write_text(brief.read_text(encoding="utf-8"), encoding="utf-8")
    if run:
        run.emit("changeset_written", f"Pending change set {cs.id}: {cs.count() - cs.count('sources')} records, "
                 f"{len(cs.blockers)} blockers. Waiting for a person to approve.", agent="manager",
                 changeset_id=cs.id, blockers=len(cs.blockers), risk=cs.risk_score)
    return folder


def load(folder: Path) -> ChangeSet:
    return ChangeSet.model_validate_json((folder / "changeset.json").read_text(encoding="utf-8"))


def save(folder: Path, cs: ChangeSet) -> None:
    (folder / "changeset.json").write_text(json.dumps(jsonable(cs), ensure_ascii=False, indent=2), encoding="utf-8")
    (folder / "SUMMARY.md").write_text(summary_md(cs), encoding="utf-8")


def brief_yaml(brief) -> str:
    return yaml.safe_dump(brief.model_dump(mode="json", exclude_none=True), allow_unicode=True, sort_keys=False)

