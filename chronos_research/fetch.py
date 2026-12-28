"""Read-only network access, restricted to an allowlist of hosts, with a disk cache.

Every request the crew makes goes through `request()`:
- https only, public host names only (no IPs, localhost or internal names);
- the host must be on the allowlist (fixed hosts + the tier-1/2 domains and university suffixes
  from knowledge/source_tiers.yaml), so an injected page cannot steer the fetcher elsewhere;
- GET, or POST only to the read-only query endpoints listed in POST_HOSTS;
- robots.txt is honoured for page fetches, and a site that refuses (401/403/429) is reported as
  unreadable: the crew never works around a refusal;
- every response is cached under cache/http/ (pages 30 days, searches 7 days).

The GitHub write API is NOT reachable from here; only chronos_research/github_pr.py talks to it.
"""
from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.robotparser
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from . import settings

FIXED_HOSTS = {
    "www.wikidata.org", "query.wikidata.org",
    "en.wikipedia.org", "ar.wikipedia.org",           # to find sources, never a source on its own
    "commons.wikimedia.org", "upload.wikimedia.org",
    "google.serper.dev",                               # web search (POST, needs SERPER_API_KEY)
    "pleiades.stoa.org",
    "www.iranicaonline.org", "iranicaonline.org",
    "kitab-project.org", "openiti.org",
    "web.archive.org", "archive.org",                  # Wayback Machine (snapshots)
    "raw.githubusercontent.com",                       # Chronos Atlas data (read) and OpenITI texts
    "api.github.com",                                  # GET only: Report-an-error issues (writes go via github_pr.py)
}
POST_HOSTS = {"google.serper.dev", "query.wikidata.org"}
MAX_BYTES = 5_000_000
MAX_TEXT = 2_000_000
_robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
_lock = threading.Lock()
_last_call: dict[str, float] = {}
_archive_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="wayback")
_archives: dict[str, Future] = {}


class FetchRefused(Exception):
    """The URL is not allowed, or the site refused automated access."""


def _tiers() -> dict:
    return settings.load_yaml("source_tiers.yaml")


def allowed_host(host: str) -> bool:
    host = host.lower().strip(".")
    if host in FIXED_HOSTS:
        return True
    t = _tiers()
    for tier in ("tier1", "tier2"):
        cfg = t.get(tier, {})
        if any(host == d or host.endswith("." + d) for d in cfg.get("domains", [])):
            return True
        if any(host.endswith(s) for s in cfg.get("host_suffixes", [])):
            return True
    return False


def check_url(raw: str, method: str = "GET") -> urllib.parse.SplitResult:
    u = urllib.parse.urlsplit(raw.strip())
    if u.scheme != "https":
        raise FetchRefused("only https URLs are fetched")
    host = (u.hostname or "").lower()
    if not host or "." not in host or host == "localhost" or re.search(r"\.(local|internal|lan|home)$", host):
        raise FetchRefused("not a public host")
    try:
        ipaddress.ip_address(host.strip("[]"))
        raise FetchRefused("IP addresses are not fetched")
    except ValueError:
        pass
    if u.username or u.password:
        raise FetchRefused("no credentials in URLs")
    if not allowed_host(host):
        raise FetchRefused(f"{host} is not on the allowlist of sources")
    if method != "GET" and host not in POST_HOSTS:
        raise FetchRefused(f"{method} is not allowed to {host}")
    if raw.startswith("https://raw.githubusercontent.com/"):
        path = u.path
        repo = "/" + settings.atlas_repo().strip("/") + "/"
        if not (path.startswith("/OpenITI/") or path.lower().startswith(repo.lower())):
            raise FetchRefused("raw.githubusercontent.com is only read for OpenITI and Chronos Atlas")
    return u


def _cache_path(key: str) -> Path:
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return settings.CACHE / "http" / h[:2] / f"{h}.json"


