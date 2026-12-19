#!/usr/bin/env python3
"""Run the on-call triage agent against one or more sandbox scenarios.

Examples:
  python run.py --scenario s1-5xx-spike --profile v1
  python run.py --all --profile both
  LLM_PROVIDER=anthropic SENTRY_DSN=... python run.py --scenario s4-upstream-timeout --profile v2
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from oncall_agent import telemetry
from oncall_agent.agent import run_triage
from oncall_agent.config import RUNS_DIR, SANDBOX_DIR, Config
from oncall_agent.profiles import PROFILES
from oncall_agent.providers import make_provider


def scenarios() -> list[str]:
    return sorted(p.name for p in SANDBOX_DIR.iterdir() if (p / "alert.json").is_file())


def fmt_row(r) -> str:
    est = "~" if r.tokens_estimated else ""
    return (f"{r.scenario:<22} {r.profile:<3} {r.outcome:<10} "
            f"model_calls={r.model_calls:<2} tools={len(r.tools):<2} errors={r.tool_errors:<2} "
            f"dupes={r.duplicate_calls:<2} in_tok={est}{r.input_tokens:<7} out_tok={est}{r.output_tokens:<5} "
            f"wall={r.wall_ms / 1000:.2f}s (model {r.model_ms / 1000:.2f}s, tools {r.tool_ms / 1000:.2f}s)")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", choices=scenarios())
    ap.add_argument("--all", action="store_true", help="run every scenario")
    ap.add_argument("--profile", default="v1", choices=["v1", "v2", "both"])
    ap.add_argument("--quiet", action="store_true", help="only print the summary table")
    args = ap.parse_args(argv)
    if not args.all and not args.scenario:
        ap.error("pass --scenario NAME or --all")

    cfg = Config.from_env()
    mode = telemetry.init_sentry(cfg)
    print(f"provider={cfg.provider}  sentry={mode}"
          + ("  (real model NOT used: scripted offline fake)" if cfg.provider == "fake" else ""))

    todo = scenarios() if args.all else [args.scenario]
    profiles = ["v1", "v2"] if args.profile == "both" else [args.profile]
    RUNS_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    rows = []
    for sc in todo:
        for pn in profiles:
            provider = make_provider(cfg, sc, pn)
            r = run_triage(cfg, sc, PROFILES[pn], provider)
            rows.append(r)
            out = RUNS_DIR / f"{stamp}-{sc}-{pn}-{cfg.provider}.json"
            out.write_text(json.dumps(r.to_json(), indent=2, ensure_ascii=False))
            if not args.quiet:
                print(f"\n=== {sc} / {pn} / conversation {r.conversation_id} ===")
                for t in r.tools:
                    flag = "ok " if t.ok else "ERR"
                    extra = (" cache-hit" if t.cache_hit else "") + (" DUPLICATE" if t.duplicate else "")
                    print(f"  step {t.step:<2} {flag} {t.name}({json.dumps(t.arguments)}) "
                          f"{t.duration_ms:.0f}ms result={t.result_chars}ch raw={t.raw_chars}ch"
                          f"{' ' + t.error_type if t.error_type else ''}{extra}")
                print("  --- final answer ---")
                print("  " + r.final_text.replace("\n", "\n  "))
    telemetry.flush()
    print("\nSUMMARY" + ("  (token counts prefixed ~ are chars/4 estimates)" if cfg.provider == "fake" else ""))
    for r in rows:
        print(fmt_row(r))
    print(f"\nrun records: {RUNS_DIR}/{stamp}-*.json")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
