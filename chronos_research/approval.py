"""Human approval gate.

pending/ → approved/ or rejected/, an approvals.jsonl audit log with content hashes, and a list
of reasons that block approval (re-computed from the files at approval time, never trusted from
the run). Approving is the only thing that can lead to a pull request, and the PR is opened by
github_pr.open_pr, which never merges and never writes to main.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

from . import checks, lessons, settings, tiers
from .package import load, save
from .schemas import ChangeSet

def _dirs() -> dict:
    return {"pending": settings.PENDING, "approved": settings.APPROVED, "rejected": settings.REJECTED}


class ApprovalError(Exception):
    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def list_changesets(status: str = "pending") -> list[dict]:
    base = _dirs()[status]
    if not base.exists():
        return []
    out = []
    for folder in sorted((p for p in base.iterdir() if p.is_dir()), reverse=True):
        try:
            cs = load(folder)
        except Exception:  # noqa: BLE001
            continue
        meta = _meta(folder)
        out.append({"id": cs.id, "cell": cs.cell, "mode": cs.mode, "status": status, "records": cs.count() - cs.count("sources"),
                    "blockers": len(approval_blockers(folder)) if status == "pending" else len(cs.blockers),
                    "risk": cs.risk_score, "cost_usd": cs.cost_usd, "created_at": cs.created_at,
                    "held_back": len(cs.held_back), "pr_url": meta.get("pr_url"), "decided_by": meta.get("by"),
                    "note": meta.get("note") or meta.get("reason")})
    return out


def find(cs_id: str) -> tuple[str, Path]:
    for status, base in _dirs().items():
        if (base / cs_id).is_dir():
            return status, base / cs_id
    raise FileNotFoundError(f"No change set named {cs_id}")


def _meta(folder: Path) -> dict:
    p = folder / "decision.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def approval_blockers(folder: Path) -> list[str]:
    """Every reason approval is refused. Recomputed from the change set's own files."""
    cs = load(folder)
    reasons: list[str] = []
    recs = [c for c in cs.changes if c.table != "sources"]
    if not recs:
        reasons.append("The change set has no records.")
    if len(recs) > 50:
        reasons.append(f"{len(recs)} records: a change set holds at most 50.")
    for c in cs.changes:
        where = f"{c.table}/{c.record.get('id')}"
        for e in checks.schema_check(c.table, c.record):
            reasons.append(f"{where}: schema: {e}")
        for p in checks.placeholders_in(c.record):
            reasons.append(f"{where}: placeholder {p}")
        if checks.is_religious(c.table, c.record) and c.record.get("review_status") != "draft":
            reasons.append(f"{where}: religious records must be draft")
        if c.table == "images":
            subj = next((x.record for x in cs.changes if x.record.get("id") == c.record["subject"]["id"]), None)
            st = "figures" if c.record["subject"]["kind"] == "figure" else "events"
            why = checks.image_check({**c.record, "license_name": c.record["license"]["name"],
                                      "caption_en": c.record["alt"]["en"]}, subj, st)
            if why:
                reasons.append(f"{where}: {why}")
        for ev in c.evidence:
            good = []
            for s in ev["sources"]:
                r = checks.quote_check(s)
                if r:
                    reasons.append(f"{where}: {ev['field']}: {r}")
                else:
                    good.append(s)
            rule = checks.source_rule(good)
            if rule:
                reasons.append(f"{where}: {ev['field']}: {rule}")
        if c.table in ("figures", "events") and c.record.get("review_status") == "agent_verified" and not c.evidence:
            reasons.append(f"{where}: agent-verified record without evidence")
        if c.table == "figures" and c.record.get("review_status") == "agent_verified":
            fields = {e["field"]: e["value"] for e in c.evidence}
            for f, val in (("name", c.record["name"]["en"]),
                           ("born", str((c.record.get("born") or {}).get("year")) if c.record.get("born") else None),
                           ("died", str((c.record.get("died") or {}).get("year")) if c.record.get("died") else None)):
                if val is not None and fields.get(f) != val:
                    reasons.append(f"{where}: {f} = {val} has no confirmed evidence with that value")
        for d in c.disputed:
            if d.get("status") == "disputed" and not d.get("resolved_by_person"):
                reasons.append(f"{where}: disputed {d['field']} not resolved by a person (use Edit)")
    for b in cs.blockers:
        if b.startswith("manager:"):
            reasons.append(b)
    return list(dict.fromkeys(reasons))


