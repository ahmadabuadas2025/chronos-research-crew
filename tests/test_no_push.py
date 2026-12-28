"""The system can never push to main, merge, delete or force-push. Its last automatic action is a
pending change set; a PR is opened only for an approved change set (by a person, or by AUTO_PR when
no blocker remains) and is never merged."""
import ast
import re
from pathlib import Path

import pytest

from chronos_research import fetch, github_pr
from chronos_research.schemas import ChangeSet

PKG = Path(__file__).parent.parent / "chronos_research"
REPO = "ahmadabuadas2025/Chronos-Atlas"


@pytest.mark.parametrize("method,path,body", [
    ("DELETE", f"/repos/{REPO}/git/refs/heads/agents/research-crew-x", None),
    ("PUT", f"/repos/{REPO}/pulls/1/merge", {}),
    ("POST", f"/repos/{REPO}/merges", {"base": "main", "head": "x"}),
    ("PATCH", f"/repos/{REPO}/git/refs/heads/main", {"sha": "a" * 40}),
    ("PATCH", f"/repos/{REPO}/git/refs/heads/master", {"sha": "a" * 40}),
    ("POST", f"/repos/{REPO}/git/refs", {"ref": "refs/heads/main", "sha": "a" * 40}),
    ("POST", f"/repos/{REPO}/git/refs", {"ref": "refs/heads/feature", "sha": "a" * 40}),
    ("PATCH", f"/repos/{REPO}/git/refs/heads/agents/research-crew-x", {"sha": "a" * 40, "force": True}),
    ("PUT", f"/repos/{REPO}/contents/data/events.json", {"branch": "main"}),
    ("POST", "/graphql", {"query": "mutation { enablePullRequestAutoMerge }"}),
    ("POST", f"/repos/{REPO}/pulls", {"head": "main", "base": "main"}),
    ("POST", f"/repos/{REPO}/pulls", {"head": "agents/research-crew-x", "base": "release"}),
    ("PUT", f"/repos/{REPO}/pulls/1/auto-merge", {}),
    ("POST", "/repos/someone/other-repo/pulls", {"head": "agents/research-crew-x", "base": "main"}),
])
def test_guard_refuses(method, path, body):
    with pytest.raises(github_pr.GuardError):
        github_pr._guard(method, path, body)


def test_guard_allows_only_the_pr_path():
    github_pr._guard("POST", f"/repos/{REPO}/git/refs", {"ref": "refs/heads/agents/research-crew-mesopotamia", "sha": "a" * 40})
    github_pr._guard("POST", f"/repos/{REPO}/pulls", {"head": "agents/research-crew-mesopotamia", "base": "main"})


def test_open_pr_refuses_unapproved_change_sets():
    cs = ChangeSet(id="not-approved", brief_id="b", run_id="r", cell="Mesopotamia × 750–950", mode="gap-fill")
    with pytest.raises(github_pr.PRError, match="approved"):
        github_pr.open_pr(cs, token="x")


def test_open_pr_never_writes_main(monkeypatch, workspace):
    """Run open_pr against a fake GitHub and record every call: no write targets main, no merge."""
    from chronos_research import settings
    cs = ChangeSet(id="cs1", brief_id="b", run_id="20261228-x-abcdef", cell="Mesopotamia × 750–950", mode="gap-fill")
    (settings.APPROVED / "cs1").mkdir(parents=True)
    calls = []

    class R:
        def __init__(self, data):
            self._d = data
            self.status_code = 200
            self.text = "x"

        def json(self):
            return self._d

    import base64
    import json as _j

    def fake(method, url, json=None, **kw):
        path = url.replace("https://api.github.com", "")
        calls.append((method, path, json))
        if path.endswith("/git/ref/heads/main"):
            return R({"object": {"sha": "b" * 40}})
        if "/contents/" in path:
            return R({"content": base64.b64encode(_j.dumps([]).encode()).decode(), "encoding": "base64", "sha": "c" * 40})
        if path.endswith("/pulls"):
            return R({"html_url": "https://github.com/x/pull/1", "number": 1})
        return R({"sha": "d" * 40})

    monkeypatch.setattr(github_pr.httpx, "request", fake)
    pr = github_pr.open_pr(cs, token="t", approval={"path": "manual", "by": "Ahmad"})
    assert pr["branch"].startswith("agents/research-crew-")
    for method, path, body in calls:
        assert method in ("GET", "POST")
        assert "merge" not in path
        if body and "ref" in body:
            assert body["ref"].startswith("refs/heads/agents/research-crew-")
    pulls = [b for m, p, b in calls if p.endswith("/pulls")]
    assert "Approval path: manual" in pulls[0]["body"]


def test_fetch_cannot_write_to_github():
    with pytest.raises(fetch.FetchRefused):
        fetch.check_url("https://api.github.com/repos/x/y/pulls", "POST")
    with pytest.raises(fetch.FetchRefused):
        fetch.check_url("https://api.github.com/repos/x/y/git/refs", "PATCH")
    with pytest.raises(fetch.FetchRefused):
        fetch.check_url("https://evil.example.com/x")
    with pytest.raises(fetch.FetchRefused):
        fetch.check_url("https://127.0.0.1/x")


def test_no_code_path_runs_git_or_calls_github_outside_github_pr():
    """Static scan: no subprocess/git push anywhere; only github_pr.py talks to api.github.com with a token."""
    for py in PKG.rglob("*.py"):
        src = py.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] + ([node.module] if isinstance(node, ast.ImportFrom) and node.module else [])
                assert not any(n in ("subprocess", "git", "pygit2", "dulwich") for n in names), py
        assert not re.search(r"git\s+push|merge_pull|\.merge\(|enablePullRequestAutoMerge", src), py
        if py.name != "github_pr.py":
            assert "Bearer" not in src, py  # only github_pr.py sends the GitHub token
