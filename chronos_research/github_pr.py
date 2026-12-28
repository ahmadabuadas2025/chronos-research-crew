"""Opens a pull request in Chronos Atlas for an APPROVED change set. Nothing else.

Hard rules, enforced by `_guard` on every GitHub API call (and tested in tests/test_no_push.py):
- only the GitHub REST endpoints below; no DELETE, no merge endpoint, no auto-merge, no GraphQL;
- refs may only be created or moved under refs/heads/agents/research-crew-*; main (and any other
  branch) is never written; a ref update is never forced;
- only a change set in data/changesets/approved/ can be sent.
The branch name starts with agents/ so Chronos Atlas's agent-checks treat it as an agent PR
(the religious-drafts rule is strict there). Chronos Atlas's own CI and auto-merge rules decide
whether it is merged; this code never merges.

Token: GITHUB_TOKEN, a fine-grained token limited to the Chronos-Atlas repository with Contents and
Pull requests (read/write) permissions only.
"""
from __future__ import annotations

import base64
import json
import os
import re
from datetime import date

import httpx

from . import settings
from .schemas import ChangeSet

API = "https://api.github.com"
BRANCH_PREFIX = "agents/research-crew-"
DATA_FILES = {"events": "data/events.json", "figures": "data/figures.json", "documents": "data/documents.json",
              "images": "data/images.json", "sources": "data/sources.json", "evidence": "data/evidence.json"}

# (method, path regex) — everything else is refused before a request is made.
ALLOWED = [
    ("GET", r"/repos/{repo}"),
    ("GET", r"/repos/{repo}/git/ref/heads/[A-Za-z0-9._/-]+"),
    ("GET", r"/repos/{repo}/contents/data/[a-z_]+\.json(\?ref=[A-Za-z0-9._/-]+)?"),
    ("GET", r"/repos/{repo}/git/blobs/[0-9a-f]{40}"),
    ("GET", r"/repos/{repo}/pulls(\?.*)?"),
    ("POST", r"/repos/{repo}/git/blobs"),
    ("POST", r"/repos/{repo}/git/trees"),
    ("POST", r"/repos/{repo}/git/commits"),
    ("POST", r"/repos/{repo}/git/refs"),
    ("PATCH", r"/repos/{repo}/git/refs/heads/agents/research-crew-[A-Za-z0-9._-]+"),
    ("POST", r"/repos/{repo}/pulls"),
]


class PRError(Exception):
    pass


class GuardError(PRError):
    """A request that could push to main, merge, delete or force-push was refused."""


def _repo() -> str:
    return settings.atlas_repo()


def _guard(method: str, path: str, body: dict | None) -> None:
    method = method.upper()
    repo = re.escape(_repo())
    if method == "DELETE":
        raise GuardError("DELETE is never allowed")
    if "/merge" in path or "/merges" in path or "graphql" in path or "auto-merge" in path or "automerge" in path:
        raise GuardError("merging is never allowed")
    if not any(m == method and re.fullmatch(p.replace("{repo}", repo), path) for m, p in ALLOWED):
        raise GuardError(f"{method} {path} is not an allowed GitHub call")
    if body:
        if body.get("force"):
            raise GuardError("force updates are never allowed")
        if path.endswith("/git/refs") and method == "POST":
            ref = str(body.get("ref", ""))
            if not ref.startswith("refs/heads/" + BRANCH_PREFIX):
                raise GuardError(f"refusing to create {ref}: only {BRANCH_PREFIX}* branches")
        if path.endswith("/pulls") and method == "POST":
            if not str(body.get("head", "")).startswith(BRANCH_PREFIX):
                raise GuardError("PRs come only from research-crew branches")
            if body.get("base") != "main":
                raise GuardError("PRs target main only (and are never merged here)")


