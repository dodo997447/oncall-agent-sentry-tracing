"""Two versions of the same agent.

v1 is the first, naive build. v2 is what we changed after reading the traces.
Every v2 change maps to something a trace showed (see ARTICLE-DRAFT.md).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Profile:
    name: str
    agent_name: str
    system_prompt: str
    max_steps: int
    # Tool-harness behaviour
    detailed_tool_descriptions: bool
    summarize_tool_output: bool  # aggregate logs instead of returning raw lines
    max_raw_lines: int  # hard cap on raw log lines returned by one call
    dedupe_tool_calls: bool  # serve identical calls (same name + args) from a per-run cache
    normalize_arguments: bool  # e.g. turn "https://shop.example.net/" into "shop.example.net"
    tool_timeout_s: float  # how long a tool may wait on a slow backend
    prompt_caching: bool  # Anthropic: top-level cache_control on the request


SYSTEM_V1 = """You are an SRE assistant. Investigate the alert using the tools available and \
write a short incident note with the root cause and the recommended fix."""

SYSTEM_V2 = """You are the first responder for an on-call rotation. You get one alert and a read-only \
toolbox over logs, metrics, certificates, disk usage and the change log.

Triage playbook:
1. Start with list_recent_changes for the hosts in the alert. Most incidents follow a change.
2. Prefer aggregated views. search_access_log and tail_error_log already summarise; do not page \
through raw logs.
3. Never repeat an identical tool call. If a tool fails, read the error message and either fix the \
arguments once or move on; do not retry the same arguments.
4. Stay on the request path named in the alert. Busy hosts outside that path are not evidence.
5. Stop as soon as you have two independent pieces of evidence for one root cause.

Final answer format (plain text, under 180 words):
ROOT CAUSE: <one sentence>
EVIDENCE: <2-4 bullets, each citing the tool that showed it>
FIX NOW: <the smallest safe action>
FOLLOW-UP: <one preventive action>"""


PROFILES = {
    "v1": Profile(
        name="v1",
        agent_name="oncall-triage@v1",
        system_prompt=SYSTEM_V1,
        max_steps=20,
        detailed_tool_descriptions=False,
        summarize_tool_output=False,
        max_raw_lines=2000,
        dedupe_tool_calls=False,
        normalize_arguments=False,
        tool_timeout_s=10.0,
        prompt_caching=False,
    ),
    "v2": Profile(
        name="v2",
        agent_name="oncall-triage@v2",
        system_prompt=SYSTEM_V2,
        max_steps=8,
        detailed_tool_descriptions=True,
        summarize_tool_output=True,
        max_raw_lines=40,
        dedupe_tool_calls=True,
        normalize_arguments=True,
        tool_timeout_s=1.0,
        prompt_caching=True,
    ),
}
