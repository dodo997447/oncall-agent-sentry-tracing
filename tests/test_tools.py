"""Offline checks for the tool harness (no network, no API keys).

  python -m unittest tests/test_tools.py tests/test_providers.py -v
"""
import unittest

from oncall_agent.profiles import PROFILES
from oncall_agent.tools import Toolset


class ToolHarnessTests(unittest.TestCase):
    def test_v1_rejects_url_v2_normalises(self):
        v1 = Toolset("s3-cert-expiry", PROFILES["v1"], latency_scale=0)
        v2 = Toolset("s3-cert-expiry", PROFILES["v2"], latency_scale=0)
        bad = v1.call("check_certificate", {"domain": "https://shop.example.net/"})
        good = v2.call("check_certificate", {"domain": "https://shop.example.net/"})
        self.assertFalse(bad.ok)
        self.assertEqual(bad.error_type, "InvalidArguments")
        self.assertTrue(good.ok)
        self.assertIn("2026-12-19", good.content)

    def test_v2_serves_identical_failed_call_from_cache(self):
        v2 = Toolset("s4-upstream-timeout", PROFILES["v2"], latency_scale=0)
        first = v2.call("get_metrics", {"host": "db-01"})
        second = v2.call("get_metrics", {"host": "db-01"})
        self.assertEqual(first.error_type, "ToolTimeout")
        self.assertTrue(second.cache_hit and second.duplicate and not second.ok)
        self.assertIn("not retried", second.content)

    def test_v1_flags_duplicates_but_reruns(self):
        v1 = Toolset("s4-upstream-timeout", PROFILES["v1"], latency_scale=0)
        v1.call("get_metrics", {"host": "web-01"})
        again = v1.call("get_metrics", {"host": "web-01"})
        self.assertTrue(again.duplicate)
        self.assertFalse(again.cache_hit)

    def test_hosts_cannot_escape_sandbox(self):
        for profile in ("v1", "v2"):
            ts = Toolset("s1-5xx-spike", PROFILES[profile], latency_scale=0)
            for host in ("../../etc", "/etc", "web-01/../../x", "nonexistent-01"):
                out = ts.call("tail_error_log", {"host": host})
                self.assertFalse(out.ok, (profile, host))

    def test_v2_summarises_access_log(self):
        v1 = Toolset("s2-disk-full", PROFILES["v1"], latency_scale=0)
        v2 = Toolset("s2-disk-full", PROFILES["v2"], latency_scale=0)
        raw = v1.call("search_access_log", {"host": "edge-02"})
        summary = v2.call("search_access_log", {"host": "edge-02"})
        self.assertTrue(raw.ok and summary.ok)
        self.assertLess(len(summary.content) * 20, len(raw.content))

    def test_unknown_argument_is_reported(self):
        v2 = Toolset("s1-5xx-spike", PROFILES["v2"], latency_scale=0)
        out = v2.call("get_disk_usage", {"host": "web-01", "path": "/var"})
        self.assertFalse(out.ok)
        self.assertEqual(out.error_type, "InvalidArguments")


if __name__ == "__main__":
    unittest.main()
