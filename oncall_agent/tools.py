"""Read-only tools over the fake incident data in sandbox/scenarios/<scenario>/.

Tools never touch anything outside that directory. Host names are validated
against the files that exist; no caller-supplied path is ever joined directly.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import SANDBOX_DIR
from .profiles import Profile

HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")
ACCESS_RE = re.compile(
    r'^(?P<ip>\S+) - - \[(?P<ts>[^\]]+)\] "(?P<method>\S+) (?P<path>\S+) [^"]+" (?P<status>\d{3}) (?P<size>\d+) '
    r'"[^"]*" "[^"]*" rt=(?P<rt>[\d.]+) upstream=(?P<upstream>\S+) urt=(?P<urt>\S+) host=(?P<host>\S+)$'
)


class ToolError(Exception):
    """A tool failed in a way the model should see (returned as an error tool_result)."""


class ToolTimeout(ToolError):
    pass


class ToolUnavailable(ToolError):
    pass


class InvalidArguments(ToolError):
    pass


@dataclass
class ToolOutcome:
    ok: bool
    content: str
    error_type: str | None = None
    cache_hit: bool = False
    duplicate: bool = False
    truncated: bool = False
    raw_chars: int = 0  # size before summarising / truncating


@dataclass
class ToolSpec:
    name: str
    short_description: str
    long_description: str
    input_schema: dict


TOOL_SPECS: list[ToolSpec] = [
    ToolSpec(
        "list_recent_changes",
        "List recent changes.",
        "List deploys and config changes from the change log, newest first. Check this first: most "
        "incidents follow a change. Optionally filter by host.",
        {"type": "object", "properties": {
            "host": {"type": "string", "description": "Host name such as web-01. Omit for all hosts."},
            "since_hours": {"type": "integer", "description": "Look-back window in hours (default 72)."},
        }, "required": [], "additionalProperties": False},
    ),
    ToolSpec(
        "search_access_log",
        "Search the nginx access log of a host.",
        "Search a host's nginx access log. Returns an aggregate (counts by status, top paths, top upstreams, "
        "slowest requests) plus a few sample lines, not the whole log. Filter with status_min (e.g. 500) "
        "and path_prefix (e.g. /api).",
        {"type": "object", "properties": {
            "host": {"type": "string", "description": "Host name such as edge-02."},
            "status_min": {"type": "integer", "description": "Only lines with status >= this value."},
            "path_prefix": {"type": "string", "description": "Only lines whose path starts with this."},
        }, "required": ["host"], "additionalProperties": False},
    ),
    ToolSpec(
        "tail_error_log",
        "Read the end of the nginx error log of a host.",
        "Read the end of a host's nginx error log. Repeated messages are collapsed into one line with a "
        "count, so a small 'lines' value is enough. Use 'contains' to filter.",
        {"type": "object", "properties": {
            "host": {"type": "string", "description": "Host name such as web-01."},
            "lines": {"type": "integer", "description": "How many lines from the end (default 100)."},
            "contains": {"type": "string", "description": "Only lines containing this text."},
        }, "required": ["host"], "additionalProperties": False},
    ),
    ToolSpec(
        "get_metrics",
        "Get a metrics snapshot for a host.",
        "Get the latest metrics snapshot (gauges and 5-minute series) for one host. Some exporters are slow "
        "or down; the call then fails fast with a clear error instead of hanging.",
        {"type": "object", "properties": {
            "host": {"type": "string", "description": "Host name such as db-01."},
        }, "required": ["host"], "additionalProperties": False},
    ),
    ToolSpec(
        "check_certificate",
        "Check a TLS certificate.",
        "Check the TLS certificate for a bare hostname (e.g. shop.example.net, not a URL): expiry, issuer, "
        "SANs and the result of the last renewal attempt.",
        {"type": "object", "properties": {
            "domain": {"type": "string", "description": "Bare hostname, e.g. shop.example.net"},
        }, "required": ["domain"], "additionalProperties": False},
    ),
    ToolSpec(
        "get_disk_usage",
        "Get disk usage for a host.",
        "Get filesystem usage and the largest directories/files for one host.",
        {"type": "object", "properties": {
            "host": {"type": "string", "description": "Host name such as edge-02."},
        }, "required": ["host"], "additionalProperties": False},
    ),
]

SPEC_BY_NAME = {s.name: s for s in TOOL_SPECS}


def tool_definitions(profile: Profile) -> list[dict]:
    """Provider-neutral tool definitions (name, description, JSON schema)."""
    return [
        {"name": s.name,
         "description": s.long_description if profile.detailed_tool_descriptions else s.short_description,
         "input_schema": s.input_schema}
        for s in TOOL_SPECS
    ]


@dataclass
class Toolset:
    scenario: str
    profile: Profile
    latency_scale: float = 1.0
    _cache: dict[str, ToolOutcome] = field(default_factory=dict)
    _seen: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        self.root = (SANDBOX_DIR / self.scenario).resolve()
        if not self.root.is_dir() or SANDBOX_DIR.resolve() not in self.root.parents:
            raise SystemExit(f"unknown scenario {self.scenario!r}")
        self._impl: dict[str, Callable[..., str]] = {
            "list_recent_changes": self.list_recent_changes,
            "search_access_log": self.search_access_log,
            "tail_error_log": self.tail_error_log,
            "get_metrics": self.get_metrics,
            "check_certificate": self.check_certificate,
            "get_disk_usage": self.get_disk_usage,
        }

    # ------------------------------------------------------------------ dispatch
    def call(self, name: str, arguments: dict[str, Any]) -> ToolOutcome:
        key = name + json.dumps(arguments, sort_keys=True)
        duplicate = key in self._seen
        self._seen.add(key)
        if duplicate and self.profile.dedupe_tool_calls and key in self._cache:
            cached = self._cache[key]
            note = ("[cached: identical call already made in this run; result repeated without re-running]\n"
                    if cached.ok else
                    "[cached: identical call already FAILED in this run; not retried. Change the arguments or move on]\n")
            return ToolOutcome(cached.ok, note + cached.content, cached.error_type, cache_hit=True,
                               duplicate=True, truncated=cached.truncated, raw_chars=cached.raw_chars)
        fn = self._impl.get(name)
        if fn is None:
            outcome = ToolOutcome(False, f"unknown tool {name!r}", "UnknownTool", duplicate=duplicate)
        else:
            try:
                content, raw_chars, truncated = fn(**arguments)
                outcome = ToolOutcome(True, content, duplicate=duplicate, truncated=truncated, raw_chars=raw_chars)
            except TypeError as exc:  # wrong / missing arguments
                outcome = ToolOutcome(False, f"bad arguments: {exc}", "InvalidArguments", duplicate=duplicate)
            except ToolError as exc:
                outcome = ToolOutcome(False, str(exc), type(exc).__name__, duplicate=duplicate)
        self._cache[key] = outcome
        return outcome

    # ------------------------------------------------------------------ helpers
    def _known_hosts(self) -> list[str]:
        hosts_dir = self.root / "hosts"
        return sorted(p.name for p in hosts_dir.iterdir() if p.is_dir()) if hosts_dir.is_dir() else []

    def _host_file(self, host: str, filename: str) -> Path:
        host = (host or "").strip().lower() if self.profile.normalize_arguments else host
        if not HOST_RE.match(host or "") or host not in self._known_hosts():
            if self.profile.normalize_arguments:
                raise InvalidArguments(f"unknown host {host!r}. Known hosts in this incident: "
                                       f"{', '.join(self._known_hosts())}")
            raise InvalidArguments(f"FileNotFoundError: {host}")
        path = self.root / "hosts" / host / filename
        if not path.is_file():
            if self.profile.normalize_arguments:
                raise ToolUnavailable(f"{host} has no {filename} in this incident")
            raise ToolUnavailable(f"FileNotFoundError: {host}/{filename}")
        return path

    def _sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds * self.latency_scale)

    def _cap(self, lines: list[str]) -> tuple[str, int, bool]:
        raw = "\n".join(lines)
        if len(lines) > self.profile.max_raw_lines:
            kept = lines[-self.profile.max_raw_lines:]
            return (f"[{len(lines) - len(kept)} older lines omitted]\n" + "\n".join(kept)), len(raw), True
        return raw, len(raw), False

    # ------------------------------------------------------------------ tools
    def list_recent_changes(self, host: str | None = None, since_hours: int = 72) -> tuple[str, int, bool]:
        changes = json.loads((self.root / "changes.json").read_text())
        if host:
            changes = [c for c in changes if c["host"] == host.strip().lower()]
        changes = sorted(changes, key=lambda c: c["at"], reverse=True)
        text = json.dumps({"since_hours": since_hours, "changes": changes}, indent=1)
        return text, len(text), False

    def search_access_log(self, host: str, status_min: int | None = None,
                          path_prefix: str | None = None) -> tuple[str, int, bool]:
        lines = self._host_file(host, "access.log").read_text().splitlines()
        matched = []
        for line in lines:
            m = ACCESS_RE.match(line)
            if not m:
                continue
            if status_min is not None and int(m["status"]) < int(status_min):
                continue
            if path_prefix and not m["path"].startswith(path_prefix):
                continue
            matched.append((line, m))
        if not self.profile.summarize_tool_output:
            return self._cap([ln for ln, _ in matched])
        raw_chars = sum(len(ln) + 1 for ln, _ in matched)
        by_status = Counter(m["status"] for _, m in matched)
        by_path = Counter(m["path"].split("?")[0] for _, m in matched)
        by_upstream = Counter(m["upstream"] for _, m in matched)
        by_minute_5xx = Counter(m["ts"][12:17] for _, m in matched if m["status"].startswith("5"))
        slowest = sorted(matched, key=lambda x: float(x[1]["rt"]), reverse=True)[:3]
        summary = {
            "host": host, "lines_scanned": len(lines), "lines_matched": len(matched),
            "first_ts": matched[0][1]["ts"] if matched else None,
            "last_ts": matched[-1][1]["ts"] if matched else None,
            "by_status": dict(by_status.most_common()),
            "top_paths": dict(by_path.most_common(8)),
            "top_upstreams": dict(by_upstream.most_common(5)),
            "5xx_by_minute_first_10": dict(sorted(by_minute_5xx.items())[:10]),
            "slowest_requests": [ln for ln, _ in slowest],
            "sample_lines": [ln for ln, _ in matched[-5:]],
        }
        return json.dumps(summary, indent=1), raw_chars, True

    def tail_error_log(self, host: str, lines: int = 100, contains: str | None = None) -> tuple[str, int, bool]:
        all_lines = self._host_file(host, "error.log").read_text().splitlines()
        if contains:
            all_lines = [ln for ln in all_lines if contains in ln]
        tail = all_lines[-max(1, int(lines)):]
        if not self.profile.summarize_tool_output:
            return self._cap(tail)
        raw_chars = sum(len(ln) + 1 for ln in tail)
        # Collapse repeats: strip timestamp, connection id, client IP, request path so similar lines group.
        def template(line: str) -> str:
            t = re.sub(r"^\S+ \S+ ", "", line)
            t = re.sub(r"\*\d+", "*N", t)
            t = re.sub(r"client: \S+", "client: X", t)
            t = re.sub(r'request: "[^"]*"', 'request: "..."', t)
            t = re.sub(r'upstream: "([^"/]*//[^/"]+)[^"]*"', r'upstream: "\1/..."', t)
            t = re.sub(r"acme-challenge/\S+", "acme-challenge/TOKEN", t)
            return t
        groups: dict[str, list[str]] = {}
        for ln in tail:
            groups.setdefault(template(ln), []).append(ln)
        out = [f"{len(v)}x  last={v[-1][:19]}  example: {v[-1]}" for v in
               sorted(groups.values(), key=len, reverse=True)]
        text, _, truncated = self._cap(out)
        return f"{len(tail)} lines, {len(groups)} distinct messages\n" + text, raw_chars, True

    def get_metrics(self, host: str) -> tuple[str, int, bool]:
        data = json.loads(self._host_file(host, "metrics.json").read_text())
        latency = float(data.get("simulated_latency_s", 0.0))
        if latency > self.profile.tool_timeout_s:
            self._sleep(self.profile.tool_timeout_s)
            raise ToolTimeout(f"metrics exporter on {host} did not answer within {self.profile.tool_timeout_s:.1f}s")
        self._sleep(latency)
        if data.get("unavailable"):
            raise ToolUnavailable(data.get("unavailable_reason", f"metrics for {host} unavailable"))
        data.pop("simulated_latency_s", None)
        text = json.dumps(data, indent=1)
        return text, len(text), False

    def check_certificate(self, domain: str) -> tuple[str, int, bool]:
        original = domain
        if self.profile.normalize_arguments:
            domain = re.sub(r"^[a-z]+://", "", domain.strip().lower()).split("/")[0].split(":")[0]
        if not DOMAIN_RE.match(domain or ""):
            if self.profile.normalize_arguments:
                raise InvalidArguments(f"{original!r} is not a hostname. Pass a bare hostname such as "
                                       f"'shop.example.net' (no scheme, path or port).")
            raise InvalidArguments(f"ValueError: invalid domain {original!r}")
        certs = {c["domain"]: c for c in json.loads((self.root / "certs.json").read_text())}
        cert = certs.get(domain)
        if cert is None:
            raise ToolUnavailable(f"no certificate found for {domain}. Known: {', '.join(sorted(certs))}")
        text = json.dumps(cert, indent=1)
        if domain != original:
            text = f"[normalised {original!r} -> {domain!r}]\n" + text
        return text, len(text), False

    def get_disk_usage(self, host: str) -> tuple[str, int, bool]:
        text = self._host_file(host, "disk.json").read_text()
        return text, len(text), False