def _hashes(folder: Path) -> dict[str, str]:
    return {str(p.relative_to(folder)).replace("\\", "/"): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file()}


def _attribution(cs: ChangeSet, only: set[str] | None = None) -> dict[str, list[str]]:
    agents, models, domains = set(), set(), set()
    for c in cs.changes:
        if only is not None and f"{c.table}/{c.record.get('id')}" not in only:
            continue
        if c.table == "sources":
            continue
        agents.add("researcher")
        agents.add("verifier")
        for m in (c.record.get("agent_model") or "").split(", "):
            if m:
                models.add(m)
        for e in c.evidence:
            for s in e["sources"]:
                domains.add(tiers.registrable_domain(s["url"]))
        if c.table == "images":
            agents.add("image_scout")
    return {"agent": sorted(agents), "model": sorted(models), "domain": sorted(domains)}


def log(entry: dict) -> None:
    settings.APPROVALS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(settings.APPROVALS_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def _decide(folder: Path, data: dict) -> None:
    (folder / "decision.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    sm = folder / "SUMMARY.md"
    if sm.exists():
        sm.write_text(sm.read_text(encoding="utf-8").replace("status: PENDING", f"status: {data['status']}", 1),
                      encoding="utf-8")


def approve(cs_id: str, by: str, note: str = "", open_pr: bool = True, path: str = "manual") -> dict:
    """Approve a pending change set. Refused while any blocker remains. Then (optionally) opens a PR.

    path: "manual" (a person clicked Approve) or "auto" (AUTO_PR=true, no blockers, no person)."""
    if not by or not by.strip():
        raise ApprovalError(["Give the approver's name."])
    status, folder = find(cs_id)
    if status != "pending":
        raise ApprovalError([f"Change set is already {status}."])
    blockers = approval_blockers(folder)
    if blockers:
        raise ApprovalError(blockers)
    cs = load(folder)
    ts = datetime.now(timezone.utc).isoformat()
    _decide(folder, {"status": "APPROVED", "by": by, "note": note, "at": ts, "path": path})
    log({"timestamp": ts, "action": "approve", "by": by, "path": path, "changeset": cs_id, "note": note,
         "attribution": _attribution(cs), "files": _hashes(folder)})
    dest = settings.APPROVED / cs_id
    shutil.move(str(folder), str(dest))
    lessons.rebuild_stats()
    result = {"changeset": cs_id, "path": str(dest), "pr_url": None}
    if open_pr:
        from . import github_pr
        try:
            pr = github_pr.open_pr(load(dest), approval={"path": path, "by": by, "note": note})
            result["pr_url"] = pr["url"]
            meta = _meta(dest)
            meta.update({"pr_url": pr["url"], "branch": pr["branch"]})
            (dest / "decision.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            log({"timestamp": datetime.now(timezone.utc).isoformat(), "action": "pr_opened", "by": by, "path": path,
                 "changeset": cs_id, "pr_url": pr["url"], "branch": pr["branch"]})
        except github_pr.PRError as e:
            result["pr_error"] = str(e)
    return result


def reject(cs_id: str, by: str, reason: str, record: str | None = None, learn: bool = True) -> dict:
    """Reject a whole change set, or one record in it (record='figures/x'). The reason becomes a lesson."""
    if not by or not by.strip() or not reason or not reason.strip():
        raise ApprovalError(["Give a name and a reason."])
    status, folder = find(cs_id)
    if status != "pending":
        raise ApprovalError([f"Change set is already {status}."])
    cs = load(folder)
    ts = datetime.now(timezone.utc).isoformat()
    lesson = None
    if learn:
        lesson = lessons.add_from_rejection(reason, source=f"{cs_id}{'/' + record if record else ''}")
    if record:
        removed = [c for c in cs.changes if f"{c.table}/{c.record.get('id')}" == record]
        if not removed:
            raise ApprovalError([f"{record} is not in {cs_id}"])
        attribution = _attribution(cs, {record})
        cs.changes = [c for c in cs.changes if c not in removed]
        cs.held_back.append({"table": record.split("/")[0], "id": record.split("/")[1], "name": record,
                             "reasons": [f"rejected by {by}: {reason}"]})
        save(folder, cs)
        log({"timestamp": ts, "action": "reject_record", "by": by, "changeset": cs_id, "record": record,
             "reason": reason, "attribution": attribution, "lesson": lesson})
        lessons.rebuild_stats()
        return {"changeset": cs_id, "record": record, "lesson": lesson}
    _decide(folder, {"status": "REJECTED", "by": by, "reason": reason, "at": ts})
    log({"timestamp": ts, "action": "reject", "by": by, "changeset": cs_id, "reason": reason,
         "attribution": _attribution(cs), "files": _hashes(folder), "lesson": lesson})
    dest = settings.REJECTED / cs_id
    if dest.exists():
        raise ApprovalError([f"rejected/{cs_id} already exists"])  # never delete: keep both for the audit
    shutil.move(str(folder), str(dest))
    lessons.rebuild_stats()
    return {"changeset": cs_id, "path": str(dest), "lesson": lesson}


def edit(cs_id: str, by: str, table: str, record_id: str, patch: dict | None = None,
         resolve: dict | None = None, remove: bool = False) -> dict:
    """Edit a pending record: patch fields (e.g. Arabic text), resolve a disputed field by choosing a
    value, or take the record out of the change set. Logged; the checks run again at approval."""
    status, folder = find(cs_id)
    if status != "pending":
        raise ApprovalError([f"Change set is already {status}."])
    cs = load(folder)
    ch = next((c for c in cs.changes if c.table == table and c.record.get("id") == record_id), None)
    if ch is None:
        raise ApprovalError([f"{table}/{record_id} is not in {cs_id}"])
    ts = datetime.now(timezone.utc).isoformat()
    if remove:
        cs.changes = [c for c in cs.changes if c is not ch]
        cs.held_back.append({"table": table, "id": record_id, "name": record_id, "reasons": [f"removed by {by}"]})
    if patch:
        for k, v in patch.items():
            if k in ("id", "created_by", "agent_model", "review_status", "verified_by", "source_ids"):
                raise ApprovalError([f"{k} cannot be edited here"])
            if isinstance(v, dict) and isinstance(ch.record.get(k), dict):
                ch.record[k] = {**ch.record[k], **v}
            else:
                ch.record[k] = v
        ch.record["updated_at"] = datetime.now(timezone.utc).date().isoformat()
    if resolve:
        field, value = resolve["field"], str(resolve["value"])
        d = next((x for x in ch.disputed if x["field"] == field), None)
        if not d or value not in [v["value"] for v in d["values"]]:
            raise ApprovalError([f"{value} is not one of the disputed values for {field}"])
        d["chosen"], d["resolved_by_person"], d["status"] = value, by, "resolved"
        year = int(value)
        if field in ("born", "died"):
            ch.record[field] = {"year": year}
        elif field in ("when", "founded"):
            ch.record["when"] = {"kind": "point", "at": {"year": year}}
        claim_ids = next(v["claim_ids"] for v in d["values"] if v["value"] == value)
        ch.blockers = [b for b in ch.blockers if not b.startswith(f"disputed {field}")]
        af = {"when": "when.at", "founded": "when.at"}.get(field, field)
        note = f"Disputed: " + "; ".join(f"{v['value']} ({', '.join(v['urls'][:2])})" for v in d["values"]) + \
               f". Chosen {value} by {by}."
        ch.evidence = [e for e in ch.evidence if e["field"] != af]
        chosen_ev = (d.get("evidence_by_value") or {}).get(value)
        if chosen_ev:
            rid = ch.record["id"]
            ch.evidence.append({**chosen_ev, "id": f"ev-{rid}-{af.replace('.', '-')}", "record": f"{table}/{rid}",
                                "conflict": {"note": note, "resolved_by": by}})
        d["claim_ids_chosen"] = claim_ids
    cs.blockers = [b for b in cs.blockers if not b.startswith(f"{table}/{record_id}: disputed")] if resolve else cs.blockers
    save(folder, cs)
    log({"timestamp": ts, "action": "edit", "by": by, "changeset": cs_id, "record": f"{table}/{record_id}",
         "patch": patch, "resolve": resolve, "remove": remove})
    return {"changeset": cs_id, "record": f"{table}/{record_id}", "blockers": approval_blockers(folder)}
