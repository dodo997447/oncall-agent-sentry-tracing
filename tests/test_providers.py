"""Offline checks of the Anthropic / OpenAI response parsing, with the HTTP call stubbed out.

No request leaves the machine: the SDK clients are built with a dummy key and
their create() methods are replaced before use.
"""
import os
import unittest
from types import SimpleNamespace as NS
from unittest import mock

from oncall_agent.config import Config
from oncall_agent.providers import AnthropicProvider, OpenAIProvider, ToolCall


def cfg(**kw):
    base = dict(provider="anthropic", anthropic_model="claude-opus-5-5", anthropic_effort="medium",
                anthropic_fallbacks="default", openai_model="test-model", sentry_dsn="", sentry_environment="t",
                sentry_local_capture="", record_content=True, llm_spans="manual",
                sandbox_latency_scale=0, fake_latency_scale=0)
    base.update(kw)
    return Config(**base)


TOOLS = [{"name": "get_metrics", "description": "d", "input_schema": {"type": "object", "properties": {}}}]


class AnthropicParsing(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "dummy-not-a-key"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def test_tool_use_turn_and_cache_accounting(self):
        p = AnthropicProvider(cfg())
        p.start("sys", "alert", TOOLS, prompt_caching=True)
        resp = NS(
            content=[NS(type="thinking", thinking=""), NS(type="text", text="checking"),
                     NS(type="tool_use", id="toolu_1", name="get_metrics", input={"host": "db-01"})],
            usage=NS(input_tokens=100, output_tokens=40, cache_read_input_tokens=900,
                     cache_creation_input_tokens=50),
            stop_reason="tool_use", model="claude-opus-5-5", id="msg_1", stop_details=None)
        with mock.patch.object(p.client.beta.messages, "create", return_value=resp) as create:
            turn = p.complete()
        kwargs = create.call_args.kwargs
        self.assertEqual(kwargs["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(kwargs["fallbacks"], "default")
        self.assertEqual(kwargs["cache_control"], {"type": "ephemeral"})
        self.assertEqual(kwargs["output_config"], {"effort": "medium"})
        self.assertEqual(turn.kind, "tool_use")
        self.assertEqual(turn.tool_calls[0].arguments, {"host": "db-01"})
        # Sentry convention: total input includes cache reads and writes.
        self.assertEqual(turn.usage.input_tokens, 1050)
        self.assertEqual(turn.usage.cache_read_input_tokens, 900)
        p.add_tool_results([(ToolCall("toolu_1", "get_metrics", {}), "timeout", True)])
        self.assertEqual(p.messages[-1]["content"][0]["is_error"], True)
        self.assertIs(p.messages[1]["content"], resp.content)  # full content echoed back unchanged

    def test_fallbacks_off_uses_plain_endpoint(self):
        p = AnthropicProvider(cfg(anthropic_fallbacks="off"))
        self.assertTrue(p.auto_instrumented)
        p.start("sys", "alert", TOOLS, prompt_caching=False)
        resp = NS(content=[NS(type="text", text="done")],
                  usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0),
                  stop_reason="end_turn", model="claude-opus-5-5", id="msg_2", stop_details=None)
        with mock.patch.object(p.client.messages, "create", return_value=resp) as create:
            turn = p.complete()
        self.assertNotIn("cache_control", create.call_args.kwargs)
        self.assertEqual((turn.kind, turn.text), ("final", "done"))


class OpenAIParsing(unittest.TestCase):
    def test_tool_calls_and_usage(self):
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "dummy-not-a-key"}):
            p = OpenAIProvider(cfg(provider="openai"))
        p.start("sys", "alert", TOOLS, prompt_caching=False)
        msg = NS(content=None, tool_calls=[NS(id="call_1", function=NS(name="get_metrics",
                                                                       arguments='{"host": "web-01"}'))])
        resp = NS(choices=[NS(message=msg, finish_reason="tool_calls")],
                  usage=NS(prompt_tokens=500, completion_tokens=20,
                           prompt_tokens_details=NS(cached_tokens=300),
                           completion_tokens_details=NS(reasoning_tokens=8)),
                  model="test-model-2026", id="chatcmpl-1")
        with mock.patch.object(p.client.chat.completions, "create", return_value=resp):
            turn = p.complete()
        self.assertEqual(turn.kind, "tool_use")
        self.assertEqual(turn.tool_calls[0].arguments, {"host": "web-01"})
        self.assertEqual((turn.usage.input_tokens, turn.usage.cache_read_input_tokens), (500, 300))
        self.assertEqual(turn.usage.reasoning_output_tokens, 8)


if __name__ == "__main__":
    unittest.main()
