"""Offline search contract for Firecrawl with enrichment."""
import json
import os
import unittest
from unittest.mock import patch

from harness import search_tools, tool_api
from harness.agent import AgentConfig, run_agent
from harness.tests.test_you import _SearchOnceClient


PAYLOAD = {"success": True, "creditsUsed": 7, "data": {
    "web": [{"url": f"https://example.com/{i}", "title": f"Web {i}", "description": f"Snippet {i}"} for i in range(10)],
    "additionalResults": [{"type": "company", "data": {"url": "https://www.ycombinator.com/companies/acme",
                           "title": "Acme (W16)", "summary": "https://acme.com | HQ: Lehi, UT", "vertical": "b2b"},
                           "url": "https://www.ycombinator.com/companies/acme", "title": "Acme (W16)",
                           "summary": "https://acme.com | HQ: Lehi, UT"}],
}}


class FirecrawlContracts(unittest.TestCase):
    def test_search_sends_enrichment_and_keeps_ten_hits(self):
        reply = tool_api.VendorCall("ok", 1, {}, PAYLOAD, None, [{"attempt": 1, "status_code": 200}], None)
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"}), \
                patch.object(tool_api, "request", return_value=reply) as call:
            result = search_tools.search("firecrawl", "Acme?", max_results=10)
        self.assertEqual(call.call_args.kwargs["body"], {"enrichment": True, "query": "Acme?", "limit": 10})
        self.assertEqual(len(result.hits), 10)
        self.assertEqual(result.knowledge, [{"type": "company", "url": "https://www.ycombinator.com/companies/acme",
                                             "title": "Acme (W16)", "summary": "https://acme.com | HQ: Lehi, UT",
                                             "vertical": "b2b"}])

    def test_enrichment_results_reach_the_agent(self):
        reply = tool_api.VendorCall("ok", 1, {}, PAYLOAD, None, [{"attempt": 1, "status_code": 200}], None)
        client = _SearchOnceClient()
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"}), patch.object(tool_api, "request", return_value=reply):
            result = run_agent("Find companies", vendor_key="firecrawl", client=client,
                               config=AgentConfig(max_fetches=0, max_fetches_per_turn=None))
        self.assertEqual(result.status, "ok")
        seen = [json.loads(item["output"]) for item in client.inputs[-1] if item.get("type") == "function_call_output"]
        self.assertEqual(len(seen[0]["hits"]), 10)
        self.assertEqual(seen[0]["knowledge"][0]["summary"], "https://acme.com | HQ: Lehi, UT")

    def test_call_priced_from_credits_used(self):
        for credits, cost in ((7, 0.0266), (2, 0.0076), (0, 0.0), (None, 0.0076)):
            payload = {**PAYLOAD, "creditsUsed": credits} if credits is not None else {"data": PAYLOAD["data"]}
            reply = tool_api.VendorCall("ok", 1, {}, payload, None, [{"attempt": 1, "status_code": 200}], None)
            with self.subTest(credits=credits), patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"}), \
                    patch.object(tool_api, "request", return_value=reply):
                self.assertAlmostEqual(search_tools.search("firecrawl", "Acme?", max_results=10).cost_usd, cost)

    def test_no_enrichment_rows_means_no_knowledge(self):
        from harness.adapters import firecrawl
        self.assertEqual(firecrawl.parse_knowledge({"data": {"web": []}}, 10), [])


if __name__ == "__main__":
    unittest.main()
