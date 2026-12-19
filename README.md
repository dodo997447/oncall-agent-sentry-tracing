# On-call triage agent, traced with Sentry Agent Tracing

A small Python agent that gets one production alert ("5xx ratio is 19%", "disk /var at 93%",
"certificate expires in 5 days", "504s on the edge"), investigates it with read-only tools over
logs, metrics, certificates, disk usage and the change log, and writes an incident note with the
root cause and a fix.

The point of the project is not the agent. It is what Sentry's AI Agents views show about the agent:
which tool calls were wasted, where tokens went, which tool failed and was retried, and which step
was slow. There are two versions of the same agent:

* `v1`: the first, naive build.
* `v2`: the same agent after the fixes the traces pointed to.

All incident data is invented and lives in `sandbox/`. Only reserved names are used
(`example.com`, `example.net`, `192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`, hosts such as
`web-01` and `edge-02`).

## Quick start (no API key, no Sentry account)

```bash
python3 -m venv .venv            # if ensurepip is missing: python3 -m venv --without-pip .venv
. .venv/bin/activate             #   then: python3 -m pip --python .venv/bin/python install pip
pip install -r requirements.txt

# Scripted offline model, Sentry SDK running with a local capture file instead of a DSN
LLM_PROVIDER=fake SENTRY_LOCAL_CAPTURE=tmp/capture.jsonl python run.py --all --profile both

# See the spans exactly as the SDK would send them, checked against Sentry's required attributes
python scripts/inspect_capture.py tmp/capture.jsonl

# Unit tests (tool harness + provider response parsing, all offline)
python -m unittest tests/test_tools.py tests/test_providers.py -v
```

`LLM_PROVIDER=fake` replays a scripted transcript per scenario and version (`fake_scripts/`). It does
not read tool results and it is not evidence of how a real model behaves: it exists so the loop, the
tools and every instrumentation code path can run without keys. Its token counts are estimates
(`ceil(chars / 4)` over what a real request would contain) and are marked `~` in the output and
`app.usage.estimated=true` on the spans.

## Real runs

```bash
export SENTRY_DSN=...            # from your Sentry project
# Claude (default model claude-opus-5-5); credentials: `ant auth login` or ANTHROPIC_API_KEY
LLM_PROVIDER=anthropic python run.py --all --profile both
# or OpenAI (Chat Completions); credentials: OPENAI_API_KEY
LLM_PROVIDER=openai OPENAI_MODEL=<model id you have access to> python run.py --all --profile both
```

Cost note: v1 is deliberately wasteful. In the offline estimate one v1 pass over all four scenarios
puts roughly 420k tokens into the model, almost all of it raw logs (s1 and s2). Run v1 on a cheap
model first, or run single scenarios.

## Real-run results (claude-opus-5-5, 2026-12-20)

The 420k figure above and the "What v1 does wrong (by design)" column below describe the scripted
offline model (`fake_scripts/`), not a real model. With `claude-opus-5-5` (effort `medium`, one run
per scenario and version; s4 rerun after the timestamp fix noted below) the numbers were:

| Scenario | Version | Model calls | Tool calls | Tool errors | Input tokens | Output tokens | Duration |
|---|---|---|---|---|---|---|---|
| s1 | v1 | 3 | 6 | 2 | 47,375 | 1,599 | 16.4 s |
| s1 | v2 | 3 | 4 | 0 | 9,360 | 778 | 7.9 s |
| s2 | v1 | 3 | 4 | 1 | 6,162 | 1,456 | 14.3 s |
| s2 | v2 | 2 | 2 | 0 | 4,174 | 684 | 6.9 s |
| s3 | v1 | 2 | 3 | 0 | 4,068 | 1,141 | 10.9 s |
| s3 | v2 | 3 | 4 | 0 | 8,349 | 838 | 8.2 s |
| s4 | v1 | 3 | 6 | 1 | 51,057 | 1,557 | 18.7 s |
| s4 | v2 | 2 | 2 | 0 | 5,385 | 776 | 8.7 s |

