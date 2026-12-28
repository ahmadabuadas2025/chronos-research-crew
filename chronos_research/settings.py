"""Paths and environment settings shared by every module (adapted from the tender crew)."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent  # the project: code, knowledge/ (rules), evals/ (test set)
load_dotenv(ROOT / ".env")
# Unattended runs: no telemetry and no interactive "View trace?" prompt from CrewAI.
os.environ.setdefault("CREWAI_TELEMETRY_OPT_OUT", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

KNOWLEDGE = ROOT / "knowledge"
EVALS = ROOT / "evals"

# Everything the crew writes lives under ONE folder, CREW_DATA_DIR (default ./data, relative to the
# project). Moving the crew elsewhere later (e.g. a GitHub Actions worker) means moving this folder.
DATA: Path
BRIEFS: Path
RUNS: Path
SNAPSHOTS: Path
CACHE: Path
CHANGESETS: Path
PENDING: Path
APPROVED: Path
REJECTED: Path
APPROVALS_LOG: Path
LESSONS: Path
DEMOTED: Path
STATS: Path
EVAL_HISTORY: Path
EVAL_RUNS: Path


def data_dir_from_env() -> Path:
    raw = os.getenv("CREW_DATA_DIR", "").strip() or "data"
    p = Path(os.path.expanduser(raw))
    return (p if p.is_absolute() else ROOT / p).resolve()


def set_data_dir(path: Path | str) -> Path:
    """Point every state path at `path` (used at import, and by tests)."""
    global DATA, BRIEFS, RUNS, SNAPSHOTS, CACHE, CHANGESETS, PENDING, APPROVED, REJECTED, APPROVALS_LOG
    global LESSONS, DEMOTED, STATS, EVAL_HISTORY, EVAL_RUNS
    DATA = Path(path)
    BRIEFS = DATA / "briefs"
    RUNS = DATA / "runs"
    SNAPSHOTS = DATA / "snapshots"
    CACHE = DATA / "cache"
    CHANGESETS = DATA / "changesets"
    PENDING = CHANGESETS / "pending"
    APPROVED = CHANGESETS / "approved"
    REJECTED = CHANGESETS / "rejected"
    APPROVALS_LOG = CHANGESETS / "approvals.jsonl"
    LESSONS = DATA / "lessons.yaml"          # seeded from knowledge/lessons.yaml on first use
    DEMOTED = DATA / "demoted_domains.yaml"  # source domains a person chose to demote
    STATS = DATA / "stats.json"
    EVAL_HISTORY = DATA / "evals" / "history.jsonl"
    EVAL_RUNS = DATA / "evals" / "runs"
    return DATA


set_data_dir(data_dir_from_env())

USER_AGENT = ("ChronosResearchCrew/0.1 (history research for the Chronos Atlas project; read-only; "
              "https://github.com/ahmadabuadas2025/chronos-research-crew)")


def ensure_dirs() -> None:
    for p in (BRIEFS, RUNS, SNAPSHOTS, CACHE, PENDING, APPROVED, REJECTED, EVAL_RUNS):
        p.mkdir(parents=True, exist_ok=True)
    if not LESSONS.exists() and (KNOWLEDGE / "lessons.yaml").exists():
        LESSONS.write_text((KNOWLEDGE / "lessons.yaml").read_text(encoding="utf-8"), encoding="utf-8")


def demoted_domains() -> list[str]:
    """Domains demoted by a person (in the data folder) plus any listed in knowledge/source_tiers.yaml."""
    out = list(load_yaml("source_tiers.yaml").get("demoted") or [])
    if DEMOTED.exists():
        out += list((yaml.safe_load(DEMOTED.read_text(encoding="utf-8")) or {}).get("demoted") or [])
    return sorted(set(out))


@lru_cache(maxsize=None)
def load_yaml(name: str) -> dict | list:
    with open(KNOWLEDGE / name, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def atlas_dir() -> Path | None:
    raw = os.getenv("CHRONOS_ATLAS_DIR", "~/chronos-atlas").strip()
    if not raw:
        return None
    p = Path(os.path.expanduser(raw))
    return p if (p / "data" / "events.json").exists() else None


def atlas_repo() -> str:
    return os.getenv("CHRONOS_ATLAS_REPO", "ahmadabuadas2025/Chronos-Atlas").strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name) or default)
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def run_budget_usd() -> float:
    """AGENT_RUN_BUDGET_USD caps paid fallbacks for every run (0 = free providers only)."""
    return max(0.0, env_float("AGENT_RUN_BUDGET_USD", 0.0))


# Every provider the crew can use. Free tiers have daily limits, so the crew walks this chain:
# when one provider runs out mid-run, the step is retried on the next one.
# price: USD per million tokens (input, output); 0 for free tiers. A provider is "paid" when either is > 0.
PROVIDERS: dict[str, dict] = {
    "groq": {"key_env": "GROQ_API_KEY", "model_env": "GROQ_MODEL", "default_model": "openai/gpt-oss-120b",
             "prefix": "openai/", "base_url": "https://api.groq.com/openai/v1",
             "signup": "https://console.groq.com/keys", "max_tokens": 4000, "price": (0.0, 0.0)},
    "gemini": {"key_env": "GEMINI_API_KEY", "model_env": "GEMINI_MODEL", "default_model": "gemini-flash-lite-latest",
               "prefix": "openai/", "base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "signup": "https://aistudio.google.com/apikey", "price": (0.0, 0.0)},
    "openrouter": {"key_env": "OPENROUTER_API_KEY", "model_env": "OPENROUTER_MODEL",
                   "default_model": "nvidia/nemotron-3-ultra-550b-a55b:free", "prefix": "openrouter/",
                   "base_url": "https://openrouter.ai/api/v1", "signup": "https://openrouter.ai/keys",
                   "price": (0.0, 0.0)},
    "cerebras": {"key_env": "CEREBRAS_API_KEY", "model_env": "CEREBRAS_MODEL", "default_model": "gpt-oss-120b",
                 "prefix": "cerebras/", "base_url": None, "signup": "https://cloud.cerebras.ai", "price": (0.0, 0.0)},
    "anthropic": {"key_env": "ANTHROPIC_API_KEY", "model_env": "MODEL", "default_model": "claude-sonnet-5-5",
                  "prefix": "anthropic/", "base_url": None, "signup": "https://console.anthropic.com",
                  "price": (3.0, 15.0)},
    "ollama": {"key_env": None, "model_env": "OLLAMA_MODEL", "default_model": None, "prefix": "ollama/",
               "base_url": None, "signup": "https://ollama.com/download", "price": (0.0, 0.0)},
}
DEFAULT_CHAIN = "groq,gemini,openrouter,cerebras,anthropic,ollama"


def _clean(value: str | None) -> str:
    v = (value or "").split(" #")[0].strip()
    return "" if v.startswith("#") or v.lower() in ("", "none", "your-key-here") else v


def model_price(provider: str, model: str) -> tuple[float, float]:
    """USD per million input/output tokens. OpenRouter models ending in ':free' cost nothing; other
    OpenRouter models are treated as paid at OPENROUTER_PRICE_IN/OUT (default 1/4) so the budget guards them."""
    if provider == "openrouter" and not model.endswith(":free"):
        return env_float("OPENROUTER_PRICE_IN", 1.0), env_float("OPENROUTER_PRICE_OUT", 4.0)
    return PROVIDERS.get(provider, {}).get("price", (0.0, 0.0))


def is_paid(cfg: dict) -> bool:
    pin, pout = model_price(cfg["provider"], cfg["model"])
    return pin > 0 or pout > 0


def llm_candidates(kind: str = "main", budget_usd: float | None = None) -> list[dict]:
    """Configured providers in fallback order (LLM_PROVIDERS, else DEFAULT_CHAIN).

    LLM_PROVIDER (or VERIFIER_PROVIDER for kind="verifier") is moved to the front. With a budget
    of 0, paid providers are left out entirely.
    """
    order = os.getenv("LLM_PROVIDERS") or DEFAULT_CHAIN
    first = _clean(os.getenv("LLM_PROVIDER")).lower()
    if kind == "verifier" and _clean(os.getenv("VERIFIER_PROVIDER")):
        first = _clean(os.getenv("VERIFIER_PROVIDER")).lower()
    names = [n.strip().lower() for n in order.split(",") if n.strip()]
    if first:
        if first in names:
            names.remove(first)
        names.insert(0, first)
    budget = run_budget_usd() if budget_usd is None else budget_usd
    out = []
    for name in names:
        p = PROVIDERS.get(name)
        if not p:
            continue
        key = _clean(os.getenv(p["key_env"])) if p["key_env"] else "ollama"
        model = _clean(os.getenv(p["model_env"])) or p["default_model"]
        if not key or not model:
            continue
        if name == "ollama" and not _clean(os.getenv("OLLAMA_MODEL")):
            continue  # local models only when the user names one
        model = model.split("/", 1)[1] if name == "anthropic" and model.startswith("anthropic/") else model
        cfg = {"provider": name, "model": p["prefix"] + model, "api_key": key,
               "max_tokens": p.get("max_tokens", 8000)}
        if p["base_url"]:
            cfg["base_url"] = p["base_url"]
        if budget <= 0 and is_paid(cfg):
            continue
        out.append(cfg)
    return out


def llm_settings(kind: str = "main") -> dict:
    c = llm_candidates(kind)
    return c[0] if c else {}


def auto_pr() -> bool:
    """AUTO_PR=true: a change set with no blockers opens its PR right after the run (still never merged).
    Default false: it waits for a person to click Approve."""
    return (os.getenv("AUTO_PR") or "false").strip().lower() in ("1", "true", "yes", "on")


def max_rpm() -> int:
    return env_int("LLM_MAX_RPM", 20)


def limits() -> dict:
    return {"max_iter": env_int("AGENT_MAX_ITER", 8),
            "max_execution_time": env_int("AGENT_MAX_EXECUTION_SECONDS", 300),
            "max_tokens": env_int("AGENT_MAX_TOKENS_PER_TASK", 4000)}


def research_parallel() -> int:
    """Researchers working at once (one per sub-cell). 1 is gentler on a low-RAM machine."""
    return max(1, min(4, env_int("RESEARCH_PARALLEL", 2)))