def _robots_ok(u: urllib.parse.SplitResult) -> bool:
    host = u.hostname or ""
    if host in ("www.wikidata.org", "query.wikidata.org", "commons.wikimedia.org", "google.serper.dev",
                "en.wikipedia.org", "ar.wikipedia.org", "web.archive.org", "archive.org",
                "raw.githubusercontent.com"):
        return True  # documented public APIs
    with _lock:
        if host not in _robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = httpx.get(f"https://{host}/robots.txt", headers={"User-Agent": settings.USER_AGENT},
                              timeout=15, follow_redirects=True)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
                _robots[host] = rp
            except httpx.HTTPError:
                _robots[host] = None
    rp = _robots[host]
    return True if rp is None else rp.can_fetch(settings.USER_AGENT, urllib.parse.urlunsplit(u))


def _polite(host: str, gap: float = 1.0) -> None:
    with _lock:
        wait = _last_call.get(host, 0) + gap - time.time()
        _last_call[host] = max(time.time(), _last_call.get(host, 0) + gap)
    if wait > 0:
        time.sleep(wait)


def request(url: str, method: str = "GET", *, params: dict | None = None, json_body: Any = None,
            headers: dict | None = None, ttl_days: float = 30, accept: str = "*/*", timeout: float = 40) -> dict:
    """Fetch a URL (cached). Returns {"status", "text", "url", "fetched_at", "cached"}."""
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    u = check_url(url, method)
    key = json.dumps([method, url, json_body], sort_keys=True, ensure_ascii=False)
    cp = _cache_path(key)
    if cp.exists() and ttl_days > 0:
        try:
            hit = json.loads(cp.read_text(encoding="utf-8"))
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(hit["fetched_at"])).total_seconds()
            if age < ttl_days * 86400:
                hit["cached"] = True
                return hit
        except (json.JSONDecodeError, KeyError, ValueError):
            pass
    if method == "GET" and not _robots_ok(u):
        raise FetchRefused(f"robots.txt of {u.hostname} disallows this page")
    if os.getenv("CHRONOS_OFFLINE") == "1":
        raise FetchRefused("offline mode (CHRONOS_OFFLINE=1) and the page is not cached")
    _polite(u.hostname or "", 0.5 if "wikidata" in (u.hostname or "") else 1.0)
    h = {"User-Agent": settings.USER_AGENT, "Accept": accept}
    h.update(headers or {})
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=h) as client:
            r = client.request(method, url, json=json_body)
            # Redirects must stay on allowed hosts.
            check_url(str(r.url), "GET")
            body = r.content[:MAX_BYTES]
    except httpx.HTTPError as e:
        raise FetchRefused(f"could not read {u.hostname}: {type(e).__name__}") from e
    if r.status_code in (401, 403, 429, 451):
        raise FetchRefused(f"{u.hostname} refused automated access (HTTP {r.status_code}); use another source")
    out = {"status": r.status_code, "url": str(r.url), "text": body.decode(r.encoding or "utf-8", errors="replace"),
           "fetched_at": datetime.now(timezone.utc).isoformat(), "content_type": r.headers.get("content-type", "")}
    if r.status_code == 200:
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    out["cached"] = False
    return out


def get_json(url: str, **kw) -> Any:
    r = request(url, accept="application/json", **kw)
    if r["status"] != 200:
        raise FetchRefused(f"HTTP {r['status']} from {urllib.parse.urlsplit(url).hostname}")
    j = json.loads(r["text"])
    if isinstance(j, dict) and "error" in j and "wikidata.org" in url:
        # An API error (e.g. maxlag) answered with HTTP 200: never keep it in the cache.
        full = url + (("&" if "?" in url else "?") + urllib.parse.urlencode(kw["params"]) if kw.get("params") else "")
        _cache_path(json.dumps(["GET", full, None], sort_keys=True, ensure_ascii=False)).unlink(missing_ok=True)
        raise FetchRefused(f"Wikidata API error: {str(j['error'])[:160]}")
    return j


# ---------------------------------------------------------------- page text + snapshots

_BLOCK_END = re.compile(r"</(p|div|li|tr|h[1-6]|section|article|blockquote|dd|dt|table|ul|ol|header|footer|figcaption)\s*>", re.I)


