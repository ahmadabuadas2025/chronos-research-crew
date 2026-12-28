"""Provider fallback chain: order, budget, verifier preference, switching on limits."""
import pytest

from chronos_research import settings
from chronos_research.events import RunLog, read_events
from chronos_research.llm import Ledger, StepRunner, is_daily_limit, is_provider_exhausted
from chronos_research.schemas import Plan


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "g")
    monkeypatch.setenv("OPENROUTER_API_KEY", "o")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "a")
    monkeypatch.setenv("LLM_PROVIDERS", "groq,gemini,openrouter,cerebras,anthropic,ollama")
    monkeypatch.setenv("OPENROUTER_MODEL", "some/model:free")


def test_chain_order_and_free_only_budget(keys):
    names = [c["provider"] for c in settings.llm_candidates(budget_usd=0)]
    assert names == ["groq", "openrouter"]  # anthropic is paid: left out at budget 0
    names = [c["provider"] for c in settings.llm_candidates(budget_usd=1)]
    assert names == ["groq", "openrouter", "anthropic"]


def test_paid_openrouter_model_needs_budget(keys, monkeypatch):
    monkeypatch.setenv("OPENROUTER_MODEL", "anthropic/claude-sonnet")
    assert "openrouter" not in [c["provider"] for c in settings.llm_candidates(budget_usd=0)]


def test_verifier_provider_goes_first(keys, monkeypatch):
    monkeypatch.setenv("VERIFIER_PROVIDER", "openrouter")
    assert settings.llm_candidates("verifier", 0)[0]["provider"] == "openrouter"
    assert settings.llm_candidates("main", 0)[0]["provider"] == "groq"


def test_error_classification():
    assert is_provider_exhausted(Exception("Error code: 429 rate limit"))
    assert is_daily_limit(Exception("Rate limit reached ... tokens per day (TPD)"))
    assert is_daily_limit(Exception("free-models-per-day exceeded"))
    assert not is_daily_limit(Exception("429 tokens per minute"))
    assert not is_provider_exhausted(Exception("ValueError: bad schema"))


class _Result:
    def __init__(self, obj):
        self.pydantic = obj
        self.raw = ""


def test_switches_provider_when_one_hits_its_daily_limit(keys, monkeypatch):
    import crewai
    calls = []

    def kickoff(self, inputs=None):
        model = self.agents[0].llm.model
        calls.append(model)
        if "groq" in model or "gpt-oss" in model:
            raise RuntimeError("Error code: 429 - Rate limit reached for model in organization: tokens per day (TPD)")
        return _Result(Plan(questions=[]))

    monkeypatch.setattr(crewai.Crew, "kickoff", kickoff)
    run = RunLog("test")
    ledger = Ledger()
    sr = StepRunner(run, ledger, 0)
    out, cfg = sr.run_task("planner", "plan_task", {"brief": "", "cell": "", "focus": "", "want": "", "max_records": 1,
                                                    "sub_cells": "", "existing": "", "question": "", "lessons": "",
                                                    "max_questions": 1}, Plan)
    assert cfg["provider"] == "openrouter" and isinstance(out, Plan)
    assert "groq" in ledger.exhausted()
    sw = [e for e in read_events(run.run_id) if e["type"] == "provider_switch"]
    assert sw and sw[0]["data"]["from_provider"] == "groq" and sw[0]["data"]["daily"] is True
    # the exhausted provider is skipped for the rest of the run
    assert [c["provider"] for c in sr.candidates("main")] == ["openrouter"]


def test_no_provider_left_ends_cleanly(monkeypatch):
    run = RunLog("test")
    sr = StepRunner(run, Ledger(), 0)
    out, cfg = sr.run_task("planner", "plan_task", {}, Plan)
    assert out is None and cfg is None
    assert any(e["type"] == "limit_hit" for e in read_events(run.run_id))


def test_ledger_costs():
    led = Ledger()
    assert led.add({"provider": "groq", "model": "openai/gpt-oss-120b"}, 1000, 500, 1) == 0
    cost = led.add({"provider": "anthropic", "model": "anthropic/claude-sonnet-5-5"}, 1_000_000, 0, 1)
    assert cost == pytest.approx(3.0)
    assert led.cost == pytest.approx(3.0)