Input tokens include cache reads and writes. v1 total: 108,662 input tokens (not ~420k). Both
versions found the expected root cause in all four scenarios.

Differences from the scripted v1:

* The real model filtered the access log (`status_min=500`) instead of reading it whole, and never
  opened the access log in s2.
* It passed a bare hostname to `check_certificate` in s3 (no `InvalidArguments`).
* No identical repeated tool calls in any run, so the v2 dedupe cache never triggered.
* It called the dead db-01 exporter once in s4 v1 (2.5 s, `ToolUnavailable`) and did not retry; v2
  never called db-01, so the 1 s timeout was not exercised.
* v1's tool errors came from hosts named in an alert that have no data in the scenario (web-02 in
  s1, edge-01 in s2), not from bad arguments.
* s3 v2 used more input tokens than s3 v1 (8,349 vs 4,068).

Scenario data fix (2026-12-20): in s4 the change log put CHG-411 at 09:28 while the 504s start at
09:00:05; both real-model versions flagged the mismatch. CHG-411 now happens at 08:58, and the
edge-02 metrics snapshot is captured at 09:10 so its 5-minute 504 series (0, 0, 0.11, 0.12, 0.12)
covers 08:50-09:10 and turns non-zero after the change. Regenerate with
`python sandbox/generate_sandbox.py`; no other scenario file changes.

The run records behind these numbers are in `results/` (one JSON per run, plus `real-cost-ledger.json`;
files named `-real-rerun` are the s4 runs after the timestamp fix, `-real-pathcheck` is a pipeline check).

## Environment variables

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `fake` | `fake`, `anthropic` or `openai` |
| `ANTHROPIC_MODEL` | `claude-opus-5-5` | Claude model id |
| `ANTHROPIC_EFFORT` | `medium` | `output_config.effort` (`low` ... `max`) |
| `ANTHROPIC_FALLBACKS` | `default` | server-side refusal fallback (beta `server-side-fallback-2026-07-01`); `off` uses the plain endpoint |
| `OPENAI_MODEL` | (required for openai) | OpenAI model id |
| `SENTRY_DSN` | empty | when set, spans go to Sentry |
| `SENTRY_ENVIRONMENT` | `demo` | Sentry environment |
| `SENTRY_LOCAL_CAPTURE` | empty | when set and no DSN: real SDK, spans written to this JSONL file, nothing sent |
| `SENTRY_RECORD_CONTENT` | `1` | put prompts, tool arguments and results on spans (`0` = token counts and timings only) |
| `SENTRY_MAX_CONTENT_CHARS` | `8000` | per-message-part cap for content copied onto spans |
| `SENTRY_LLM_SPANS` | `manual` | `auto` lets the SDK's Anthropic/OpenAI integration create the chat spans where it can |
| `SANDBOX_LATENCY_SCALE` | `1.0` | scales the simulated latency of slow tools |
| `FAKE_MODEL_LATENCY_SCALE` | `1.0` | scales the fake model's simulated latency |

With neither `SENTRY_DSN` nor `SENTRY_LOCAL_CAPTURE` the SDK is not initialised and every span is a
no-op; the agent runs the same way.

## Architecture

```
run.py                      CLI: pick scenarios and versions, print the run summary, save runs/*.json
oncall_agent/
  agent.py                  the loop: model call -> tool calls -> model call ... -> final note
  providers.py              FakeProvider | AnthropicProvider | OpenAIProvider -> neutral ModelTurn
  tools.py                  6 read-only tools over sandbox/scenarios/<id>/ (+ dedupe cache, caps, arg checks)
  profiles.py               v1 vs v2: system prompt, tool descriptions, harness switches
  telemetry.py              Sentry init (DSN | local capture | off) and the gen_ai span helpers
sandbox/
  generate_sandbox.py       deterministic generator for all fake data
  scenarios/<id>/           alert.json, changes.json, certs.json, hosts/<host>/{access.log,error.log,metrics.json,disk.json}
                            expected.json is the answer key; no tool reads it
fake_scripts/<id>.<v>.json  scripted model turns for LLM_PROVIDER=fake
scripts/inspect_capture.py  prints captured span trees and checks required gen_ai attributes
tests/                      offline unit tests
```