def html_to_text(raw: str) -> str:
    """HTML -> readable text (block elements become line breaks). Deterministic."""
    t = re.sub(r"<!--[\s\S]*?-->", " ", raw)
    t = re.sub(r"<(script|style|noscript|svg|template|iframe|head)\b[\s\S]*?</\1\s*>", " ", t, flags=re.I)
    t = re.sub(r"<(br|hr)\b[^>]*>", "\n", t, flags=re.I)
    t = _BLOCK_END.sub("\n", t)
    t = re.sub(r"<[^>]+>", " ", t)
    t = html.unescape(t)
    t = re.sub(r"[ \t\f\v\u00a0]+", " ", t)
    t = re.sub(r" *\n *", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()[:MAX_TEXT]


def save_snapshot(url: str, text: str) -> dict:
    """Store page text under snapshots/<sha256>.txt and ask the Wayback Machine for a copy."""
    data = text.encode("utf-8")
    sha = hashlib.sha256(data).hexdigest()
    path = settings.SNAPSHOTS / f"{sha}.txt"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    with _lock:
        if _url_index().get(url) != sha:
            _url_index()[url] = sha
            with open(settings.SNAPSHOTS / "index.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"url": url, "sha256": sha}) + "\n")
    start_archive(url)
    return {"url": url, "sha256": sha, "path": f"snapshots/{sha}.txt",
            "retrieved_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")}


_INDEX: dict[str, str] | None = None


def _url_index() -> dict[str, str]:
    global _INDEX
    if _INDEX is None:
        _INDEX = {}
        p = settings.SNAPSHOTS / "index.jsonl"
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    j = json.loads(line)
                    _INDEX[j["url"]] = j["sha256"]
                except (json.JSONDecodeError, KeyError):
                    pass
    return _INDEX


def snapshot_for_url(url: str) -> dict | None:
    """The latest stored snapshot of a URL: {"url", "sha256", "text"} or None if never fetched."""
    sha = _url_index().get(url.strip())
    if not sha:
        m = re.search(r"wikidata\.org/(?:wiki/|wiki/Special:EntityData/|entity/)(Q\d+)", url)
        if m:
            sha = _url_index().get(f"https://www.wikidata.org/wiki/Special:EntityData/{m.group(1)}.json")
            url = f"https://www.wikidata.org/wiki/Special:EntityData/{m.group(1)}.json"
    text = read_snapshot(sha) if sha else None
    return {"url": url.strip(), "sha256": sha, "text": text} if text is not None else None


def read_snapshot(sha: str) -> str | None:
    p = settings.SNAPSHOTS / f"{sha}.txt"
    return p.read_bytes().decode("utf-8") if p.exists() else None


def read_page(url: str) -> dict:
    """Fetch a page as text and snapshot it. Returns {"url", "text", "sha256", "path", "retrieved_at"}."""
    r = request(url, accept="text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5")
    if r["status"] != 200:
        raise FetchRefused(f"HTTP {r['status']} from {urllib.parse.urlsplit(url).hostname}")
    ct = r.get("content_type", "")
    text = html_to_text(r["text"]) if ("html" in ct or r["text"].lstrip().startswith("<")) else r["text"]
    snap = save_snapshot(url, text)
    return {**snap, "text": text}


def _archive(url: str) -> str | None:
    try:
        j = get_json("https://archive.org/wayback/available", params={"url": url}, ttl_days=30, timeout=20)
        closest = (j.get("archived_snapshots") or {}).get("closest") or {}
        if closest.get("available") and closest.get("url", "").startswith("http"):
            return closest["url"].replace("http://", "https://", 1)
        r = request("https://web.archive.org/save/" + url, ttl_days=30, timeout=60)
        if r["status"] == 200 and "/web/" in r["url"]:
            return r["url"]
    except Exception:  # noqa: BLE001 - archiving is best effort; the text snapshot is kept anyway
        return None
    return None


def start_archive(url: str) -> None:
    if os.getenv("NO_ARCHIVE") == "1" or os.getenv("CHRONOS_OFFLINE") == "1":
        return
    with _lock:
        if url not in _archives:
            _archives[url] = _archive_pool.submit(_archive, url)


def archive_url(url: str, wait: float = 20) -> str | None:
    f = _archives.get(url)
    if f is None:
        return None
    try:
        return f.result(timeout=wait)
    except Exception:  # noqa: BLE001
        return None
