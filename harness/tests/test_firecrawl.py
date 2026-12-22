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
        for credits, cost in ((7, 0.00581), (2, 0.00166), (0, 0.0), (None, 0.00166)):
            payload = {**PAYLOAD, "creditsUsed": credits} if credits is not None else {"data": PAYLOAD["data"]}
            reply = tool_api.VendorCall("ok", 1, {}, payload, None, [{"attempt": 1, "status_code": 200}], None)
            with self.subTest(credits=credits), patch.dict(os.environ, {"FIRECRAWL_API_KEY": "test-key"}), \
                    patch.object(tool_api, "request", return_value=reply):
                self.assertAlmostEqual(search_tools.search("firecrawl", "Acme?", max_results=10).cost_usd, cost)

    def test_enrichment_uses_attached_to_url_fallback(self):
        from harness.adapters import firecrawl
        payload = {"data": {"additionalResults": [{"role": "enrichment", "type": "company",
                                                   "attachedToUrl": "https://acme.com", "summary": "HQ: Toronto"}]}}
        self.assertEqual(firecrawl.parse_knowledge(payload, 10),
                         [{"type": "company", "url": "https://acme.com", "title": "", "summary": "HQ: Toronto"}])

    def test_no_enrichment_rows_means_no_knowledge(self):
        from harness.adapters import firecrawl
        self.assertEqual(firecrawl.parse_knowledge({"data": {"web": []}}, 10), [])


class _FakeMcp:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def connect(self):
        return None

    def tool_specs(self, *, allow_fetch=False):
        return [
            {"type": "function", "name": "firecrawl_search", "description": "Search web", "parameters": {"type": "object", "properties": {}}, "strict": False},
            {"type": "function", "name": "people_company_search", "description": "Search companies", "parameters": {"type": "object", "properties": {}}, "strict": False},
            {"type": "function", "name": "people_company_enrich", "description": "Enrich companies", "parameters": {"type": "object", "properties": {}}, "strict": False},
            {"type": "function", "name": "alexandria_library_search", "description": "Find providers", "parameters": {"type": "object", "properties": {}}, "strict": False},
            {"type": "function", "name": "alexandria_library_read", "description": "Read provider", "parameters": {"type": "object", "properties": {}}, "strict": False},
        ]

    def system_instructions(self, *, allow_fetch=False):
        return "Prefer Alexandria providers for structured company data."

    def is_free(self, name):
        return name == "alexandria_library_search"

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        return self._responses.pop(0)


class _ScriptedClient:
    def __init__(self, turns):
        from datetime import timedelta
        self._turns = list(turns)
        self._timedelta = timedelta
        self.inputs = []
        self.responses = self
        self.with_raw_response = self

    def create(self, **kwargs):
        self.inputs.append(list(kwargs["input"]))
        turn = self._turns.pop(0)
        elapsed = self._timedelta(milliseconds=25)

        class _Raw:
            def __init__(self):
                self.elapsed = elapsed

            def parse(self):
                return turn

        return _Raw()