One run produces one trace:

```
triage INC-1045                         sentry.op=function
└── invoke_agent oncall-triage@v1       sentry.op=gen_ai.invoke_agent   tokens summed over the run
    ├── chat claude-opus-5-5            sentry.op=gen_ai.chat           tokens, model, finish reason
    ├── execute_tool get_metrics        sentry.op=gen_ai.execute_tool   args, result, error.type
    ├── chat claude-opus-5-5
    └── ...
```

Every run sets `gen_ai.conversation.id` (`<incident>-<version>-<nonce>`) so it shows up in
Conversations. Custom attributes `app.tool.duplicate_call`, `app.tool.cache_hit`,
`app.tool.raw_chars` and `app.tool.result_chars` make wasted calls and oversized tool output
searchable in Trace Explorer.

### Why manual instrumentation

Sentry auto-instruments the Anthropic and OpenAI SDKs, but:

1. The Anthropic integration in `sentry-sdk` 3.1.0 wraps `client.messages.create`, not
   `client.beta.messages.create`. The refusal fallback is a beta parameter, so those calls would not
   be traced at all.
2. The offline fake model has no integration.
3. Manual spans let every chat and tool span carry `gen_ai.agent.name` (`oncall-triage@v1` /
   `@v2`), which is what the AI Agents dashboard groups by.

To avoid recording the same model call twice, the manual mode passes the Anthropic and OpenAI
integrations to `disabled_integrations`. `SENTRY_LLM_SPANS=auto` switches back to the SDK
integrations for providers they cover (OpenAI; Anthropic with `ANTHROPIC_FALLBACKS=off`).

Token accounting follows Sentry's convention: `gen_ai.usage.input_tokens` includes cache reads and
writes (Anthropic reports uncached input separately, so the agent adds them back), and cache /
reasoning counts are recorded as subsets. Cost is derived by Sentry from the model id and these
totals; the agent does not set cost attributes.

## The scenarios

| id | Alert | Root cause | What v1 does wrong (by design) |
|---|---|---|---|
| `s1-5xx-spike` | 5xx 19% on web-01 | deploy changed upstream port 8080 -> 8081 | reads the whole access log |
| `s2-disk-full` | /var 93% on edge-02 | debug logging left on, compression off | dumps 900 irrelevant access-log lines, then the raw error log |
| `s3-cert-expiry` | cert expires in 5 days | WAF rule blocks `/.well-known/acme-challenge/` | passes the URL from the alert as a hostname, retries the same failing call |
| `s4-upstream-timeout` | 504s on edge-02 | `proxy_read_timeout` cut to 5s; export endpoint needs 6-7s | chases a CPU red herring, waits on and retries a dead metrics exporter |

## v1 -> v2 changes

| Trace symptom | Change in v2 |
|---|---|
| a single tool result of 120-170k characters; input tokens grow with every later chat span | log tools return aggregates (status counts, top paths, collapsed error templates) and a few samples |
| identical `execute_tool` spans with the same arguments | per-run dedupe cache; a repeated failed call returns "already failed, not retried" |
| `check_certificate` errors with `error.type=InvalidArguments` three times in a row | argument normalisation (URL -> hostname) and error messages that say what to pass |
| one `get_metrics` span of 2.5s ending in error, twice | 1s tool timeout and fail-fast |
| detours before the change log is read | playbook system prompt: change log first, stay on the request path, stop at two pieces of evidence |
| long tail of model calls | `max_steps` 20 -> 8; Anthropic prompt caching on |
