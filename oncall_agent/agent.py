"""The triage agent loop."""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field

import sentry_sdk
import sentry_sdk.ai

from .config import SANDBOX_DIR, Config
from .profiles import Profile
from .providers import ModelTurn, Provider
from .telemetry import Tracer, output_message
from .tools import SPEC_BY_NAME, Toolset, tool_definitions


@dataclass
class ToolRecord:
    step: int
    name: str
    arguments: dict
    ok: bool
    error_type: str | None
    duration_ms: float
    result_chars: int
    raw_chars: int
    cache_hit: bool
    duplicate: bool


@dataclass
class RunResult:
    scenario: str
    profile: str
    provider: str
    model: str
    incident_id: str
    conversation_id: str
    final_text: str
    outcome: str  # completed | max_steps | refusal | truncated
    wall_ms: float = 0.0
    model_calls: int = 0
    model_ms: float = 0.0
    tool_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    tokens_estimated: bool = False
    tools: list[ToolRecord] = field(default_factory=list)

    @property
    def tool_errors(self) -> int:
        return sum(not t.ok for t in self.tools)

    @property
    def duplicate_calls(self) -> int:
        return sum(t.duplicate for t in self.tools)

    def to_json(self) -> dict:
        d = asdict(self)
        d.update(tool_calls=len(self.tools), tool_errors=self.tool_errors, duplicate_calls=self.duplicate_calls)
        return d


def load_alert(scenario: str) -> dict:
    return json.loads((SANDBOX_DIR / scenario / "alert.json").read_text())


def render_alert(alert: dict) -> str:
    return (f"ALERT {alert['incident_id']} [{alert['severity']}] fired at {alert['fired_at']}\n"
            f"{alert['title']}\n"
            f"Service: {alert['service']}\nHosts involved: {', '.join(alert['hosts'])}\n\n"
            "Find the root cause and recommend the fix.")


def run_triage(cfg: Config, scenario: str, profile: Profile, provider: Provider) -> RunResult:
    alert = load_alert(scenario)
    toolset = Toolset(scenario, profile, cfg.sandbox_latency_scale)
    tools = tool_definitions(profile)
    user_text = render_alert(alert)
    conversation_id = f"{alert['incident_id']}-{profile.name}-{uuid.uuid4().hex[:8]}"
    result = RunResult(scenario, profile.name, provider.name, provider.model, alert["incident_id"],
                       conversation_id, final_text="", outcome="completed")
    tracer = Tracer(cfg, profile.agent_name, provider.name, provider.model)

    # Provider-neutral transcript in Sentry's {role, parts} format, used for gen_ai.input.messages.
    transcript: list[dict] = [{"role": "user", "parts": [{"type": "text", "content": user_text}]}]

    t_start = time.perf_counter()
    sentry_sdk.new_trace()  # one trace per triage run, even when several run in one process
    sentry_sdk.ai.set_conversation_id(conversation_id)
    root_attrs = {"app.scenario": scenario, "app.agent.profile": profile.name,
                  "app.incident.id": alert["incident_id"], "app.provider": provider.name}
    with tracer.root(alert["incident_id"], root_attrs), \
            tracer.agent(profile.system_prompt, tools, user_text) as agent_span:
        provider.start(profile.system_prompt, user_text, tools, profile.prompt_caching)
        error_type = None
        for step in range(profile.max_steps):
            t0 = time.perf_counter()
            with tracer.chat(transcript, profile.system_prompt, tools, provider.request_params,
                             provider.auto_instrumented) as chat_span:
                turn: ModelTurn = provider.complete()
                tracer.finish_chat(chat_span, turn)
            result.model_ms += (time.perf_counter() - t0) * 1000
            result.model_calls += 1
            result.input_tokens += turn.usage.input_tokens
            result.output_tokens += turn.usage.output_tokens
            result.cache_read_input_tokens += turn.usage.cache_read_input_tokens
            result.tokens_estimated = result.tokens_estimated or turn.usage.estimated
            transcript.append(output_message(turn))

            if turn.kind == "continue":
                continue
            if turn.kind != "tool_use":
                result.final_text = turn.text
                if turn.kind in {"refusal", "truncated"}:
                    result.outcome = error_type = turn.kind
                break

            results = []
            tool_parts = []
            for call in turn.tool_calls:
                spec = SPEC_BY_NAME.get(call.name)
                t1 = time.perf_counter()
                with tracer.tool(call, spec.long_description if spec else "unknown tool") as tool_span:
                    outcome = toolset.call(call.name, call.arguments)
                    tracer.finish_tool(tool_span, outcome)
                dt = (time.perf_counter() - t1) * 1000
                result.tool_ms += dt
                result.tools.append(ToolRecord(step, call.name, call.arguments, outcome.ok, outcome.error_type,
                                               round(dt, 1), len(outcome.content), outcome.raw_chars,
                                               outcome.cache_hit, outcome.duplicate))
                results.append((call, outcome.content, not outcome.ok))
                tool_parts.append({"type": "tool_call_response", "id": call.id, "name": call.name,
                                   "content": outcome.content})
            provider.add_tool_results(results)
            transcript.append({"role": "tool", "parts": tool_parts})
        else:
            result.outcome = error_type = "max_steps"
            result.final_text = f"[stopped after {profile.max_steps} model calls without a final answer]"

        totals = {"input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                  "cache_read_input_tokens": result.cache_read_input_tokens}
        tracer.finish_agent(agent_span, result.final_text, totals, error_type)
    result.wall_ms = (time.perf_counter() - t_start) * 1000
    return result