class FirecrawlMcpContracts(unittest.TestCase):
    def test_mcp_loop_runs_alexandria_and_search_and_scores_on_board(self):
        from dataclasses import asdict
        from types import SimpleNamespace
        from harness.agent import _run_mcp, result_manifest
        from harness.firecrawl_mcp import McpCall
        from harness.search_tools import VENDORS
        from judge.leaderboard import build_leaderboard

        mcp = _FakeMcp([
            McpCall("alexandria_library_search", {"query": "companies"}, json.dumps({"items": [{"id": "aviato/companies/funding-rounds"}]}), False, 200, 10),
            McpCall("alexandria_library_read", {"provider": "aviato"}, json.dumps({"creditsCost": 5, "records": [{"name": "Acme"}]}), False, 200, 30),
            McpCall("firecrawl_search", {"query": "Acme seed Khosla"}, json.dumps({"creditsUsed": 2, "data": {"web": []}}), False, 200, 20),
        ])
        turn1 = SimpleNamespace(
            output=[
                {"type": "function_call", "call_id": "c1", "name": "alexandria_library_search", "arguments": json.dumps({"query": "companies"})},
                {"type": "function_call", "call_id": "c2", "name": "alexandria_library_read", "arguments": json.dumps({"provider": "aviato"})},
                {"type": "function_call", "call_id": "c3", "name": "firecrawl_search", "arguments": json.dumps({"query": "Acme seed Khosla"})},
            ],
            usage={"input_tokens": 1000, "output_tokens": 200},
            model_dump=lambda **_: {
                "model": "gpt-6.1-sol",
                "output": [],
                "usage": {"input_tokens": 1000, "output_tokens": 200},
            },
        )
        final_json = json.dumps({"companies": [{"name": "Acme", "domain": "acme.com", "cited_urls": ["https://acme.com"], "evidence": [{"url": "https://acme.com", "claim": "Matches all constraints"}]}]})
        turn2 = SimpleNamespace(
            output=[],
            usage={"input_tokens": 1200, "output_tokens": 100},
            model_dump=lambda **_: {
                "model": "gpt-6.1-sol",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": final_json}]}],
                "usage": {"input_tokens": 1200, "output_tokens": 100},
            },
        )
        cfg = AgentConfig(model="gpt-6.1-sol", max_fetches=0, max_fetches_per_turn=None)
        res = _run_mcp("Find companies", vendor_key="firecrawl_mcp", client=_ScriptedClient([turn1, turn2]), config=cfg, mcp=mcp)
        self.assertEqual(res.status, "ok")
        self.assertEqual(len(res.searches), 3)
        self.assertAlmostEqual(res.searches[0].call.cost_usd, 0.0)
        self.assertAlmostEqual(res.searches[1].call.cost_usd, 5 * 0.00083)
        self.assertAlmostEqual(res.searches[2].call.cost_usd, 2 * 0.00083)

        artifact = {
            "schema_version": "multi-turn-company-search-run-v1",
            "dataset": {"slug": "val", "content_sha256": "abc"},
            "research_mode": "search_only",
            "vendor_key": "firecrawl_mcp",
            "vendor": VENDORS["firecrawl_mcp"].public_dict(),
            "case": {"case_key": "q1", "question": "Find companies", "gold": [{"entity_key": "acme", "name": "Acme", "domain": "acme.com", "aliases": []}]},
            "trial_index": 1,
            "agent_config": asdict(cfg),
            "result": result_manifest(res),
            "parsed_companies": [{"name": "Acme", "domain": "acme.com", "cited_urls": ["https://acme.com"], "evidence": []}],
            "parse_error": None,
        }
        board = build_leaderboard([artifact], expected_trials=1)
        row = board["boards"]["search_only"][0]
        self.assertEqual(row["vendor_key"], "firecrawl_mcp")
        self.assertEqual(row["f1"]["mean_pct"], 100.0)

    def test_mcp_revoked_key_on_http_200_stops_tool(self):
        from types import SimpleNamespace
        from harness.agent import _run_mcp
        from harness.firecrawl_mcp import McpCall

        mcp = _FakeMcp([McpCall("firecrawl_search", {"query": "Acme"}, "API key is invalid or revoked", True, 200, 15, error="API key is invalid or revoked")])
        turn1 = SimpleNamespace(
            output=[{"type": "function_call", "call_id": "c1", "name": "firecrawl_search", "arguments": json.dumps({"query": "Acme"})}],
            usage={"input_tokens": 500, "output_tokens": 50},
            model_dump=lambda **_: {"model": "gpt-6.1-sol", "output": [], "usage": {"input_tokens": 500, "output_tokens": 50}},
        )
        cfg = AgentConfig(model="gpt-6.1-sol", max_fetches=0, max_fetches_per_turn=None)
        res = _run_mcp("Find companies", vendor_key="firecrawl_mcp", client=_ScriptedClient([turn1]), config=cfg, mcp=mcp)
        self.assertEqual(res.status, "error")
        self.assertEqual(res.stop_reason, "tool key refused or out of credit")

    def test_firecrawl_mcp_config_exposes_company_waterfall_and_alexandria_tools(self):
        from harness.search_tools import VENDORS

        self.assertEqual(
            VENDORS["firecrawl_mcp"].request_config["tools"],
            [
                "firecrawl_search",
                "people_company_search",
                "people_company_enrich",
                "alexandria_library_search",
                "alexandria_library_read",
            ],
        )

    def test_long_tool_descriptions_keep_1024_cap_and_preserve_tail_in_instructions(self):
        from harness.firecrawl_mcp import FirecrawlMcp, MAX_TOOL_DESCRIPTION

        tail_marker = "Authenticated search combines web results and Alexandria provider matches."
        long_desc = ("Web search guidance. " * 60) + tail_marker
        self.assertGreater(len(long_desc), MAX_TOOL_DESCRIPTION)

        mcp = FirecrawlMcp(api_key="test-key", tools=("firecrawl_search", "firecrawl_scrape"))
        mcp.instructions = "Base server instructions."
        mcp._specs = [
            {"name": "firecrawl_search", "description": long_desc, "inputSchema": {"type": "object", "properties": {}}},
            {"name": "firecrawl_scrape", "description": ("Scrape " * 250) + "FETCH_TAIL", "inputSchema": {"type": "object", "properties": {}}},
        ]
        specs = mcp.tool_specs(allow_fetch=False)
        self.assertEqual([s["name"] for s in specs], ["firecrawl_search"])
        self.assertLessEqual(len(specs[0]["description"]), MAX_TOOL_DESCRIPTION)
        self.assertNotIn(tail_marker, specs[0]["description"])

        instructions = mcp.system_instructions(allow_fetch=False)
        self.assertIn("Base server instructions.", instructions)
        self.assertIn("firecrawl_search (continued):", instructions)
        self.assertIn(tail_marker, instructions)
        self.assertNotIn("FETCH_TAIL", instructions)

    def test_mcp_credits_prices_people_company_search_and_enrich_exactly(self):
        from harness.agent import _mcp_credits

        # people_company_search reports top-level `credits`
        self.assertEqual(_mcp_credits(json.dumps({"results": [], "credits": 12}), "people_company_search"), 12.0)
        # Fallback to providers[].credits when top-level `credits` is absent
        self.assertEqual(
            _mcp_credits(json.dumps({"providers": [{"name": "a", "credits": 3}, {"name": "b", "credits": 4}]}), "people_company_search"),
            7.0,
        )
        # people_company_enrich reports `credits_used`
        self.assertEqual(_mcp_credits(json.dumps({"companies": [], "credits_used": 9}), "people_company_enrich"), 9.0)
        # structuredContent fallback when text is non-JSON
        self.assertEqual(
            _mcp_credits("summary text", "people_company_search", raw={"structuredContent": {"credits": 6}}),
            6.0,
        )

    def test_mcp_budget_note_lists_all_paid_tools_and_same_turn_batching(self):
        from types import SimpleNamespace
        from harness.agent import _run_mcp
        from harness.firecrawl_mcp import McpCall

        mcp = _FakeMcp([
            McpCall("people_company_search", {"entity": "company"}, json.dumps({"results": [{"name": "Acme"}], "credits": 8}), False, 200, 40),
            McpCall("people_company_enrich", {"companies": [{"domain": "acme.com"}]}, json.dumps({"companies": [{"input_index": 0}], "credits_used": 3}), False, 200, 35),
        ])
        turn1 = SimpleNamespace(
            output=[
                {"type": "function_call", "call_id": "c1", "name": "people_company_search", "arguments": json.dumps({"entity": "company"})},
                {"type": "function_call", "call_id": "c2", "name": "people_company_enrich", "arguments": json.dumps({"companies": [{"domain": "acme.com"}]})},
            ],
            usage={"input_tokens": 900, "output_tokens": 120},
            model_dump=lambda **_: {"model": "gpt-6.1-sol", "output": [], "usage": {"input_tokens": 900, "output_tokens": 120}},
        )
        final_json = json.dumps({"companies": [{"name": "Acme", "domain": "acme.com", "cited_urls": ["https://acme.com"], "evidence": [{"url": "https://acme.com", "claim": "Matches"}]}]})
        turn2 = SimpleNamespace(
            output=[],
            usage={"input_tokens": 1100, "output_tokens": 90},
            model_dump=lambda **_: {"model": "gpt-6.1-sol", "output": [{"type": "message", "content": [{"type": "output_text", "text": final_json}]}], "usage": {"input_tokens": 1100, "output_tokens": 90}},
        )
        client = _ScriptedClient([turn1, turn2])
        cfg = AgentConfig(model="gpt-6.1-sol", max_fetches=0, max_fetches_per_turn=None)
        res = _run_mcp("Find companies", vendor_key="firecrawl_mcp", client=client, config=cfg, mcp=mcp)
        self.assertEqual(res.status, "ok")
        self.assertAlmostEqual(res.searches[0].call.cost_usd, 8 * 0.00083)
        self.assertAlmostEqual(res.searches[1].call.cost_usd, 3 * 0.00083)
        budget_msg = [m["content"] for m in client.inputs[0] if m.get("role") == "system"][-1]
        self.assertIn("people_company_search", budget_msg)
        self.assertIn("people_company_enrich", budget_msg)
        self.assertIn("same turn alongside paid calls", budget_msg)


if __name__ == "__main__":
    unittest.main()
