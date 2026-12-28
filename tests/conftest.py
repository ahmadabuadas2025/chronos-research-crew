"""Tests run offline against a small fixture atlas (tests/fixtures/atlas) in a temporary workspace."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

FIX = Path(__file__).parent / "fixtures"
os.environ["CHRONOS_ATLAS_DIR"] = str(FIX / "atlas")
os.environ["ATLAS_SOURCE"] = "local"
os.environ["CHRONOS_OFFLINE"] = "1"
os.environ["NO_ARCHIVE"] = "1"
os.environ["AUTO_PR"] = "false"
for k in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "CEREBRAS_API_KEY", "ANTHROPIC_API_KEY",
          "SERPER_API_KEY", "GITHUB_TOKEN", "OLLAMA_MODEL", "LLM_PROVIDER", "VERIFIER_PROVIDER"):
    os.environ[k] = ""


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    from chronos_research import atlas, fetch, settings
    for name, sub in (("RUNS", "runs"), ("SNAPSHOTS", "snapshots"), ("CACHE", "cache"), ("BRIEFS", "briefs"),
                      ("PENDING", "changesets/pending"), ("APPROVED", "changesets/approved"),
                      ("REJECTED", "changesets/rejected"), ("APPROVALS_LOG", "changesets/approvals.jsonl"),
                      ("STATS", "stats.json")):
        monkeypatch.setattr(settings, name, tmp_path / sub)
    lessons_file = tmp_path / "lessons.yaml"
    lessons_file.write_text((settings.KNOWLEDGE / "lessons.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(settings, "LESSONS", lessons_file)
    monkeypatch.setattr(fetch, "_INDEX", None)
    settings.ensure_dirs()
    atlas.clear_cache()
    yield tmp_path
    atlas.clear_cache()
