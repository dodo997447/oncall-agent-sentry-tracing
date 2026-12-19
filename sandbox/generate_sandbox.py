"""Deterministically (re)generate the fake incident data under sandbox/scenarios/.

Everything here is invented. Only reserved names are used:
  * domains: example.com / example.net (RFC 2606)
  * IPs: 192.0.2.0/24, 198.51.100.0/24, 203.0.113.0/24 (RFC 5737)
  * hosts: generic names such as web-01, edge-02, db-01

Run:  python sandbox/generate_sandbox.py
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "scenarios"
UTC = timezone.utc

CLIENT_IPS = [f"203.0.113.{i}" for i in range(10, 60)] + [f"198.51.100.{i}" for i in range(100, 120)]
UA = "Mozilla/5.0 (X11; Linux x86_64) DemoBrowser/1.0"


def ts_access(dt: datetime) -> str:
    return dt.strftime("%d/%b/%Y:%H:%M:%S +0000")


def ts_error(dt: datetime) -> str:
    return dt.strftime("%Y/%m/%d %H:%M:%S")


def access_line(dt, ip, method, path, status, size, rt, host, upstream="192.0.2.21:8080", urt=None):
    urt_s = "-" if urt is None else f"{urt:.3f}"
    up = "-" if upstream is None else upstream
    return (f'{ip} - - [{ts_access(dt)}] "{method} {path} HTTP/1.1" {status} {size} "-" "{UA}" '
            f'rt={rt:.3f} upstream={up} urt={urt_s} host={host}')


def write(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, (dict, list)):
        path.write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
    else:
        path.write_text(content, encoding="utf-8")


def write_alert(d: Path, alert: dict) -> None:
    """alert.json is what the agent sees; expected.json is the answer key (never exposed to tools)."""
    expected = {"incident_id": alert["incident_id"], "root_cause": alert.pop("expected_root_cause")}
    write(d / "alert.json", alert)
    write(d / "expected.json", expected)


# ---------------------------------------------------------------------------
# s1: 5xx spike after a config deploy (baseline, "easy" scenario)
# ---------------------------------------------------------------------------
def scenario_s1(rng: random.Random) -> None:
    d = ROOT / "s1-5xx-spike"
    host = "web-01"
    vhost = "www.example.com"
    start = datetime(2026, 12, 14, 13, 50, tzinfo=UTC)
    deploy = datetime(2026, 12, 14, 14, 1, 40, tzinfo=UTC)
    paths = ["/", "/products", "/products/42", "/api/cart", "/api/cart/items", "/api/session", "/static/app.js", "/static/site.css"]
    acc, err = [], []
    t = start
    while t < datetime(2026, 12, 14, 14, 16, tzinfo=UTC):
        t += timedelta(seconds=rng.randint(1, 4))
        p = rng.choice(paths)
        ip = rng.choice(CLIENT_IPS)
        if p.startswith("/static"):
            acc.append(access_line(t, ip, "GET", p, 200, rng.randint(2000, 90000), 0.001, vhost, upstream=None))
            continue
        if t >= deploy and p.startswith("/api"):
            acc.append(access_line(t, ip, rng.choice(["GET", "POST"]), p, 502, 157, 0.002, vhost, upstream="192.0.2.21:8081"))
            err.append(f'{ts_error(t)} [error] 2211#2211: *{rng.randint(10000, 99999)} connect() failed (111: Connection refused) '
                       f'while connecting to upstream, client: {ip}, server: {vhost}, request: "GET {p} HTTP/1.1", '
                       f'upstream: "http://192.0.2.21:8081{p}", host: "{vhost}"')
        else:
            urt = rng.uniform(0.02, 0.18)
            acc.append(access_line(t, ip, "GET", p, 200, rng.randint(800, 12000), urt + 0.001, vhost, urt=urt))
    write(d / "hosts" / host / "access.log", "\n".join(acc) + "\n")
    write(d / "hosts" / host / "error.log", "\n".join(
        [f"{ts_error(start)} [notice] 2211#2211: signal process started",
         f"{ts_error(deploy)} [notice] 2211#2211: signal 1 (SIGHUP) received from 4410, reconfiguring"] + err) + "\n")
    write(d / "hosts" / host / "metrics.json", {
        "host": host, "captured_at": "2026-12-14T14:15:00Z", "simulated_latency_s": 0.05,
        "gauges": {"cpu_percent": 23.5, "load1": 0.8, "mem_used_percent": 61.0,
                   "app_listen_ports": [8080], "nginx_active_connections": 140},
        "series_5m": {"http_5xx_ratio": [0.002, 0.001, 0.003, 0.21, 0.19],
                      "upstream_connect_errors": [0, 0, 1, 388, 402],
                      "requests_per_s": [41, 43, 42, 40, 44]},
    })
    write(d / "hosts" / host / "disk.json", {"host": host, "filesystems": [
        {"mount": "/", "size_gb": 40, "used_percent": 47}, {"mount": "/var", "size_gb": 60, "used_percent": 38}],
        "top_dirs": [{"path": "/var/log/nginx", "size_gb": 3.1}, {"path": "/var/lib/app", "size_gb": 9.4}]})
    write(d / "changes.json", [
        {"id": "CHG-405", "at": "2026-12-12T09:12:00Z", "host": "web-02", "author": "deploy-bot",
         "summary": "app release 3.18.0 (web-02 canary)"},
        {"id": "CHG-412", "at": "2026-12-14T14:01:35Z", "host": "web-01", "author": "deploy-bot",
         "summary": "nginx upstream api_backend: server 192.0.2.21:8080 -> 192.0.2.21:8081 (config template refactor)"},
    ])
    write(d / "certs.json", [{"domain": vhost, "not_after": "2027-03-02T00:00:00Z", "issuer": "Example Test CA R1",
                              "last_renewal": {"at": "2026-12-02T03:00:00Z", "result": "ok"}}])
    write_alert(d, {
        "incident_id": "INC-1042", "fired_at": "2026-12-14T14:12:00Z", "severity": "high",
        "title": "HTTP 5xx ratio on web-01 (www.example.com) is 19% (threshold 5%) for 10m",
        "hosts": ["web-01", "web-02"], "service": "www.example.com",
        "expected_root_cause": "CHG-412 pointed the nginx upstream at port 8081; the app only listens on 8080.",
    })


# ---------------------------------------------------------------------------
# s2: disk almost full; big, irrelevant access log tempts the agent (token waste)
# ---------------------------------------------------------------------------
def scenario_s2(rng: random.Random) -> None:
    d = ROOT / "s2-disk-full"
    host = "edge-02"
    vhost = "static.example.net"
    start = datetime(2026, 12, 14, 8, 0, tzinfo=UTC)
    acc = []
    t = start
    for _ in range(900):
        t += timedelta(seconds=rng.randint(1, 3))
        p = rng.choice(["/img/banner.webp", "/img/p/%d.jpg" % rng.randint(1, 500), "/js/app.%d.js" % rng.randint(1, 9),
                        "/css/site.css", "/fonts/inter.woff2", "/favicon.ico"])
        status = 200 if rng.random() > 0.03 else 304
        acc.append(access_line(t, rng.choice(CLIENT_IPS), "GET", p, status, rng.randint(400, 250000),
                               0.001, vhost, upstream=None))
    write(d / "hosts" / host / "access.log", "\n".join(acc) + "\n")
    err = []
    t = datetime(2026, 12, 14, 8, 30, tzinfo=UTC)
    for i in range(160):
        t += timedelta(seconds=rng.randint(1, 5))
        err.append(f"{ts_error(t)} [debug] 3120#3120: *{900000 + i} http keepalive handler")
        if i % 7 == 0:
            err.append(f"{ts_error(t)} [debug] 3120#3120: *{900000 + i} posix_memalign: 0000000000A1B2C3:4096 @16")
    err.append(f"{ts_error(t)} [warn] 3120#3120: logrotate: compress disabled by /etc/logrotate.d/nginx override")
    write(d / "hosts" / host / "error.log", "\n".join(err) + "\n")
    write(d / "hosts" / host / "disk.json", {
        "host": host, "captured_at": "2026-12-14T09:05:00Z",
        "filesystems": [{"mount": "/", "size_gb": 20, "used_percent": 51},
                        {"mount": "/var", "size_gb": 120, "used_percent": 93, "growth_gb_per_hour": 1.6}],
        "top_dirs": [{"path": "/var/log/nginx", "size_gb": 71.0,
                      "largest_files": [{"name": "error.log", "size_gb": 38.2},
                                        {"name": "error.log.1", "size_gb": 22.5},
                                        {"name": "access.log.1", "size_gb": 6.1}]},
                     {"path": "/var/cache/nginx", "size_gb": 31.0}, {"path": "/var/lib", "size_gb": 4.2}],
    })
    write(d / "hosts" / host / "metrics.json", {
        "host": host, "captured_at": "2026-12-14T09:05:00Z", "simulated_latency_s": 0.05,
        "gauges": {"cpu_percent": 18.0, "load1": 0.5, "mem_used_percent": 44.0, "nginx_error_log_lines_per_s": 2300},
        "series_5m": {"var_used_percent": [91.6, 91.9, 92.2, 92.6, 93.0], "requests_per_s": [310, 305, 298, 312, 307]},
    })
    write(d / "changes.json", [
        {"id": "CHG-398", "at": "2026-12-12T16:20:00Z", "host": "edge-02", "author": "ops-oncall",
         "summary": "TEMP for ticket OPS-288: error_log level debug + logrotate compress off (revert after investigation)"},
        {"id": "CHG-401", "at": "2026-12-13T10:00:00Z", "host": "edge-01", "author": "deploy-bot",
         "summary": "cache purge schedule moved to 02:00"},
    ])
    write(d / "certs.json", [{"domain": vhost, "not_after": "2027-02-11T00:00:00Z", "issuer": "Example Test CA R1",
                              "last_renewal": {"at": "2026-11-13T03:00:00Z", "result": "ok"}}])
    write_alert(d, {
        "incident_id": "INC-1043", "fired_at": "2026-12-14T09:00:00Z", "severity": "medium",
        "title": "Disk /var on edge-02 at 93% (threshold 90%), growing ~1.6 GB/h",
        "hosts": ["edge-02", "edge-01"], "service": "static.example.net",
        "expected_root_cause": "CHG-398 left nginx error_log at debug level and logrotate compression off; error.log grows ~1.6 GB/h.",
    })


# ---------------------------------------------------------------------------
# s3: certificate about to expire; renewal blocked by a WAF rule (broken tool calls)
# ---------------------------------------------------------------------------
def scenario_s3(rng: random.Random) -> None:
    d = ROOT / "s3-cert-expiry"
    host = "edge-01"
    vhost = "shop.example.net"
    acc, err = [], []
    for day in range(6, 15):
        t = datetime(2026, 12, day, 3, 0, 5, tzinfo=UTC)
        token = "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(22))
        acc.append(access_line(t, "198.51.100.77", "GET", f"/.well-known/acme-challenge/{token}", 403, 162, 0.000,
                               vhost, upstream=None))
        err.append(f'{ts_error(t)} [error] 1880#1880: *{rng.randint(10000, 99999)} access forbidden by rule 1007 '
                   f'(deny dot-directories), client: 198.51.100.77, server: {vhost}, '
                   f'request: "GET /.well-known/acme-challenge/{token} HTTP/1.1"')
    t = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    for _ in range(300):
        t += timedelta(seconds=rng.randint(1, 6))
        p = rng.choice(["/", "/cart", "/checkout", "/product/%d" % rng.randint(1, 300), "/search?q=demo"])
        urt = rng.uniform(0.03, 0.25)
        acc.append(access_line(t, rng.choice(CLIENT_IPS), "GET", p, 200, rng.randint(900, 40000), urt + 0.001,
                               vhost, upstream="192.0.2.31:8080", urt=urt))
    write(d / "hosts" / host / "access.log", "\n".join(acc) + "\n")
    write(d / "hosts" / host / "error.log", "\n".join(err) + "\n")
    write(d / "hosts" / "web-02" / "error.log", "\n".join(
        [f"{ts_error(datetime(2026, 12, day, 3, 0, 9, tzinfo=UTC))} [cert-renew] acme: challenge failed for {vhost}: "
         f"HTTP-01 validation returned 403" for day in range(6, 15)]) + "\n")
    write(d / "hosts" / host / "metrics.json", {
        "host": host, "captured_at": "2026-12-14T11:00:00Z", "simulated_latency_s": 0.05,
        "gauges": {"cpu_percent": 31.0, "load1": 1.1, "waf_blocked_per_min": 12},
        "series_5m": {"http_5xx_ratio": [0.001, 0.001, 0.002, 0.001, 0.001]},
    })
    write(d / "hosts" / host / "disk.json", {"host": host, "filesystems": [
        {"mount": "/", "size_gb": 20, "used_percent": 41}, {"mount": "/var", "size_gb": 50, "used_percent": 33}],
        "top_dirs": [{"path": "/var/log/nginx", "size_gb": 4.4}]})
    write(d / "changes.json", [
        {"id": "CHG-377", "at": "2026-11-28T18:40:00Z", "host": "edge-01", "author": "sec-team",
         "summary": "WAF rule 1007: deny requests to dot-directories (/\\.[^/]+/) after scanner noise"},
        {"id": "CHG-409", "at": "2026-12-13T11:00:00Z", "host": "web-02", "author": "deploy-bot",
         "summary": "shop release 7.4.2"},
    ])
    write(d / "certs.json", [
        {"domain": vhost, "not_after": "2026-12-19T23:59:59Z", "issuer": "Example Test CA R1",
         "san": [vhost, "www.shop.example.net"],
         "last_renewal": {"at": "2026-12-14T03:00:09Z", "result": "failed", "error": "HTTP-01 validation returned 403"}},
        {"domain": "www.example.com", "not_after": "2027-03-02T00:00:00Z", "issuer": "Example Test CA R1",
         "last_renewal": {"at": "2026-12-02T03:00:00Z", "result": "ok"}},
    ])
    write_alert(d, {
        "incident_id": "INC-1044", "fired_at": "2026-12-14T11:00:00Z", "severity": "medium",
        "title": "TLS certificate for https://shop.example.net/ expires in 5 days",
        "hosts": ["edge-01", "web-02"], "service": "shop.example.net",
        "expected_root_cause": "WAF rule 1007 (CHG-377) blocks /.well-known/acme-challenge/, so HTTP-01 renewal fails daily.",
    })


# ---------------------------------------------------------------------------
# s4: 504s on the edge; CPU red herring + a slow, failing metrics endpoint (detours)
# ---------------------------------------------------------------------------
def scenario_s4(rng: random.Random) -> None:
    d = ROOT / "s4-upstream-timeout"
    vhost = "api.example.com"
    start = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
    acc, err = [], []
    t = start
    for _ in range(700):
        t += timedelta(seconds=rng.randint(1, 5))
        ip = rng.choice(CLIENT_IPS)
        if rng.random() < 0.12:
            p = "/v2/reports/export?range=30d"
            acc.append(access_line(t, ip, "GET", p, 504, 160, 5.001, vhost, upstream="198.51.100.40:8443", urt=5.000))
            err.append(f'{ts_error(t)} [error] 4102#4102: *{rng.randint(10000, 99999)} upstream timed out '
                       f'(110: Connection timed out) while reading response header from upstream, client: {ip}, '
                       f'server: {vhost}, request: "GET {p} HTTP/1.1", upstream: "https://198.51.100.40:8443{p}"')
        else:
            p = rng.choice(["/v2/orders", "/v2/orders/%d" % rng.randint(1, 9999), "/v2/users/me", "/v2/health"])
            urt = rng.uniform(0.02, 0.4)
            acc.append(access_line(t, ip, "GET", p, 200, rng.randint(200, 9000), urt + 0.001, vhost,
                                   upstream="198.51.100.40:8443", urt=urt))
    write(d / "hosts" / "edge-02" / "access.log", "\n".join(acc) + "\n")
    write(d / "hosts" / "edge-02" / "error.log", "\n".join(err) + "\n")
    write(d / "hosts" / "edge-02" / "metrics.json", {
        "host": "edge-02", "captured_at": "2026-12-14T09:10:00Z", "simulated_latency_s": 0.05,
        "gauges": {"cpu_percent": 27.0, "proxy_read_timeout_s": 5},
        "series_5m": {"http_504_ratio": [0.0, 0.0, 0.11, 0.12, 0.12],
                      "upstream_response_time_p95_s": {"/v2/reports/export": [6.4, 6.9, 7.1, 6.8, 7.0],
                                                       "/v2/orders": [0.21, 0.19, 0.22, 0.2, 0.21]}},
    })
    # Red herring: web-01 is busy, but it is not in the request path of api.example.com.
    write(d / "hosts" / "web-01" / "metrics.json", {
        "host": "web-01", "captured_at": "2026-12-14T10:00:00Z", "simulated_latency_s": 0.05,
        "gauges": {"cpu_percent": 91.0, "load1": 7.6, "top_process": "image-resize (nightly batch)"},
        "series_5m": {"cpu_percent": [88, 90, 92, 91, 91]},
    })
    write(d / "hosts" / "web-01" / "error.log", "\n".join(
        f"{ts_error(start + timedelta(minutes=i))} [warn] 2211#2211: *{50000 + i} an upstream response is buffered to a temporary file"
        for i in range(0, 60, 3)) + "\n")
    # Slow + unavailable metrics endpoint: the tool waits, then fails.
    write(d / "hosts" / "db-01" / "metrics.json", {
        "host": "db-01", "captured_at": None, "simulated_latency_s": 2.5, "unavailable": True,
        "unavailable_reason": "metrics exporter on db-01 did not respond (HTTP 503)",
    })
    write(d / "hosts" / "edge-02" / "disk.json", {"host": "edge-02", "filesystems": [
        {"mount": "/", "size_gb": 20, "used_percent": 44}, {"mount": "/var", "size_gb": 120, "used_percent": 52}],
        "top_dirs": [{"path": "/var/log/nginx", "size_gb": 12.0}]})
    write(d / "changes.json", [
        {"id": "CHG-410", "at": "2026-12-14T02:00:00Z", "host": "web-01", "author": "cron",
         "summary": "nightly image-resize batch (scheduled, recurring)"},
        {"id": "CHG-411", "at": "2026-12-14T08:58:00Z", "host": "edge-02", "author": "ops-oncall",
         "summary": "proxy_read_timeout 60s -> 5s for api.example.com (latency tuning, ticket OPS-311)"},
    ])
    write(d / "certs.json", [{"domain": vhost, "not_after": "2027-01-30T00:00:00Z", "issuer": "Example Test CA R1",
                              "last_renewal": {"at": "2026-10-31T03:00:00Z", "result": "ok"}}])
    write_alert(d, {
        "incident_id": "INC-1045", "fired_at": "2026-12-14T09:45:00Z", "severity": "high",
        "title": "504 ratio for api.example.com on edge-02 at 12% (threshold 2%)",
        "hosts": ["edge-02", "web-01", "db-01"], "service": "api.example.com",
        "expected_root_cause": "CHG-411 cut proxy_read_timeout to 5s; /v2/reports/export normally takes 6-7s, so it now 504s.",
    })


def main() -> None:
    rng = random.Random(20261214)
    for fn in (scenario_s1, scenario_s2, scenario_s3, scenario_s4):
        fn(rng)
    for p in sorted(ROOT.rglob("*")):
        if p.is_file():
            print(f"{p.relative_to(ROOT.parent)}  {p.stat().st_size} bytes")


if __name__ == "__main__":
    main()
