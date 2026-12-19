#!/usr/bin/env python3
"""Inspect spans captured with SENTRY_LOCAL_CAPTURE (no Sentry account needed).

Prints, per trace, the span tree with op, duration, status and the gen_ai
attributes that drive Sentry's AI Agents views, then checks the spans against
the required attributes from Sentry's manual-instrumentation spec.

  python scripts/inspect_capture.py tmp/capture.jsonl
"""
from __future__ import annotations

import json
import sys
from collections import defaultdict

REQUIRED = {
    "gen_ai.invoke_agent": ["gen_ai.operation.name", "gen_ai.agent.name"],
    "gen_ai.chat": ["gen_ai.operation.name", "gen_ai.provider.name", "gen_ai.request.model",
                    "gen_ai.response.model", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens"],
    "gen_ai.execute_tool": ["gen_ai.operation.name", "gen_ai.tool.name", "gen_ai.agent.name"],
}
SHOW = ["gen_ai.agent.name", "gen_ai.tool.name", "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
        "gen_ai.usage.cache_read.input_tokens", "error.type", "app.tool.cache_hit", "app.tool.duplicate_call",
        "app.tool.result_chars"]


def attrs_of(span: dict) -> dict:
    return {k: v.get("value") if isinstance(v, dict) else v for k, v in span.get("attributes", {}).items()}


def main(path: str) -> int:
    spans = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            if rec["type"] == "span":
                spans.extend(rec["payload"].get("items", []))
    if not spans:
        print("no spans captured")
        return 1
    by_trace = defaultdict(list)
    for s in spans:
        by_trace[s["trace_id"]].append(s)
    problems = 0
    for trace_id, items in by_trace.items():
        children = defaultdict(list)
        ids = {s["span_id"] for s in items}
        roots = []
        for s in items:
            (children[s["parent_span_id"]] if s.get("parent_span_id") in ids else roots).append(s)

        def walk(s, depth):
            nonlocal problems
            a = attrs_of(s)
            op = a.get("sentry.op", "?")
            dur = (s["end_timestamp"] - s["start_timestamp"]) * 1000
            keys = [k for k in SHOW if k in a and (k != "gen_ai.agent.name" or op == "gen_ai.invoke_agent")]
            shown = " ".join(f"{k.replace('gen_ai.usage.', '')}={a[k]}" for k in keys)
            print(f"{'  ' * depth}{s['name']:<40} {op:<20} {dur:8.1f}ms {s.get('status', ''):<5} {shown}")
            missing = [k for k in REQUIRED.get(op, []) if k not in a]
            if missing:
                problems += 1
                print(f"{'  ' * depth}  !! missing required attributes: {missing}")
            for c in sorted(children[s["span_id"]], key=lambda x: x["start_timestamp"]):
                walk(c, depth + 1)

        print(f"\ntrace {trace_id}  conversation={attrs_of(items[0]).get('gen_ai.conversation.id')}")
        for r in sorted(roots, key=lambda x: x["start_timestamp"]):
            walk(r, 1)
    ops = defaultdict(int)
    for s in spans:
        ops[attrs_of(s).get("sentry.op")] += 1
    print(f"\n{len(spans)} spans in {len(by_trace)} traces; by op: {dict(ops)}; spec problems: {problems}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "tmp/capture.jsonl"))
