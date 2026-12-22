"""Offline search contracts for Octen Web Search Premier."""
import os
import unittest
from unittest.mock import patch

from harness import search_tools, tool_api


def _reply(payload, status="ok", code=200):
    return tool_api.VendorCall(status, 1, {}, payload, None if status == "ok" else f"HTTP {code}",
                               [{"attempt": 1, "status_code": code}], None)


class OctenContracts(unittest.TestCase):
    def _search(self, reply):
        with patch.dict(os.environ, {"OCTEN_API_KEY": "test-key"}), patch.object(tool_api, "request", return_value=reply) as call:
            return search_tools.search("octen_premier", "Unchanged site:a.test query", max_results=10), call.call_args.kwargs

    def test_request_price_and_hits(self):
        call, sent = self._search(_reply({"code": 0, "data": {"results": [
            {"url": "https://a.test", "title": "A", "highlight": "Evidence", "time_published": "2026-01-01T00:00:00Z"}]}}))
        self.assertEqual(sent["url"], "https://api.octen.ai/search-premier")
        self.assertEqual(sent["body"], {"result_type": "dynamic", "language": ["en"], "highlight": {"enable": True},
                                        "query": "Unchanged site:a.test query", "count": 10})
        self.assertEqual((call.hits[0]["url"], call.hits[0]["snippet"]), ("https://a.test", "Evidence"))
        self.assertEqual(call.cost_usd, 0.00375)
        self.assertFalse(call.account_error())

    def test_a_403_stops_the_tool_and_a_429_does_not(self):
        self.assertTrue(self._search(_reply({"code": 403}, "error", 403))[0].account_error())
        self.assertFalse(self._search(_reply({"code": 429}, "error", 429))[0].account_error())


if __name__ == "__main__":
    unittest.main()
