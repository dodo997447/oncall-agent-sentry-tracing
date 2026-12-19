"""Model backends: a scripted offline fake, Anthropic, and OpenAI.

Each provider keeps its own native message history (so provider-specific blocks,
such as Anthropic thinking blocks, are passed back unchanged) and returns a
provider-neutral ModelTurn for the agent loop and for the Sentry spans.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from typing import Any

from .config import FAKE_SCRIPTS_DIR, Config


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Usage:
    # Totals follow Sentry's convention: input_tokens INCLUDES cache reads/writes,
    # output_tokens INCLUDES reasoning tokens. The other fields are subsets.
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    reasoning_output_tokens: int = 0
    estimated: bool = False  # True for the fake provider (chars/4 estimate)


@dataclass
class ModelTurn:
    kind: str  # "tool_use" | "final" | "refusal" | "truncated" | "continue"
    text: str
    tool_calls: list[ToolCall]
    usage: Usage
    response_model: str
    response_id: str | None
    finish_reason: str
    reasoning_text: str = ""


class Provider:
    name: str = "base"  # value for gen_ai.provider.name
    model: str = ""
    auto_instrumented: bool = False  # True if a Sentry SDK integration already wraps the call
    request_params: dict[str, Any] = {}

    def start(self, system: str, user_text: str, tools: list[dict], prompt_caching: bool) -> None:
        raise NotImplementedError

    def complete(self) -> ModelTurn:
        raise NotImplementedError

    def add_tool_results(self, results: list[tuple[ToolCall, str, bool]]) -> None:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# Offline fake model
# ---------------------------------------------------------------------------
class FakeProvider(Provider):
    """Replays a scripted transcript from fake_scripts/<scenario>.<profile>.json.

    It never looks at tool results; it exists to exercise the agent loop, the
    tools and the Sentry instrumentation without any API key. Token counts are
    estimated as ceil(chars / 4) over what a real request would contain, so
    context growth from large tool outputs is still visible.
    """

    name = "fake"

    def __init__(self, scenario: str, profile: str, latency_scale: float = 1.0):
        path = FAKE_SCRIPTS_DIR / f"{scenario}.{profile}.json"
        if not path.is_file():
            raise SystemExit(f"no fake script at {path}")
        script = json.loads(path.read_text())
        self.model = script["model"]
        self.turns: list[dict] = script["turns"]
        self.latency_scale = latency_scale
        self.request_params = {"max_tokens": 4096}
        self._i = 0
        self._history: list[dict] = []
        self._system = ""
        self._tools: list[dict] = []

    def start(self, system, user_text, tools, prompt_caching):
        self._system, self._tools = system, tools
        self._history = [{"role": "user", "content": user_text}]

    @staticmethod
    def _estimate(obj: Any) -> int:
        return math.ceil(len(json.dumps(obj, ensure_ascii=False)) / 4)

    def complete(self) -> ModelTurn:
        input_tokens = self._estimate([self._system, self._tools, self._history])
        if self._i >= len(self.turns):
            turn = {"text": "[fake model] script exhausted", "latency_s": 0.05}
        else:
            turn = self.turns[self._i]
        step = self._i
        self._i += 1
        time.sleep(float(turn.get("latency_s", 0.3)) * self.latency_scale)
        calls = [ToolCall(f"call_{step}_{j}", c["name"], c.get("arguments", {}))
                 for j, c in enumerate(turn.get("tool_calls", []))]
        self._history.append({"role": "assistant", "content": turn.get("text", ""),
                              "tool_calls": [c.__dict__ for c in calls]})
        output_tokens = self._estimate(turn.get("text", "")) + sum(self._estimate(c.__dict__) for c in calls)
        reasoning = turn.get("reasoning", "")
        if reasoning:
            output_tokens += self._estimate(reasoning)
        return ModelTurn(
            kind="tool_use" if calls else "final",
            text=turn.get("text", ""),
            tool_calls=calls,
            usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens,
                        reasoning_output_tokens=self._estimate(reasoning) if reasoning else 0, estimated=True),
            response_model=self.model,
            response_id=f"fake-{step}",
            finish_reason="tool_calls" if calls else "stop",
            reasoning_text=reasoning,
        )

    def add_tool_results(self, results):
        for call, content, is_error in results:
            self._history.append({"role": "tool", "tool_call_id": call.id, "is_error": is_error, "content": content})


# ---------------------------------------------------------------------------
# Anthropic (Claude)
# ---------------------------------------------------------------------------
class AnthropicProvider(Provider):
    name = "anthropic"

    def __init__(self, cfg: Config):
        import anthropic  # imported lazily so the fake mode needs no API package

        # Credentials are resolved by the SDK itself (ANTHROPIC_API_KEY or `ant auth login`).
        self.client = anthropic.Anthropic()
        self.model = cfg.anthropic_model
        self.effort = cfg.anthropic_effort
        self.fallbacks = cfg.anthropic_fallbacks
        self.max_tokens = 16000
        # Sentry's Anthropic integration wraps client.messages.create, not client.beta.messages.create.
        self.auto_instrumented = self.fallbacks == "off"
        self.request_params = {"max_tokens": self.max_tokens, "reasoning_level": self.effort}
        self.messages: list[dict] = []

    def start(self, system, user_text, tools, prompt_caching):
        self.system = system
        self.tools = [{"name": t["name"], "description": t["description"], "input_schema": t["input_schema"]}
                      for t in tools]
        self.prompt_caching = prompt_caching
        self.messages = [{"role": "user", "content": user_text}]

    def complete(self) -> ModelTurn:
        kwargs: dict[str, Any] = dict(
            model=self.model,
            max_tokens=self.max_tokens,
            system=self.system,
            tools=self.tools,
            messages=self.messages,
            output_config={"effort": self.effort},
        )
        if self.prompt_caching:
            kwargs["cache_control"] = {"type": "ephemeral"}
        if self.fallbacks != "off":
            # Server-side refusal fallback (beta). If the model declines, the API re-runs the
            # request on a fallback model inside the same call; response.model says who answered.
            resp = self.client.beta.messages.create(
                betas=["server-side-fallback-2026-07-01"], fallbacks=self.fallbacks, **kwargs)
        else:
            resp = self.client.messages.create(**kwargs)

        # Keep the full content (thinking / fallback blocks included) for the next request.
        self.messages.append({"role": "assistant", "content": resp.content})
        text = "".join(b.text for b in resp.content if b.type == "text")
        reasoning = "".join(getattr(b, "thinking", "") or "" for b in resp.content if b.type == "thinking")
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        u = resp.usage
        cache_read = getattr(u, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(u, "cache_creation_input_tokens", 0) or 0
        usage = Usage(
            # Anthropic's input_tokens excludes cached tokens; Sentry wants the total.
            input_tokens=(u.input_tokens or 0) + cache_read + cache_write,
            output_tokens=u.output_tokens or 0,
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_write,
        )
        stop = resp.stop_reason
        kind = {"tool_use": "tool_use", "end_turn": "final", "stop_sequence": "final",
                "refusal": "refusal", "max_tokens": "truncated", "pause_turn": "continue"}.get(stop, "final")
        if kind == "refusal" and getattr(resp, "stop_details", None):
            text = text or f"[refused: {resp.stop_details.category}] {resp.stop_details.explanation or ''}"
        return ModelTurn(kind, text, calls, usage, resp.model, resp.id, stop or "unknown", reasoning)

    def add_tool_results(self, results):
        self.messages.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call.id, "content": content, "is_error": is_error}
            for call, content, is_error in results
        ]})


# ---------------------------------------------------------------------------
# OpenAI (Chat Completions)
# ---------------------------------------------------------------------------
class OpenAIProvider(Provider):
    name = "openai"
    auto_instrumented = True  # Sentry's OpenAI integration wraps chat.completions.create

    def __init__(self, cfg: Config):
        if not cfg.openai_model:
            raise SystemExit("set OPENAI_MODEL (e.g. the model id you have access to)")
        import openai

        self.client = openai.OpenAI()  # reads OPENAI_API_KEY
        self.model = cfg.openai_model
        self.max_tokens = 16000
        self.request_params = {"max_tokens": self.max_tokens}
        self.messages: list[dict] = []

    def start(self, system, user_text, tools, prompt_caching):
        # OpenAI caches long prompt prefixes automatically; nothing to switch on.
        self.tools = [{"type": "function", "function": {
            "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}} for t in tools]
        self.messages = [{"role": "system", "content": system}, {"role": "user", "content": user_text}]

    def complete(self) -> ModelTurn:
        resp = self.client.chat.completions.create(
            model=self.model, messages=self.messages, tools=self.tools,
            max_completion_tokens=self.max_tokens)
        choice = resp.choices[0]
        msg = choice.message
        calls = []
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_unparseable_arguments": tc.function.arguments}
            calls.append(ToolCall(tc.id, tc.function.name, args))
        assistant: dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            assistant["tool_calls"] = [{"id": tc.id, "type": "function", "function": {
                "name": tc.function.name, "arguments": tc.function.arguments}} for tc in msg.tool_calls]
        self.messages.append(assistant)
        u = resp.usage
        cached = getattr(getattr(u, "prompt_tokens_details", None), "cached_tokens", 0) or 0
        reasoning = getattr(getattr(u, "completion_tokens_details", None), "reasoning_tokens", 0) or 0
        usage = Usage(input_tokens=u.prompt_tokens or 0, output_tokens=u.completion_tokens or 0,
                      cache_read_input_tokens=cached, reasoning_output_tokens=reasoning)
        fr = choice.finish_reason or "unknown"
        kind = {"tool_calls": "tool_use", "stop": "final", "length": "truncated",
                "content_filter": "refusal"}.get(fr, "final")
        if calls:
            kind = "tool_use"
        return ModelTurn(kind, msg.content or "", calls, usage, resp.model, resp.id, fr)

    def add_tool_results(self, results):
        for call, content, is_error in results:
            self.messages.append({"role": "tool", "tool_call_id": call.id,
                                  "content": ("ERROR: " + content) if is_error else content})


def make_provider(cfg: Config, scenario: str, profile: str) -> Provider:
    if cfg.provider == "fake":
        return FakeProvider(scenario, profile, cfg.fake_latency_scale)
    if cfg.provider == "anthropic":
        return AnthropicProvider(cfg)
    return OpenAIProvider(cfg)
