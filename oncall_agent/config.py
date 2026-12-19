"""All runtime configuration comes from environment variables (never from files)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SANDBOX_DIR = PROJECT_ROOT / "sandbox" / "scenarios"
FAKE_SCRIPTS_DIR = PROJECT_ROOT / "fake_scripts"
RUNS_DIR = PROJECT_ROOT / "runs"


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_float(name: str, default: float) -> float:
    raw = _env(name)
    return float(raw) if raw else default


@dataclass(frozen=True)
class Config:
    # Which model backend drives the agent: fake | anthropic | openai
    provider: str
    anthropic_model: str
    anthropic_effort: str
    anthropic_fallbacks: str  # "default" (server-side refusal fallback) or "off"
    openai_model: str
    # Sentry
    sentry_dsn: str
    sentry_environment: str
    sentry_local_capture: str  # path of a JSONL file; only used when SENTRY_DSN is empty
    record_content: bool  # put prompts / tool I/O on spans
    llm_spans: str  # "manual" (default) or "auto" (let the SDK integration create chat spans)
    # Simulation knobs
    sandbox_latency_scale: float
    fake_latency_scale: float

    @staticmethod
    def from_env() -> "Config":
        provider = _env("LLM_PROVIDER", "fake").lower()
        if provider not in {"fake", "anthropic", "openai"}:
            raise SystemExit(f"LLM_PROVIDER must be fake, anthropic or openai (got {provider!r})")
        llm_spans = _env("SENTRY_LLM_SPANS", "manual").lower()
        if llm_spans not in {"manual", "auto"}:
            raise SystemExit("SENTRY_LLM_SPANS must be manual or auto")
        return Config(
            provider=provider,
            anthropic_model=_env("ANTHROPIC_MODEL", "claude-opus-5-5"),
            anthropic_effort=_env("ANTHROPIC_EFFORT", "medium"),
            anthropic_fallbacks=_env("ANTHROPIC_FALLBACKS", "default"),
            openai_model=_env("OPENAI_MODEL"),
            sentry_dsn=_env("SENTRY_DSN"),
            sentry_environment=_env("SENTRY_ENVIRONMENT", "demo"),
            sentry_local_capture=_env("SENTRY_LOCAL_CAPTURE"),
            record_content=_env("SENTRY_RECORD_CONTENT", "1") not in {"0", "false", "no"},
            llm_spans=llm_spans,
            sandbox_latency_scale=_env_float("SANDBOX_LATENCY_SCALE", 1.0),
            fake_latency_scale=_env_float("FAKE_MODEL_LATENCY_SCALE", 1.0),
        )
