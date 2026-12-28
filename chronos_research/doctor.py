"""python -m chronos_research doctor: is this computer ready to run the crew?

Checks Python, the data folder, which keys are set (names only, never values), provider reachability,
the GitHub token's scope, the Chronos Atlas copy, free disk and free RAM. Nothing is written anywhere
except a tiny test file in the data folder (removed again), and no secret is printed.
"""
from __future__ import annotations

import os
import platform
import shutil
import sys
import time
from pathlib import Path

from . import settings

KEYS = [("GROQ_API_KEY", "LLM provider"), ("GEMINI_API_KEY", "LLM provider"), ("OPENROUTER_API_KEY", "LLM provider"),
        ("CEREBRAS_API_KEY", "LLM provider"), ("ANTHROPIC_API_KEY", "LLM provider (paid)"),
        ("OLLAMA_MODEL", "local LLM"), ("SERPER_API_KEY", "web search"), ("GITHUB_TOKEN", "opens PRs after approval")]
LOW_RAM_GB = 1.5      # below this: warn
MIN_DISK_GB = 2.0


def ram_gb() -> tuple[float | None, float | None]:
    """(available, total) in GB, or (None, None) when the platform does not say."""
    try:
        if sys.platform == "win32":
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MEMORYSTATUSEX()
            m.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return m.ullAvailPhys / 1e9, m.ullTotalPhys / 1e9
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            k, v = line.split(":", 1)
            info[k] = int(v.split()[0]) * 1024
        return info.get("MemAvailable", 0) / 1e9, info.get("MemTotal", 0) / 1e9
    except Exception:  # noqa: BLE001
        return None, None


def _row(rows, status, check, detail=""):
    rows.append((status, check, detail))


def run(llm: bool = True, github: bool = True) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    v = sys.version_info
    _row(rows, "ok" if (3, 11) <= v[:2] < (3, 14) else "fail", "Python",
         f"{platform.python_version()} ({'supported' if (3, 11) <= v[:2] < (3, 14) else 'needs 3.11–3.13'})")
    _row(rows, "ok" if (settings.ROOT / ".env").exists() else "warn", ".env",
         "found" if (settings.ROOT / ".env").exists() else "missing: copy .env.example to .env and add keys")

    # data folder
    data = settings.DATA
    try:
        settings.ensure_dirs()
        probe = data / f".doctor-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        _row(rows, "ok", "data folder (CREW_DATA_DIR)", f"{data} (writable)")
    except OSError as exc:
        _row(rows, "fail", "data folder (CREW_DATA_DIR)", f"{data}: {exc}")
    free = shutil.disk_usage(data if data.exists() else settings.ROOT).free / 1e9
    _row(rows, "ok" if free >= MIN_DISK_GB else "warn", "free disk", f"{free:.1f} GB"
         + ("" if free >= MIN_DISK_GB else f" (under {MIN_DISK_GB:.0f} GB: snapshots and the cache grow with every run)"))
    avail, total = ram_gb()
    if avail is None:
        _row(rows, "info", "free RAM", "unknown on this platform")
    elif avail < LOW_RAM_GB:
        _row(rows, "warn", "free RAM", f"{avail:.1f} of {total:.1f} GB free. Low: close other apps, and set "
             f"RESEARCH_PARALLEL=1 in .env (now {settings.research_parallel()}) so one researcher runs at a time")
    else:
        _row(rows, "ok", "free RAM", f"{avail:.1f} of {total:.1f} GB free")

    # keys: names only
    for name, what in KEYS:
        set_ = bool((os.getenv(name) or "").strip())
        status = "ok" if set_ else ("info" if name not in ("SERPER_API_KEY",) else "warn")
        _row(rows, status, f"{name} ({what})", "set" if set_ else "not set")
    free_llm = settings.llm_candidates(budget_usd=0)
    _row(rows, "ok" if free_llm else "fail", "provider chain (free, budget 0)",
         " → ".join(c["provider"] for c in free_llm) or "no free provider has a key: add one to .env")
    if not (os.getenv("SERPER_API_KEY") or "").strip():
        _row(rows, "warn", "web search", "without SERPER_API_KEY figures rarely get a second source for their name")

    # reachability
    import httpx
    for label, url in (("Wikidata reachable", "https://www.wikidata.org/w/api.php?action=query&meta=siteinfo&format=json"),
                       ("Wikimedia Commons reachable", "https://commons.wikimedia.org/w/api.php?action=query&meta=siteinfo&format=json")):
        try:
            t = time.time()
            c = httpx.get(url, timeout=15, headers={"User-Agent": settings.USER_AGENT}).status_code
            _row(rows, "ok" if c == 200 else "warn", label, f"HTTP {c} in {time.time() - t:.1f}s")
        except httpx.HTTPError as exc:
            _row(rows, "fail", label, type(exc).__name__)
    if llm:
        from .llm import check_providers
        for r in check_providers():
            _row(rows, "ok" if r["ok"] else ("info" if r["paid"] else "warn"),
                 f"LLM {r['provider']} ({r['model']})", ("paid · " if r["paid"] else "") + r["message"])
    else:
        _row(rows, "info", "LLM providers", "skipped (--no-llm)")

    # Chronos Atlas
    ad = settings.atlas_dir()
    if ad:
        age = (time.time() - (ad / "data" / "events.json").stat().st_mtime) / 86400
        _row(rows, "ok" if age < 14 else "warn", "Chronos Atlas copy",
             f"{ad} (data changed {age:.0f} days ago" + ("; run git pull there)" if age >= 14 else ")"))
    else:
        _row(rows, "info", "Chronos Atlas copy", "no local clone (CHRONOS_ATLAS_DIR): data is read from GitHub")

    if github:
        from .github_pr import token_report
        for status, check, detail in token_report():
            _row(rows, status, f"GitHub: {check}", detail)
    _row(rows, "info", "AUTO_PR", "on: blocker-free change sets open PRs by themselves" if settings.auto_pr()
         else "off: every PR waits for Approve")
    return rows
