"""doctor: names of keys only, read-only token check, RAM warning."""
import httpx

from chronos_research import doctor, github_pr


class Resp:
    def __init__(self, code, data=None, headers=None):
        self.status_code = code
        self._d = data
        self.headers = headers or {}

    def json(self):
        return self._d


def test_doctor_never_prints_key_values(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gsk_secretvalue123")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp(200))
    rows = doctor.run(llm=False, github=False)
    assert "gsk_secretvalue123" not in repr(rows)
    assert ("ok", "GROQ_API_KEY (LLM provider)", "set") in rows


def test_low_ram_warns_and_suggests_one_researcher(monkeypatch):
    monkeypatch.setattr(doctor, "ram_gb", lambda: (0.7, 8.0))
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp(200))
    row = next(r for r in doctor.run(llm=False, github=False) if r[1] == "free RAM")
    assert row[0] == "warn" and "RESEARCH_PARALLEL=1" in row[2]


def _fake_github(extra_private=(), hooks=403, classic=False):
    repo = "ahmadabuadas2025/Chronos-Atlas"
    calls = []

    def get(url, **kw):
        path = url.replace(github_pr.API, "")
        calls.append(path)
        if path == "/user":
            return Resp(200, {}, {"X-OAuth-Scopes": "repo, workflow"} if classic else
                        {"github-authentication-token-expiration": "2027-03-01 00:00:00 UTC"})
        if path == f"/repos/{repo}":
            return Resp(200, {"private": False})
        if path.startswith("/user/repos"):
            return Resp(200, [{"full_name": repo, "private": False}] +
                        [{"full_name": n, "private": True} for n in extra_private])
        if path.endswith("/hooks"):
            return Resp(hooks)
        if "/actions/" in path:
            return Resp(403)
        return Resp(200, [])
    return get, calls


def test_token_report_good_token(monkeypatch):
    get, calls = _fake_github()
    monkeypatch.setattr(github_pr, "_probe", lambda path, token: get(github_pr.API + path))
    rows = github_pr.token_report("github_pat_x")
    assert not [r for r in rows if r[0] in ("fail", "warn")], rows


def test_token_report_flags_classic_wide_and_overpowered_tokens(monkeypatch):
    get, _ = _fake_github(extra_private=["me/private-thing"], hooks=200, classic=True)
    monkeypatch.setattr(github_pr, "_probe", lambda path, token: get(github_pr.API + path))
    rows = {r[1]: r for r in github_pr.token_report("ghp_x")}
    assert rows["token type"][0] == "fail"
    assert rows["limited to Chronos-Atlas"][0] == "warn" and "private-thing" in rows["limited to Chronos-Atlas"][2]
    assert rows["no Webhooks permission"][0] == "warn"


def test_token_check_only_reads(monkeypatch):
    seen = []
    monkeypatch.setattr(httpx, "get", lambda url, **kw: seen.append(url) or Resp(404))
    for bad in ("request", "post", "put", "patch", "delete"):
        monkeypatch.setattr(httpx, bad, lambda *a, **k: (_ for _ in ()).throw(AssertionError("write attempted")))
    github_pr.token_report("github_pat_x")
    assert seen
