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
    """Every test gets its own empty CREW_DATA_DIR."""
    from chronos_research import atlas, fetch, settings
    old = settings.DATA
    settings.set_data_dir(tmp_path / "data")
    monkeypatch.setattr(fetch, "_INDEX", None)
    settings.ensure_dirs()
    atlas.clear_cache()
    yield tmp_path
    settings.set_data_dir(old)
    atlas.clear_cache()
