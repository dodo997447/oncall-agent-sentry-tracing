"""Sentry Agent Tracing for the triage agent (manual instrumentation, sentry-sdk 3.x).

Span layout (per the Sentry manual-instrumentation spec):

    triage INC-1042                       sentry.op=function   (segment / root)
    └── invoke_agent oncall-triage@v1     sentry.op=gen_ai.invoke_agent
        ├── chat claude-opus-5-5          sentry.op=gen_ai.chat
        ├── execute_tool tail_error_log   sentry.op=gen_ai.execute_tool
        ├── chat claude-opus-5-5
        └── ...

Three modes:
  * SENTRY_DSN set            -> spans go to Sentry.
  * SENTRY_LOCAL_CAPTURE=path -> the real SDK runs with a capturing transport that writes
                                 the span envelopes to a local JSONL file; nothing leaves the machine.
  * neither                   -> the SDK is not initialised; spans are no-ops.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, Iterator

import sentry_sdk
from sentry_sdk.transport import Transport

from .config import PROJECT_ROOT, Config

# A syntactically valid DSN on a reserved, non-resolvable domain. It is only used
# together with the capturing transport below, which never opens a connection.
_LOCAL_PLACEHOLDER_DSN = "https://public@o0.ingest.example.invalid/0"


class LocalCaptureTransport(Transport):
    """Writes every envelope item to a JSONL file instead of sending it."""

    path: Path | None = None

    def capture_envelope(self, envelope) -> None:  # noqa: D401
        if LocalCaptureTransport.path is None:
            return
        with LocalCaptureTransport.path.open("a", encoding="utf-8") as fh:
            for item in envelope:
                try:
                    payload = json.loads(item.get_bytes())
                except Exception:  # binary items are not interesting here
                    continue
                fh.write(json.dumps({"type": item.type, "payload": payload}) + "\n")


def init_sentry(cfg: Config) -> str:
    """Initialise the SDK. Returns the mode: 'sentry', 'local-capture' or 'disabled'."""
    if not cfg.sentry_dsn and not cfg.sentry_local_capture:
        return "disabled"

    common: dict[str, Any] = dict(
        traces_sample_rate=1.0,
        environment=cfg.sentry_environment,
        release="oncall-triage-demo@0.1.0",
        # Do not send this machine's hostname.
        server_name="oncall-agent-demo",
        # Prompt/response capture for the SDK's own AI integrations (manual spans are not filtered by this).
        data_collection={"gen_ai": {"inputs": cfg.record_content, "outputs": cfg.record_content}},
    )
    if cfg.llm_spans == "manual":
        # We create gen_ai.chat spans ourselves; switch the auto integrations off so the same
        # model call is not recorded twice.
        disabled = []
        try:
            from sentry_sdk.integrations.anthropic import AnthropicIntegration
            disabled.append(AnthropicIntegration())
        except Exception:
            pass
        try:
            from sentry_sdk.integrations.openai import OpenAIIntegration
            disabled.append(OpenAIIntegration())
        except Exception:
            pass
        common["disabled_integrations"] = disabled

    if cfg.sentry_dsn:
        sentry_sdk.init(dsn=cfg.sentry_dsn, **common)
        return "sentry"

    path = Path(cfg.sentry_local_capture)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    LocalCaptureTransport.path = path
    sentry_sdk.init(dsn=_LOCAL_PLACEHOLDER_DSN, transport=LocalCaptureTransport, **common)
    return "local-capture"


def flush() -> None:
    sentry_sdk.flush()


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


# Per-part cap for content copied onto spans. The SDK itself does not truncate
# (max_value_length defaults to None), and a naive v1 run can put a 170 KB log
# into every chat span. Clipping each part keeps the JSON valid; the token
# counts on the span still reflect what the model really received.
MAX_CONTENT_CHARS = int(os.environ.get("SENTRY_MAX_CONTENT_CHARS", "8000"))


def _clip(text: str) -> str:
    if len(text) <= MAX_CONTENT_CHARS:
        return text
    return text[:MAX_CONTENT_CHARS] + f"... [clipped for telemetry: {len(text)} chars total]"


def _clip_messages(messages: list[dict]) -> list[dict]:
    out = []
    for m in messages:
        parts = []
        for p in m.get("parts", []):
            if isinstance(p.get("content"), str):
                p = {**p, "content": _clip(p["content"])}
            parts.append(p)
        out.append({**m, "parts": parts})
    return out


class Tracer:
    """Small facade so the agent loop reads cleanly."""

    def __init__(self, cfg: Config, agent_name: str, provider_name: str, request_model: str,
                 pipeline: str = "oncall-triage"):
        self.cfg = cfg
        self.agent_name = agent_name
        self.provider_name = provider_name
        self.request_model = request_model
        self.pipeline = pipeline

    # ------------------------------------------------------------------ root + agent
    @contextmanager
    def root(self, incident_id: str, attrs: dict[str, Any]) -> Iterator[Any]:
        with sentry_sdk.start_span(name=f"triage {incident_id}",
                                   attributes={"sentry.op": "function", **attrs}) as span:
            yield span

    @contextmanager
    def agent(self, system: str, tools: list[dict], user_text: str) -> Iterator[Any]:
        attrs: dict[str, Any] = {
            "sentry.op": "gen_ai.invoke_agent",
            "gen_ai.operation.name": "invoke_agent",
            "gen_ai.agent.name": self.agent_name,
            "gen_ai.pipeline.name": self.pipeline,
            "gen_ai.provider.name": self.provider_name,
            "gen_ai.request.model": self.request_model,
        }
        if self.cfg.record_content:
            attrs["gen_ai.system_instructions"] = system
            attrs["gen_ai.tool.definitions"] = _j([{"name": t["name"], "description": t["description"]}
                                                   for t in tools])
            attrs["gen_ai.input.messages"] = _j([{"role": "user", "parts": [{"type": "text", "content": user_text}]}])
        with sentry_sdk.start_span(name=f"invoke_agent {self.agent_name}", attributes=attrs) as span:
            yield span

    def finish_agent(self, span, final_text: str, totals: dict[str, int], error_type: str | None) -> None:
        if self.cfg.record_content:
            span.set_attribute("gen_ai.output.messages", _j(
                [{"role": "assistant", "parts": [{"type": "text", "content": final_text}]}]))
        span.set_attribute("gen_ai.usage.input_tokens", totals["input_tokens"])
        span.set_attribute("gen_ai.usage.output_tokens", totals["output_tokens"])
        span.set_attribute("gen_ai.usage.total_tokens", totals["input_tokens"] + totals["output_tokens"])
        if totals.get("cache_read_input_tokens"):
            span.set_attribute("gen_ai.usage.cache_read.input_tokens", totals["cache_read_input_tokens"])
        if error_type:
            span.status = "error"
            span.set_attribute("error.type", error_type)

    # ------------------------------------------------------------------ model call
    def chat(self, input_messages: list[dict], system: str, tools: list[dict], params: dict[str, Any],
             auto_instrumented: bool):
        if self.cfg.llm_spans == "auto" and auto_instrumented:
            return nullcontext(None)  # the SDK integration creates the chat span
        attrs: dict[str, Any] = {
            "sentry.op": "gen_ai.chat",
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": self.provider_name,
            "gen_ai.request.model": self.request_model,
            "gen_ai.agent.name": self.agent_name,
            "gen_ai.pipeline.name": self.pipeline,
        }
        if "max_tokens" in params:
            attrs["gen_ai.request.max_tokens"] = params["max_tokens"]
        if "reasoning_level" in params:
            attrs["gen_ai.request.reasoning.level"] = params["reasoning_level"]
        if self.cfg.record_content:
            attrs["gen_ai.system_instructions"] = system
            attrs["gen_ai.tool.definitions"] = _j([{"name": t["name"], "description": t["description"]}
                                                   for t in tools])
            attrs["gen_ai.input.messages"] = _j(_clip_messages(input_messages))
        return sentry_sdk.start_span(name=f"chat {self.request_model}", attributes=attrs)

    def finish_chat(self, span, turn) -> None:
        if span is None:
            return
        span.set_attribute("gen_ai.response.model", turn.response_model)
        if turn.response_id:
            span.set_attribute("gen_ai.response.id", turn.response_id)
        span.set_attribute("gen_ai.response.finish_reasons", _j([turn.finish_reason]))
        u = turn.usage
        span.set_attribute("gen_ai.usage.input_tokens", u.input_tokens)
        span.set_attribute("gen_ai.usage.output_tokens", u.output_tokens)
        span.set_attribute("gen_ai.usage.total_tokens", u.input_tokens + u.output_tokens)
        if u.cache_read_input_tokens:
            span.set_attribute("gen_ai.usage.cache_read.input_tokens", u.cache_read_input_tokens)
        if u.cache_creation_input_tokens:
            span.set_attribute("gen_ai.usage.cache_creation.input_tokens", u.cache_creation_input_tokens)
        if u.reasoning_output_tokens:
            span.set_attribute("gen_ai.usage.reasoning.output_tokens", u.reasoning_output_tokens)
        if u.estimated:
            span.set_attribute("app.usage.estimated", True)
        span.set_attribute("app.tool_calls_requested", len(turn.tool_calls))
        if self.cfg.record_content:
            span.set_attribute("gen_ai.output.messages", _j(_clip_messages([output_message(turn)])))
        if turn.kind in {"refusal", "truncated"}:
            span.status = "error"
            span.set_attribute("error.type", turn.kind)

    # ------------------------------------------------------------------ tool call
    def tool(self, call, description: str):
        attrs: dict[str, Any] = {
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.agent.name": self.agent_name,
            "gen_ai.pipeline.name": self.pipeline,
            "gen_ai.tool.name": call.name,
            "gen_ai.tool.description": description,
            "gen_ai.tool.call.id": call.id,
        }
        if self.cfg.record_content:
            attrs["gen_ai.tool.call.arguments"] = _j(call.arguments)
        return sentry_sdk.start_span(name=f"execute_tool {call.name}", attributes=attrs)

    def finish_tool(self, span, outcome) -> None:
        span.set_attribute("app.tool.cache_hit", outcome.cache_hit)
        span.set_attribute("app.tool.duplicate_call", outcome.duplicate)
        span.set_attribute("app.tool.truncated", outcome.truncated)
        span.set_attribute("app.tool.raw_chars", outcome.raw_chars)
        span.set_attribute("app.tool.result_chars", len(outcome.content))
        if self.cfg.record_content:
            span.set_attribute("gen_ai.tool.call.result", _clip(outcome.content))
        if not outcome.ok:
            span.status = "error"
            span.set_attribute("error.type", outcome.error_type or "ToolError")
            span.set_attribute("sentry.status.message", outcome.content[:200])


def output_message(turn) -> dict:
    parts: list[dict] = []
    if turn.reasoning_text:
        parts.append({"type": "reasoning", "content": turn.reasoning_text})
    if turn.text:
        parts.append({"type": "text", "content": turn.text})
    for c in turn.tool_calls:
        parts.append({"type": "tool_call", "id": c.id, "name": c.name, "arguments": c.arguments})
    return {"role": "assistant", "parts": parts}