def _call(method: str, path: str, body: dict | None = None, token: str | None = None) -> dict | list:
    _guard(method, path, body)
    token = token or (os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        raise PRError("GITHUB_TOKEN is not set: add a fine-grained token (Chronos-Atlas only; Contents + Pull requests) to .env")
    r = httpx.request(method, API + path, json=body, timeout=60, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": settings.USER_AGENT})
    if r.status_code >= 400:
        raise PRError(f"GitHub {method} {path}: HTTP {r.status_code} {r.text[:300]}")
    return r.json() if r.text else {}


def _read_file(path: str, ref: str = "main") -> tuple[list, str | None]:
    meta = _call("GET", f"/repos/{_repo()}/contents/{path}?ref={ref}")
    if meta.get("content") and meta.get("encoding") == "base64":
        raw = base64.b64decode(meta["content"])
    else:  # files over 1 MB come without content
        blob = _call("GET", f"/repos/{_repo()}/git/blobs/{meta['sha']}")
        raw = base64.b64decode(blob["content"])
    return json.loads(raw.decode("utf-8")), meta.get("sha")


def dumps(rows: list) -> str:
    """The atlas's JSON style: 2-space indent, UTF-8, LF, trailing newline."""
    return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"


def merge_tables(current: dict[str, list], cs: ChangeSet) -> dict[str, list]:
    """Apply a change set to the atlas tables (pure; tested). Adds append; edits replace by id.
    Evidence entries of added/edited records are appended (replacing same ids)."""
    out = {k: list(v) for k, v in current.items()}
    for c in cs.changes:
        rows = out.setdefault(c.table, [])
        idx = next((i for i, r in enumerate(rows) if r.get("id") == c.record["id"]), None)
        if c.op == "add":
            if idx is not None:
                if c.table == "sources":
                    continue  # the same page cited before: keep the existing source record
                raise PRError(f"{c.table}/{c.record['id']} already exists in the atlas (re-run the change set)")
            rows.append(c.record)
        else:
            if idx is None:
                raise PRError(f"{c.table}/{c.record['id']} to edit is not in the atlas")
            rows[idx] = c.record
        ev = out.setdefault("evidence", [])
        for e in c.evidence:
            j = next((i for i, x in enumerate(ev) if x.get("id") == e["id"]), None)
            if j is None:
                ev.append(e)
            else:
                ev[j] = e
    return out


def approval_line(approval: dict | None) -> str:
    a = approval or {}
    if a.get("path") == "auto":
        return ("**Approval path: automatic (AUTO_PR=true).** No person reviewed this change set before the PR: "
                "it passed every deterministic check with no blockers. Review it here before merging.")
    return f"**Approval path: manual.** Approved in the dashboard/CLI by {a.get('by') or 'a person'}" + \
        (f" — {a['note']}" if a.get("note") else "") + "."


def pr_body(cs: ChangeSet, approval: dict | None = None) -> str:
    recs = [c for c in cs.changes if c.table != "sources"]
    lines = [f"Research crew change set `{cs.id}` for **{cs.cell}** ({cs.mode}).", "", approval_line(approval),
             "", cs.summary, "", f"Risk {cs.risk_score}/100 · cost ${cs.cost_usd:.4f} · models: {', '.join(cs.providers_used)}",
             "", "| Record | Field | Value | Verdict | Sources |", "|---|---|---|---|---|"]
    for c in recs:
        name = (c.record.get("name") or c.record.get("title") or c.record.get("alt") or {}).get("en", "")
        if not c.evidence:
            lines.append(f"| {c.op} `{c.table}/{c.record['id']}` {name} | | | {c.record.get('review_status')} | |")
        for e in c.evidence:
            src = "<br>".join(f"[{s['source_id']}]({s['url']}): “{s['quote'][:160]}”" for s in e["sources"])
            lines.append(f"| {c.op} `{c.table}/{c.record['id']}` {name} | {e['field']} | {e['value']} | "
                         f"{e['verdict']} ({e['certainty']}) | {src} |")
    if cs.conflicts:
        lines += ["", "**Conflicts**", ""]
        for x in cs.conflicts:
            lines.append(f"- {x.subject} / {x.field}: " + "; ".join(f"{v.value} (tier {v.best_tier})" for v in x.values) +
                         f" → {x.chosen or 'chosen by the approver'} ({x.resolved_by or 'person'})")
    lines += ["", "Opened by chronos-research-crew. It never merges: the atlas's checks and auto-merge rules decide."]
    return "\n".join(lines)[:60000]


def open_pr(cs: ChangeSet, token: str | None = None, approval: dict | None = None) -> dict:
    """Create agents/research-crew-<cell>-<date>, commit the records, open a PR. Never merges."""
    if not (settings.APPROVED / cs.id).is_dir():
        raise PRError("only an approved change set (data/changesets/approved/) can be sent")
    repo = _repo()
    base = _call("GET", f"/repos/{repo}/git/ref/heads/main", token=token)
    base_sha = base["object"]["sha"]
    tables = sorted({c.table for c in cs.changes} | ({"evidence"} if any(c.evidence for c in cs.changes) else set()))
    current = {t: _read_file(DATA_FILES[t], base_sha)[0] for t in tables}
    merged = merge_tables(current, cs)
    tree = []
    for t in tables:
        blob = _call("POST", f"/repos/{repo}/git/blobs",
                     {"content": dumps(merged[t]), "encoding": "utf-8"}, token=token)
        tree.append({"path": DATA_FILES[t], "mode": "100644", "type": "blob", "sha": blob["sha"]})
    base_commit = _call("GET", f"/repos/{repo}/git/ref/heads/main", token=token)["object"]["sha"]
    if base_commit != base_sha:
        raise PRError("main moved while preparing the PR; try again")
    new_tree = _call("POST", f"/repos/{repo}/git/trees", {"base_tree": base_sha, "tree": tree}, token=token)
    n = sum(1 for c in cs.changes if c.table != "sources")
    title = f"research-crew: {cs.cell} — {n} records"
    path = (approval or {}).get("path", "manual")
    commit = _call("POST", f"/repos/{repo}/git/commits", {"message": f"{title}\n\nChange set {cs.id}, run {cs.run_id}. "
                                                                     f"Approval path: {path}.",
                                                          "tree": new_tree["sha"], "parents": [base_sha]}, token=token)
    slug = re.sub(r"[^a-z0-9]+", "-", cs.cell.lower()).strip("-")
    branch = f"{BRANCH_PREFIX}{slug}-{date.today().isoformat()}-{cs.run_id[-6:]}"
    _call("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]}, token=token)
    pr = _call("POST", f"/repos/{repo}/pulls", {"title": title, "head": branch, "base": "main",
                                                 "body": pr_body(cs, approval), "maintainer_can_modify": True}, token=token)
    return {"url": pr.get("html_url"), "number": pr.get("number"), "branch": branch}


# ---------------------------------------------------------------- token check (doctor): GET requests only


def _probe(path: str, token: str) -> httpx.Response:
    """A read-only GET for the token check. Never used to change anything."""
    return httpx.get(API + path, timeout=20, headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": settings.USER_AGENT})


def token_report(token: str | None = None) -> list[tuple[str, str, str]]:
    """Check GITHUB_TOKEN without writing anything. Returns (status, check, detail) rows,
    status one of ok / warn / fail / info."""
    token = (token if token is not None else os.getenv("GITHUB_TOKEN") or "").strip()
    repo = _repo()
    if not token:
        return [("warn", "GITHUB_TOKEN", "not set: change sets can be approved but no PR can be opened")]
    rows: list[tuple[str, str, str]] = []
    try:
        me = _probe("/user", token)
    except httpx.HTTPError as exc:
        return [("fail", "GitHub reachable", f"{type(exc).__name__}: {str(exc)[:120]}")]
    if me.status_code == 401:
        return [("fail", "GITHUB_TOKEN valid", "GitHub rejected the token (expired or revoked)")]
    if token.startswith("github_pat_"):
        rows.append(("ok", "token type", "fine-grained"))
    else:
        scopes = me.headers.get("X-OAuth-Scopes", "")
        rows.append(("fail", "token type", f"classic token (scopes: {scopes or 'none'}); it reaches every repo you can. "
                     "Use a fine-grained token limited to Chronos-Atlas"))
    exp = me.headers.get("github-authentication-token-expiration")
    rows.append(("info", "token expires", exp or "no expiry date"))
    r = _probe(f"/repos/{repo}", token)
    if r.status_code != 200:
        rows.append(("fail", f"access to {repo}", f"HTTP {r.status_code}: grant the token this repository"))
        return rows
    private = r.json().get("private")
    rows.append(("ok", f"access to {repo}", "private repo" if private else "public repo"))
    others = _probe("/user/repos?per_page=100&affiliation=owner,collaborator,organization_member", token)
    if others.status_code == 200:
        extra = [x["full_name"] for x in others.json()
                 if x["full_name"].lower() != repo.lower() and x.get("private")]
        rows.append(("warn" if extra else "ok", "limited to Chronos-Atlas",
                     f"also reaches private repos: {', '.join(extra[:5])}" if extra else "no other private repository"))
    for label, path in (("Contents: read", f"/repos/{repo}/contents/"),
                        ("Pull requests: read", f"/repos/{repo}/pulls?per_page=1")):
        c = _probe(path, token).status_code
        rows.append(("ok" if c == 200 else "fail", label, f"HTTP {c}"))
    # Permissions it should NOT have. 403/404 is the good answer here.
    for label, path in (("no Webhooks permission", f"/repos/{repo}/hooks"),
                        ("no Secrets permission", f"/repos/{repo}/actions/secrets"),
                        ("no Administration permission", f"/repos/{repo}/actions/permissions")):
        c = _probe(path, token).status_code
        rows.append(("ok" if c in (403, 404) else "warn", label,
                     "refused, as it should be" if c in (403, 404) else f"HTTP {c}: the token has more than it needs"))
    rows.append(("info", "Contents/Pull requests: write",
                 "GitHub does not show write permissions without a write; the doctor never writes. "
                 "They are used (and checked) when the first approved change set opens its PR"))
    return rows
