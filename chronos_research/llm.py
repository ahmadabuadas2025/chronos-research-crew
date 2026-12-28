"""Small single-purpose crews on the provider fallback chain (adapted from the tender crew).

Each Flow step calls `StepRunner.run(agent, task, inputs, output_model)`: one agent, one task, one
pydantic output. When a provider hits its limit (or its daily quota partway through a run), the
step is retried on the next provider and that provider is skipped for the rest of the run.
Limits on every agent: max_iter, max execution time, max tokens per task, plus the run budget.
When a limit is hit the step ends cleanly (returns None) and the reason goes to the RunLog.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Type

import yaml
from pydantic import BaseModel

from . import settings
from .events import AGENT_NAMES, RunLog

CONFIG = Path(__file__).parent / "config"


class NoLLMConfigured(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):
    pass


NO_LLM_MSG = ("No usable language model. Add GROQ_API_KEY, GEMINI_API_KEY, OPENROUTER_API_KEY or CEREBRAS_API_KEY "
              "(free tiers) to .env, or raise the budget to allow a paid provider.")


def load_config() -> tuple[dict, dict]:
    with open(CONFIG / "agents.yaml", encoding="utf-8") as f:
        agents = yaml.safe_load(f)
    with open(CONFIG / "tasks.yaml", encoding="utf-8") as f:
        tasks = yaml.safe_load(f)
    return agents, tasks


def build_llm(cfg: dict, max_tokens: int | None = None):
    from crewai import LLM
    kwargs: dict[str, Any] = {"model": cfg["model"], "api_key": cfg["api_key"], "temperature": 0.1,
                              "max_tokens": min(int(max_tokens or settings.limits()["max_tokens"]),
                                                int(cfg.get("max_tokens", 8000)))}
    if cfg.get("base_url"):
        kwargs["base_url"] = cfg["base_url"]
    return LLM(**kwargs)


def is_provider_exhausted(e: BaseException) -> bool:
    t = str(e).lower()
    return any(s in t for s in ("429", "rate limit", "quota", "resource_exhausted", "503", "502", "500 ",
                                "overloaded", "unavailable", "timed out", "timeout", "connection",
                                "404", "not found", "401", "403", "invalid api key", "authentication",
                                "413", "request too large", "rate_limit_exceeded", "tokens per minute",
                                "tokens per day", "context length", "context_length", "maximum context",
                                "free-models-per-day", "credits"))


def is_daily_limit(e: BaseException) -> bool:
    t = str(e).lower()
    return any(s in t for s in ("per day", "tokens per day", "requests per day", "free-models-per-day", "daily",
                                "quota", "resource_exhausted", "credits", "tpd", "rpd"))


def friendly_error(e: BaseException) -> str:
    text = str(e)
    low = text.lower()
    if "429" in text or "rate limit" in low or "quota" in low or "resource_exhausted" in low:
        hint = " OpenRouter's free models allow about 50 requests a day." if "free-models-per-day" in text else ""
        return ("Every configured language model hit its rate limit." + hint +
                " Add another free key, wait for the daily reset, then resume the run.")
    if "404" in text and "model" in low:
        return "The model in .env is not available. Pick another model (it must support tool calling)."
    if "401" in text or "403" in text or "authentication" in low or "api key" in low:
        return "An API key in .env was refused. Check the key."
    return f"Step failed: {text[:240]}"


def parse_json_output(raw: str, schema: Type[BaseModel]) -> BaseModel | None:
    """First JSON object in `raw` that validates against `schema` (small models wrap JSON in text)."""
    text = re.sub(r"```(?:json)?", "", raw or "")
    dec = json.JSONDecoder()
    for m in list(re.finditer(r"\{", text))[:30]:
        try:
            obj, _ = dec.raw_decode(text[m.start():])
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            try:
                return schema.model_validate(obj)
            except Exception:  # noqa: BLE001
                continue
    return None


class Ledger:
    """Tokens and cost per provider/model for one run (persisted in the Flow state)."""

    def __init__(self, data: dict | None = None):
        self.data = data or {"by_model": {}, "cost_usd": 0.0, "requests": 0, "exhausted": []}
        self._lock = threading.Lock()

    def add(self, cfg: dict, prompt: int, completion: int, requests: int) -> float:
        pin, pout = settings.model_price(cfg["provider"], cfg["model"])
        cost = (prompt * pin + completion * pout) / 1_000_000
        with self._lock:
            key = f"{cfg['provider']}:{cfg['model']}"
            row = self.data["by_model"].setdefault(key, {"prompt_tokens": 0, "completion_tokens": 0,
                                                          "requests": 0, "cost_usd": 0.0})
            row["prompt_tokens"] += prompt
            row["completion_tokens"] += completion
            row["requests"] += requests
            row["cost_usd"] = round(row["cost_usd"] + cost, 6)
            self.data["cost_usd"] = round(self.data["cost_usd"] + cost, 6)
            self.data["requests"] += requests
        return cost

    @property
    def cost(self) -> float:
        return self.data["cost_usd"]

    def exhausted(self) -> set[str]:
        return set(self.data.get("exhausted") or [])

    def mark_exhausted(self, provider: str) -> None:
        with self._lock:
            if provider not in self.data["exhausted"]:
                self.data["exhausted"].append(provider)


class StepRunner:
    """Runs one agent + one task as a tiny sequential crew, on the provider chain."""

    def __init__(self, run: RunLog, ledger: Ledger, budget_usd: float, context: dict | None = None):
        self.run = run
        self.ledger = ledger
        self.budget = budget_usd
        self.agent_cfg, self.task_cfg = load_config()
        self.context = context or {}

    def candidates(self, kind: str) -> list[dict]:
        allow_paid = self.budget > 0 and self.ledger.cost < self.budget
        cands = settings.llm_candidates(kind, budget_usd=self.budget if allow_paid else 0)
        return [c for c in cands if c["provider"] not in self.ledger.exhausted()]

    def _step_callback(self, key: str):
        def cb(step: Any) -> None:
            tool = getattr(step, "tool", None)
            text = getattr(step, "thought", None) or getattr(step, "text", None) or getattr(step, "output", None) or ""
            if tool:
                self.run.emit("tool_call", f"{AGENT_NAMES.get(key, key)} uses {tool}", agent=key, tool=str(tool),
                              tool_input=str(getattr(step, "tool_input", ""))[:400])
            else:
                self.run.emit("agent_thought", str(text)[:280], agent=key)
        return cb

    def run_task(self, agent_key: str, task_key: str, inputs: dict, output: Type[BaseModel],
                 tools: list | None = None, kind: str = "main") -> tuple[BaseModel | None, dict | None]:
        """Returns (output or None, provider cfg used). None when every provider failed or a limit hit."""
        from crewai import Agent, Crew, Process, Task
        lim = settings.limits()
        cands = self.candidates(kind)
        if not cands:
            self.run.emit("limit_hit", "No language model left for this step (all exhausted or over budget). "
                          "Finishing it with the built-in rules.", agent=agent_key, reason="no_provider")
            return None, None
        if self.budget > 0 and self.ledger.cost >= self.budget:
            self.run.emit("limit_hit", f"Run budget ${self.budget:.2f} reached; paid providers are off.",
                          agent=agent_key, reason="budget")
        a = self.agent_cfg[agent_key]
        t = self.task_cfg[task_key]
        for i, cfg in enumerate(cands):
            self.run.provider = cfg
            self.run.active_agent = agent_key
            self.run.emit("agent_started", f"{AGENT_NAMES.get(agent_key, agent_key)} started on {cfg['provider']}",
                          agent=agent_key, task=task_key, provider=cfg["provider"], model=cfg["model"])
            llm = build_llm(cfg, lim["max_tokens"])
            agent = Agent(role=a["role"].strip(), goal=a["goal"].strip(), backstory=a["backstory"].strip(),
                          tools=tools or [], llm=llm, allow_delegation=False, verbose=False,
                          max_iter=int(a.get("max_iter", lim["max_iter"])),
                          max_execution_time=int(a.get("max_execution_time", lim["max_execution_time"])),
                          respect_context_window=True, step_callback=self._step_callback(agent_key))
            task = Task(description=t["description"].strip(), expected_output=t["expected_output"].strip(),
                        agent=agent, output_pydantic=output)
            crew = Crew(agents=[agent], tasks=[task], process=Process.sequential, verbose=False,
                        max_rpm=settings.max_rpm())
            started = time.time()
            try:
                result = crew.kickoff(inputs=inputs)
            except Exception as e:  # noqa: BLE001
                self._book(crew, cfg)
                msg = str(e)
                if "timeout" in msg.lower() and time.time() - started >= lim["max_execution_time"] - 5:
                    self.run.emit("limit_hit", f"{AGENT_NAMES.get(agent_key)} hit its time limit "
                                  f"({lim['max_execution_time']} s); the step ends with what it has.",
                                  agent=agent_key, reason="max_execution_time")
                    return None, cfg
                if not is_provider_exhausted(e):
                    self.run.write_text(f"error_{task_key}_{cfg['provider']}.txt", msg)
                    self.run.emit("agent_error", friendly_error(e), agent=agent_key, provider=cfg["provider"])
                    return None, cfg
                self.run.write_text(f"provider_error_{task_key}_{cfg['provider']}.txt", msg)
                if is_daily_limit(e):
                    self.ledger.mark_exhausted(cfg["provider"])
                nxt = cands[i + 1]["provider"] if i + 1 < len(cands) else "built-in rules"
                reason = "hit its limit" if any(k in msg.lower() for k in ("429", "413", "rate", "quota", "tokens per")) \
                    else "is unavailable"
                self.run.emit("provider_switch", f"{cfg['provider']} {reason}. Retrying this step with {nxt}.",
                              agent=agent_key, from_provider=cfg["provider"], to_provider=nxt,
                              daily=is_daily_limit(e))
                continue
            cost = self._book(crew, cfg)
            out = getattr(result, "pydantic", None)
            if out is None:
                out = parse_json_output(getattr(result, "raw", "") or "", output)
            if out is None:
                self.run.write_text(f"raw_{task_key}_{cfg['provider']}.txt", getattr(result, "raw", "") or "")
                self.run.emit("agent_error", f"{AGENT_NAMES.get(agent_key)} returned no valid {output.__name__}",
                              agent=agent_key, provider=cfg["provider"])
                continue
            self.run.emit("agent_finished", f"{AGENT_NAMES.get(agent_key)} finished ({cfg['provider']})",
                          agent=agent_key, provider=cfg["provider"], model=cfg["model"],
                          cost_usd=round(cost, 5), output=out)
            if self.budget > 0 and self.ledger.cost > self.budget:
                self.run.emit("limit_hit", f"Run budget ${self.budget:.2f} used up (${self.ledger.cost:.4f}); "
                              "later steps use free providers or the built-in rules.", agent=agent_key, reason="budget")
            return out, cfg
        return None, None

    def _book(self, crew: Any, cfg: dict) -> float:
        m = getattr(crew, "usage_metrics", None)
        if m is None:
            return 0.0
        prompt = int(getattr(m, "prompt_tokens", 0) or 0)
        completion = int(getattr(m, "completion_tokens", 0) or 0)
        reqs = int(getattr(m, "successful_requests", 0) or 0)
        cost = self.ledger.add(cfg, prompt, completion, reqs)
        self.run.emit("usage", f"{cfg['provider']}: {prompt + completion} tokens", provider=cfg["provider"],
                      model=cfg["model"], prompt_tokens=prompt, completion_tokens=completion, requests=reqs,
                      cost_usd=round(cost, 6), run_cost_usd=round(self.ledger.cost, 6))
        return cost


def check_providers() -> list[dict]:
    """One tiny request to each configured provider (paid ones included, so you can see them)."""
    out = []
    for cfg in settings.llm_candidates(budget_usd=1.0):
        item = {"provider": cfg["provider"], "model": cfg["model"], "paid": settings.is_paid(cfg)}
        try:
            reply = build_llm(cfg, 50).call("Reply with the single word OK.")
            item.update(ok=True, message=str(reply).strip()[:40] or "OK")
        except Exception as e:  # noqa: BLE001
            item.update(ok=False, message=friendly_error(e))
        out.append(item)
    return out
