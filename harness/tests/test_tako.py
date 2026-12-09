from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from harness.search_tools import VENDORS, fetch, parse_hits, read_page, required_env, search
from harness.tool_api import VendorCall


class TakoAdapterTest(unittest.TestCase):
    def test_tako_setup_and_search(self) -> None:
        self.assertIn("tako", VENDORS)
        spec = VENDORS["tako"]
        self.assertTrue(spec.native_fetch)
        self.assertEqual(spec.search_unit_cost_usd, 0.007)
        self.assertEqual(spec.fetch_unit_cost_usd, 0.001)
        self.assertEqual(required_env(["tako"]), ["TAKO_API_KEY"])

        payload = {
            "web_results": [
                {
                    "url": "https://example.test/company",
                    "title": "Example Co",
                    "snippet": "Raised Series A",
                    "source_name": "Example",
                    "publish_date": "2026-10-01",
                }
            ]
        }
        empty_call = VendorCall(
            status="ok", latency_ms=10, raw_request={}, raw_response=payload,
            error=None, attempts=[], cost_usd=None,
        )
        with (
            patch.dict(os.environ, {"TAKO_API_KEY": "test-key"}),
            patch("harness.tool_api.request", return_value=empty_call) as request,
        ):
            search("tako", "acme investors", max_results=30)

        self.assertEqual(request.call_args.kwargs["url"], "https://tako.com/api/v3/search")
        self.assertEqual(request.call_args.kwargs["headers"]["X-API-Key"], "test-key")
        self.assertEqual(
            request.call_args.kwargs["body"],
            {
                "query": "acme investors",
                "effort": "fast",
                "sources": {"web": {"count": 20, "highlights": True}},
            },
        )
        hits = parse_hits("tako", payload, 10)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["url"], "https://example.test/company")
        self.assertEqual(hits[0]["metadata"]["publish_date"], "2026-10-01")

    def test_tako_fetch_and_read_page(self) -> None:
        spec = VENDORS["tako"]
        page_call = VendorCall(
            status="ok",
            latency_ms=12,
            raw_request={},
            raw_response={"contents": [{"data": "Full page text", "source_url": "https://example.test/final"}]},
            error=None,
            attempts=[],
            cost_usd=None,
        )
        with (
            patch.dict(os.environ, {"TAKO_API_KEY": "test-key"}),
            patch("harness.search_tools._assert_public_url"),
            patch("harness.tool_api.request", return_value=page_call) as request,
        ):
            call = fetch("tako", "https://example.test/company", objective="investors", max_chars=5000)

        self.assertEqual(request.call_args.kwargs["url"], "https://tako.com/api/v1/contents")
        self.assertEqual(
            request.call_args.kwargs["body"],
            {"url": "https://example.test/company", "mode": "inline", "max_chars": 5000},
        )
        self.assertEqual(call.cost_usd, 0.001)
        parsed = read_page("tako", "https://example.test/company", page_call.raw_response, 5000)
        self.assertEqual(parsed["text"], "Full page text")
        self.assertEqual(parsed["final_url"], "https://example.test/final")

        with self.assertRaises(RuntimeError):
            read_page("tako", "https://example.test/company", {"contents": [{"data": ""}]}, 5000)
