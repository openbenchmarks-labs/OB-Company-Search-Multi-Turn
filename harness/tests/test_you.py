"""Offline search and native fetch contracts for You highlights, standard and pro."""
import json
import os
import socket
import unittest
from unittest.mock import patch

from harness import search_tools, tool_api
from harness.agent import AgentConfig, run_agent
from harness.tests.test_runner import RawResponses


class YouContracts(unittest.TestCase):
    def test_search_and_separate_contents_fetch(self):
        payload = {"results": {"web": [{"url": "https://example.com", "snippets": ["fallback"],
                    "contents": {"highlights": ["Relevant evidence"]}}]}}
        knowledge = {"you_highlights_standard": {"mode": "standard"}, "you_highlights_pro": {"mode": "pro", "count": 10}}
        for arm in ("you_highlights", "you_highlights_standard", "you_highlights_pro"):
            with self.subTest(arm=arm), patch.dict(os.environ, {"YOU_API_KEY": "test-key"}):
                body = {"query": "Unchanged question?", "count": 8,
                        "extraction": {"extraction_mode": "highlights"}}
                if arm in knowledge:
                    body["knowledge"] = knowledge[arm]
                call_result = tool_api.VendorCall(status="ok", latency_ms=1, raw_request={}, raw_response=payload,
                                                 error=None, attempts=[], cost_usd=None)
                with patch.object(tool_api, "request", return_value=call_result) as call:
                    result = search_tools.search(arm, "Unchanged question?", max_results=8)
                    self.assertEqual(result.hits[0]["snippet"], "Relevant evidence")
                    self.assertEqual(call.call_args.kwargs["body"], body)
                    self.assertEqual(call.call_args.kwargs["url"], "https://ydc-index.io/v1/search")
                call_result = tool_api.VendorCall(status="ok", latency_ms=1, raw_request={},
                    raw_response=[{"url": "https://example.com", "markdown": "Page"}],
                    error=None, attempts=[], cost_usd=None)
                with patch.object(tool_api, "request", return_value=call_result) as call,                         patch.object(search_tools.socket, "getaddrinfo", side_effect=_public_address) as resolve:
                    result = search_tools.fetch(arm, "https://example.com", objective="question")
                    resolve.assert_called_once_with("example.com", 443)
                    self.assertEqual(result.page["text"], "Page")
                    self.assertEqual(call.call_args.kwargs["url"], "https://ydc-index.io/v1/contents")
                    self.assertEqual(call.call_args.kwargs["body"], {
                        "urls": ["https://example.com"], "formats": ["markdown", "metadata"]})
                self.assertIn(arm, search_tools.DEFAULT_VENDOR_KEYS)
                self.assertTrue(search_tools.VENDORS[arm].native_fetch)

    def test_standard_knowledge_answers_reach_the_agent(self):
        payload = {"results": {
            "web": [{"url": "https://example.com", "contents": {"highlights": ["Web evidence"]}}],
            "knowledge": [{"type": "answer", "title": "Acme funding", "description": "Acme raised a $5M seed in 2023.",
                           "as_of": "2026-11-01", "attribution": [{"name": "Licensed provider"}]}],
        }}
        search_reply = tool_api.VendorCall("ok", 1, {}, payload, None, [{"attempt": 1, "status_code": 200}], None)
        client = _SearchOnceClient()
        with patch.dict(os.environ, {"YOU_API_KEY": "test-key"}), patch.object(tool_api, "request", return_value=search_reply):
            result = run_agent("Find funded companies", vendor_key="you_highlights_standard", client=client,
                               config=AgentConfig(max_fetches=0, max_fetches_per_turn=None))
        self.assertEqual(result.status, "ok")
        seen = [json.loads(item["output"]) for item in client.inputs[-1] if item.get("type") == "function_call_output"]
        self.assertEqual(seen[0]["knowledge"][0]["answer"], "Acme raised a $5M seed in 2023.")
        self.assertEqual(seen[0]["knowledge"][0]["providers"], ["Licensed provider"])

    def test_pro_company_cards_reach_the_agent_whole(self):
        card = {"type": "companies", "title": "developer tools companies founded 2021 (31)",
                "attribution": [{"name": "People Data Labs"}],
                "data": {"rows": [{"name": "Zed Industries, Inc.", "website": "zed.dev", "established": "2021",
                                   "headcount": "57", "funding_rounds": [{"date": "2022-03-01", "stage": "Series A"}],
                                   "enrich_company_id": "co_1", "is_enrichable": {"company": True}}],
                         "total_rows": 31, "truncated": True, "enrich_list_id": "cl_1"}}
        payload = {"results": {
            "web": [{"url": "https://example.com", "contents": {"highlights": ["Web evidence"]}}],
            "knowledge": [card, {"type": "people", "title": "No rows"}],
        }}
        search_reply = tool_api.VendorCall("ok", 1, {}, payload, None, [{"attempt": 1, "status_code": 200}], None)
        client = _SearchOnceClient()
        with patch.dict(os.environ, {"YOU_API_KEY": "test-key"}), patch.object(tool_api, "request", return_value=search_reply):
            result = run_agent("Find developer tools companies", vendor_key="you_highlights_pro", client=client,
                               config=AgentConfig(max_fetches=0, max_fetches_per_turn=None))
        self.assertEqual(result.status, "ok")
        seen = [json.loads(item["output"]) for item in client.inputs[-1] if item.get("type") == "function_call_output"]
        self.assertEqual(seen[0]["knowledge"], [card])

    def test_plain_you_not_in_roster(self):
        self.assertNotIn("you", search_tools.VENDORS)


def _public_address(host: str, port: int) -> list[tuple]:
    """A fixed public address, so the public-URL check runs without a DNS lookup."""
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", port))]


class _Response:
    def __init__(self, output: list[dict], text: str = "") -> None:
        self.usage = None
        self.output = output or [{"type": "message", "role": "assistant", "phase": "final_answer",
                                  "content": [{"type": "output_text", "text": text}]}]

    def model_dump(self, **_: object) -> dict:
        return {"model": "gpt-5.6-sol", "output": self.output}


class _SearchOnceClient(RawResponses):
    """Asks for one search, then answers; keeps a copy of each request's input."""

    def __init__(self) -> None:
        self.responses, self.inputs = self, []

    def create(self, **request: object) -> _Response:
        self.inputs.append(list(request["input"]))
        if len(self.inputs) == 1:
            return _Response([{"type": "function_call", "name": "web_search", "call_id": "c1",
                               "arguments": json.dumps({"query": "acme funding"})}])
        return _Response([], json.dumps({"companies": []}))


if __name__ == "__main__":
    unittest.main()
