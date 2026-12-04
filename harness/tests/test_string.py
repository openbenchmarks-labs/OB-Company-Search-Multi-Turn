"""Offline search and native fetch contracts for String."""
import os
import unittest
from unittest.mock import patch

from harness import search_tools, tool_api
from harness.adapters import string


class StringContracts(unittest.TestCase):
    def test_search_sends_the_query_as_written(self):
        payload = {"results": [
            {"position": 1, "url": "https://a.test", "title": "A", "snippet": "evidence", "source": "A", "timestamp": "2026-11-01T00:00:00.000Z"},
            {"position": 2, "title": "No destination", "snippet": "dropped"},
            {"position": 3, "url": "https://a.test", "title": "A again"},
            {"position": 4, "url": "https://b.test", "title": "B", "snippet": "more"},
        ]}
        raw = tool_api.VendorCall("ok", 1, {}, payload, None, [], None)
        with patch.dict(os.environ, {"STRING_API_KEY": "test-key"}), patch.object(tool_api, "request", return_value=raw) as call:
            result = search_tools.search("string", "seed rounds site:crunchbase.com", max_results=10)
        self.assertEqual(call.call_args.kwargs["url"], string.SEARCH_URL)
        self.assertEqual(call.call_args.kwargs["method"], "POST")
        self.assertEqual(call.call_args.kwargs["body"], {"engine": "google", "query": "seed rounds site:crunchbase.com"})
        self.assertEqual(call.call_args.kwargs["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual([hit["url"] for hit in result.hits], ["https://a.test", "https://b.test"])
        self.assertEqual(result.hits[0]["snippet"], "evidence")
        self.assertEqual(result.hits[0]["metadata"], {"source": "A", "date": "2026-11-01T00:00:00.000Z"})
        self.assertEqual(result.cost_usd, 0.0012)

    def test_fetch_reads_the_markdown_body(self):
        raw = tool_api.VendorCall("ok", 1, {}, {"_raw": "# Title\n\nabcdef"}, None, [], None)
        with (
            patch.dict(os.environ, {"STRING_API_KEY": "test-key"}),
            patch.object(tool_api, "request", return_value=raw) as call,
            patch.object(search_tools, "_assert_public_url"),
        ):
            result = search_tools.fetch("string", "https://a.test", objective="research", max_chars=7)
        self.assertEqual(call.call_args.kwargs["url"], string.FETCH_URL)
        self.assertEqual(call.call_args.kwargs["body"], {"url": "https://a.test", "format": "markdown", "markdownMode": "readable"})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.page["text"], "# Title")
        self.assertTrue(result.page["truncated"])
        self.assertEqual(result.page["fetch_provider"], "string_fetch")
        self.assertEqual(result.cost_usd, 0.0048)

    def test_a_page_that_is_json_is_kept_as_text_and_an_empty_page_fails(self):
        spec = search_tools.VENDORS["string"]
        self.assertEqual(string.read_page(spec, "https://a.test/data.json", {"ok": True}, 100)["text"], '{"ok": true}')
        with self.assertRaises(RuntimeError):
            string.read_page(spec, "https://a.test", {"_raw": ""}, 100)
        empty = tool_api.VendorCall("ok", 1, {}, {"_raw": "   "}, None, [], None)
        with (
            patch.dict(os.environ, {"STRING_API_KEY": "test-key"}),
            patch.object(tool_api, "request", return_value=empty),
            patch.object(search_tools, "_assert_public_url"),
        ):
            result = search_tools.fetch("string", "https://a.test", objective="research")
        self.assertEqual(result.status, "error")
        self.assertEqual(result.cost_usd, 0.0)


if __name__ == "__main__":
    unittest.main()
