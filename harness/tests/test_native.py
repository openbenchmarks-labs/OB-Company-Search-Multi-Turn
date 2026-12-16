from __future__ import annotations

import json
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from harness import run
from harness.agent import COMPANY_SET_SCHEMA, NO_SEARCH_PROMPT, SYSTEM_PROMPT, AgentConfig, result_manifest, run_agent
from harness.agent import MODEL_LIST_PRICES
from harness.tests.test_runner import RawResponses, final_answer

ASTRA = AgentConfig(model="gpt-6.3-astra", reasoning_effort="medium", max_fetches=0, max_fetches_per_turn=None,
                    **dict(zip(("model_input_usd_per_million", "model_cached_input_usd_per_million",
                                "model_cache_write_usd_per_million", "model_output_usd_per_million"),
                               MODEL_LIST_PRICES["gpt-6.3-astra"])))


def search_call(query: str, urls: list[str], status: str = "completed") -> dict:
    return {"type": "web_search_call", "id": f"ws-{query}", "status": status,
            "action": {"type": "search", "query": query, "sources": [{"type": "url", "url": url} for url in urls]}}


class NativeResponse:
    def __init__(self, output: list[dict], usage: dict | None = None) -> None:
        self.output = output
        self.usage = SimpleNamespace(**{"input_tokens": 1_000_000, "output_tokens": 0, "input_tokens_details": None,
                                        **(usage or {})})

    def model_dump(self, **_: object) -> dict:
        return {"model": "gpt-6.3-astra", "status": "completed", "output": self.output}


class NativeClient(RawResponses):
    def __init__(self, response: NativeResponse) -> None:
        self.responses = self
        self.requests: list[dict] = []
        self.response = response

    def create(self, **request: object) -> NativeResponse:
        self.requests.append(request)
        return self.response


ANSWER = final_answer(json.dumps({"companies": [{"name": "Acme", "domain": "acme.com", "cited_urls": [], "evidence": []}]}))


class NativeSearchTest(unittest.TestCase):
    def test_one_call_with_the_vendor_prompt_schema_and_search_budget(self) -> None:
        client = NativeClient(NativeResponse([search_call("acme", ["https://acme.com"]), ANSWER]))
        result = run_agent("Which companies?", vendor_key="openai_web_search", client=client, config=ASTRA)
        self.assertEqual(result.status, "ok")
        (request,) = client.requests
        self.assertEqual(request["tools"], [{"type": "web_search"}])
        self.assertEqual(request["max_tool_calls"], 14)
        self.assertIs(request["parallel_tool_calls"], False)
        self.assertEqual(request["max_output_tokens"], 8 * 6000)
        self.assertEqual(request["reasoning"], {"effort": "medium"})
        self.assertEqual(request["input"][0], {"role": "system", "content": SYSTEM_PROMPT})
        self.assertEqual(request["input"][1]["content"], "Budget: 14 web searches.")
        self.assertEqual(request["text"]["format"]["schema"], COMPANY_SET_SCHEMA)

    def test_searches_are_priced_and_page_actions_kept_as_notes(self) -> None:
        output = [
            search_call("acme investors", ["https://acme.com/about", "not-a-url"]),
            {"type": "web_search_call", "id": "ws-open", "status": "completed",
             "action": {"type": "open_page", "url": "https://acme.com/about"}},
            search_call("acme founded", ["https://example.com"]),
            ANSWER,
        ]
        result = run_agent("Which companies?", vendor_key="openai_web_search",
                           client=NativeClient(NativeResponse(output)), config=ASTRA)
        self.assertEqual([trace.query for trace in result.searches], ["acme investors", "acme founded"])
        self.assertEqual([trace.call.cost_usd for trace in result.searches], [0.01, 0.01])
        self.assertEqual([h["url"] for h in result.searches[0].call.hits], ["https://acme.com/about"])
        self.assertEqual(result.notes, ["native open_page: https://acme.com/about"])
        self.assertEqual(result.model_cost_usd, 8.0)  # 1M uncached input tokens at $8
        self.assertEqual(result_manifest(result)["notes"], result.notes)

    def test_more_searches_than_the_budget_are_noted_and_kept(self) -> None:
        output = [search_call(f"q{i}", ["https://a.com"]) for i in range(15)] + [ANSWER]
        result = run_agent("Q?", vendor_key="openai_web_search", client=NativeClient(NativeResponse(output)), config=ASTRA)
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(result.searches), 15)
        self.assertIn("over budget: 15 searches, budget 14", result.notes)

    def test_an_answer_without_a_search_is_an_error_like_every_search_setup(self) -> None:
        result = run_agent("Q?", vendor_key="openai_web_search", client=NativeClient(NativeResponse([ANSWER])), config=ASTRA)
        self.assertEqual(result.status, "error")
        self.assertIn("without a successful web search", result.error)

    def test_no_structured_answer_is_an_error(self) -> None:
        response = NativeResponse([search_call("acme", ["https://acme.com"])])
        result = run_agent("Q?", vendor_key="openai_web_search", client=NativeClient(response), config=ASTRA)
        self.assertEqual(result.status, "error")
        self.assertIn("no structured output", result.error)


class ModelOnlyTest(unittest.TestCase):
    def test_no_search_sends_no_tools_and_prices_astra(self) -> None:
        client = NativeClient(NativeResponse([ANSWER], {"input_tokens": 1_000_000, "output_tokens": 1_000_000}))
        result = run_agent("Q?", vendor_key="no_search", client=client, config=ASTRA)
        self.assertEqual(result.status, "ok")
        (request,) = client.requests
        self.assertNotIn("tools", request)
        self.assertEqual(request["input"], [{"role": "system", "content": NO_SEARCH_PROMPT}, {"role": "user", "content": "Q?"}])
        self.assertEqual(result.model_cost_usd, 48.0)  # $8 input + $40 output


class EndpointGuardTest(unittest.TestCase):
    def _main(self, env: dict[str, str], *extra: str) -> None:
        argv = ["run", "--dataset", "x.jsonl", "--vendors", "openai_web_search", "--model", "gpt-6.3-astra",
                "--env-file", os.devnull, *extra]
        with patch.dict(os.environ, env, clear=True), patch.object(sys, "argv", argv):
            run.main()

    def test_native_search_refuses_azure(self) -> None:
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            self._main({"AZURE_OPENAI_BASE_URL": "https://x", "AZURE_OPENAI_API_KEY": "k", "OPENAI_API_KEY": "k"})

    def test_native_search_refuses_a_latency_pass(self) -> None:
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            self._main({"OPENAI_API_KEY": "k"}, "--latency", "--out-dir", "/nonexistent-latency-dir")


if __name__ == "__main__":
    unittest.main()
