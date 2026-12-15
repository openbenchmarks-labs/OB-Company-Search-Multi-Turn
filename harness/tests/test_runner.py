from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from harness.agent import AgentConfig, AgentResult, model_cost_from_responses, run_agent
from harness.answer_parser import parse_company_set
from harness.dataset import SCHEMA_VERSION, content_sha256, entity_key
from harness.runner import RunnerConfig, execute, runner_plan
from harness.tool_api import VendorCall


class RawResponses:
    """The SDK's `responses.with_raw_response` view of a fake: the reply and the time its attempt took."""

    @property
    def with_raw_response(self) -> SimpleNamespace:
        def create(**request: object) -> SimpleNamespace:
            parsed = self.create(**request)
            return SimpleNamespace(parse=lambda: parsed, elapsed=timedelta(0))
        return SimpleNamespace(create=create)


def _dataset(path: Path, case_count: int = 1) -> dict:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "dataset": {"slug": "test-dataset", "name": "Test dataset"},
        "source": {"type": "test"},
        "gold_release": {"version": 1, "source": "generated"},
        "cases": [
            {
                "case_key": f"q-{number}",
                "question": f"Find companies founded after 202{number}",
                "family": "other",
                "constraint_count": 1,
                "constraints": [f"founded after 202{number}"],
                "predicates": {},
                "sort_order": number,
                "gold": [
                    {"entity_key": entity_key("Acme"), "name": "Acme", "domain": "acme.example", "aliases": []},
                ],
            }
            for number in range(1, case_count + 1)
        ],
    }
    payload["content_sha256"] = content_sha256(payload)
    path.write_text(json.dumps(payload))
    return payload


class RunnerTest(unittest.TestCase):
    def test_plan_is_local_and_counts_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / "dataset.json"
            _dataset(dataset)
            config = RunnerConfig(
                dataset_path=dataset,
                output_dir=root / "runs",
                vendor_keys=("brave",),
                trial_count=3,
                research_mode="search_only",
                agent=AgentConfig(max_fetches=0, max_fetches_per_turn=None),
            )
            plan = runner_plan(config)
            self.assertEqual(plan["planned_agent_runs"], 3)
            self.assertIn("local JSON only", plan["writes"])
            self.assertFalse((root / "runs").exists())

    def test_search_only_setups_are_refused_in_search_and_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / "dataset.json"
            _dataset(dataset)
            for vendor in ("brave", "serp", "parallel_advanced", "parallel_fast"):
                with self.subTest(vendor=vendor):
                    config = RunnerConfig(dataset_path=dataset, output_dir=root / "runs", vendor_keys=(vendor, "exa_instant"),
                                          trial_count=1, research_mode="search_and_fetch", agent=AgentConfig())
                    with self.assertRaisesRegex(ValueError, f"{vendor} run in search-only mode only"):
                        runner_plan(config)
            for vendor in ("exa_instant", "keenable_pro", "seltz_companies"):
                with self.subTest(vendor=vendor):
                    config = RunnerConfig(dataset_path=dataset, output_dir=root / "runs", vendor_keys=(vendor,),
                                          trial_count=1, research_mode="search_and_fetch", agent=AgentConfig())
                    self.assertEqual(runner_plan(config)["vendors"], [vendor])

    def test_execute_writes_resumable_trial_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dataset = root / "dataset.json"
            _dataset(dataset)
            config = RunnerConfig(
                dataset_path=dataset,
                output_dir=root / "runs",
                vendor_keys=("brave",),
                trial_count=2,
                research_mode="search_only",
                agent=AgentConfig(max_fetches=0, max_fetches_per_turn=None),
            )
            response = json.dumps(
                {
                    "companies": [
                        {
                            "name": "Acme",
                            "domain": "acme.example",
                            "cited_urls": ["https://acme.example/about"],
                            "evidence": [
                                {"url": "https://acme.example/about", "claim": "Founded in 2021"}
                            ],
                        }
                    ]
                }
            )

            def fake_run(question, *, vendor_key, client, config):
                return AgentResult(question, vendor_key, response, "ok", None, 10)

            with patch("harness.runner.run_agent", side_effect=fake_run) as run:
                execute(config, object())
                execute(config, object())
            self.assertEqual(run.call_count, 2)
            paths = sorted((root / "runs").rglob("trial-*.json"))
            self.assertEqual(len(paths), 2)
            artifact = json.loads(paths[0].read_text())
            self.assertEqual(artifact["dataset"]["slug"], "test-dataset")
            self.assertEqual(artifact["parsed_companies"][0]["name"], "Acme")

    def test_a_resume_into_trials_made_with_other_inputs_is_refused_before_any_call(self) -> None:
        changes = {
            "model": lambda config: replace(config, agent=replace(config.agent, model="gpt-6.1-sol")),
            "turn budget": lambda config: replace(config, agent=replace(config.agent, max_turns=6)),
            "answer key": lambda config: config,
        }
        for change, edit in changes.items():
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = _two_question_config(root, ("brave",))
                answer = AgentResult("q", "brave", json.dumps({"companies": []}), "ok", None, 10)
                with patch("harness.runner.run_agent", return_value=answer):
                    execute(config, object())
                if change == "answer key":
                    payload = json.loads(config.dataset_path.read_text())
                    payload["cases"][0]["gold"][0]["domain"] = "acme.test"
                    payload["content_sha256"] = content_sha256(payload)
                    config.dataset_path.write_text(json.dumps(payload))
                saved = {path: path.read_text() for path in (root / "runs").rglob("trial-*.json")}
                with patch("harness.runner.run_agent") as run, self.assertRaisesRegex(ValueError, "new --out-dir"):
                    execute(edit(config), object())
                run.assert_not_called()
                self.assertEqual({path: path.read_text() for path in saved}, saved)

    def test_search_only_rejects_fetch_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            dataset = Path(temporary) / "dataset.json"
            _dataset(dataset)
            with self.assertRaisesRegex(ValueError, "max_fetches=0"):
                runner_plan(
                    RunnerConfig(
                        dataset_path=dataset,
                        vendor_keys=("brave",),
                        research_mode="search_only",
                    )
                )

    def test_no_search_setup_answers_without_tools(self) -> None:
        client = FakeClient([FakeResponse({"companies": []})])
        result = run_agent("Find companies", vendor_key="no_search", client=client, config=AgentConfig())
        self.assertEqual(result.status, "ok")
        self.assertNotIn("tools", client.responses.requests[0])

    def test_credit_errors_stop_a_tool_but_an_outage_does_not(self) -> None:
        failures = {
            "brave": (402, "HTTP 402: out of credit"),
            "tavily_basic": (432, "HTTP 432: plan limit exceeded"),
            "serp": (503, "HTTP 503: unavailable"),
        }

        def failing_search(vendor_key, query, *, max_results):
            status, error = failures[vendor_key]
            return VendorCall("error", 1, {}, {}, error, [{"attempt": 1, "status_code": status}], 0.0, hits=[])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _two_question_config(root, tuple(failures))
            with patch("harness.agent.search", side_effect=failing_search):
                summary = execute(config, SearchThenAnswerClient())
            ran = {vendor: len(list((root / "runs").rglob(f"search_only/{vendor}/*/trial-*.json"))) for vendor in failures}
        self.assertEqual(ran, {"brave": 1, "tavily_basic": 1, "serp": 2})
        by_vendor = {row["vendor"]: row for row in summary["vendors"]}
        self.assertEqual([by_vendor[v]["complete"] for v in failures], [False, False, True])
        self.assertIn("q-1", by_vendor["brave"]["stopped"])

    def test_a_model_failure_stops_the_tool_and_the_resumed_run_retries_it(self) -> None:
        class DeadModel(RawResponses):
            def __init__(self) -> None:
                self.responses = self

            def create(self, **request: object) -> None:
                raise ConnectionError("model provider unreachable")

        found = VendorCall("ok", 1, {}, {}, None, [{"attempt": 1, "status_code": 200}], 0.005, hits=[])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = _two_question_config(root, ("brave",))
            first = execute(config, DeadModel())
            with patch("harness.agent.search", return_value=found):
                second = execute(config, SearchThenAnswerClient())
            statuses = sorted(json.loads(path.read_text())["result"]["status"] for path in (root / "runs").rglob("trial-*.json"))
        self.assertEqual((first["vendors"][0]["complete"], second["vendors"][0]["complete"]), (False, True))
        self.assertEqual(statuses, ["ok", "ok"])


class BlockedReadTest(unittest.TestCase):
    """A page read failed ends the trial; a resume asks it again, three tries at most."""

    def _fetch_then_answer(self) -> FakeClient:
        return FakeClient([
            FakeResponse({}, [{"type": "function_call", "name": "web_search", "call_id": "s1",
                               "arguments": json.dumps({"query": "x"})}]),
            FakeResponse({}, [{"type": "function_call", "name": "web_fetch", "call_id": "f1",
                               "arguments": json.dumps({"url": "https://a.test/page"})}]),
            FakeResponse({"companies": []}),
        ])

    def test_a_page_read_failed_on_our_side_ends_the_trial(self) -> None:
        hit = VendorCall("ok", 5, {}, {}, None, [], 0.005, hits=[{"url": "https://a.test/page"}])
        refused = VendorCall("error", 0, {}, None, "PageBlocked: page read failed (HTTP 403): x", [], 0.0)
        missing = VendorCall("error", 0, {}, None, "RuntimeError: browser fetch returned HTTP 404", [], 0.0)
        cases = {  # setup, read result, status, our_failure
            "blocked status": ("brave", refused, "error", "page read failed"),
            "page missing": ("brave", missing, "ok", None),
            "vendor fetch, same error": ("exa_instant", refused, "ok", None),
        }
        for case, (vendor_key, read, status, our_failure) in cases.items():
            with self.subTest(case=case):
                with patch("harness.agent.search", return_value=hit), patch("harness.agent.fetch", return_value=read):
                    result = run_agent("Find companies", vendor_key=vendor_key, client=self._fetch_then_answer(),
                                       config=AgentConfig())
                self.assertEqual((result.status, result.our_failure, result.stop_reason), (status, our_failure, None))

    def test_a_resume_asks_the_trial_again_up_to_three_tries(self) -> None:
        refused = AgentResult("q", "brave", None, "error", "ReaderBlocked: x", 10, our_failure="page read failed")
        answered = AgentResult("q", "brave", json.dumps({"companies": []}), "ok", None, 10)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = replace(_two_question_config(root, ("brave",)), dataset_path=root / "one.json")
            _dataset(config.dataset_path, case_count=1)
            attempts = []
            for run in range(4):
                with patch("harness.runner.run_agent", return_value=refused) as agent:
                    execute(config, object())
                path = next((root / "runs").rglob("trial-*.json"))
                attempts.append((agent.call_count, json.loads(path.read_text())["our_failure_attempts"]))
            self.assertEqual(attempts, [(1, 1), (1, 2), (1, 3), (0, 3)])
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = replace(_two_question_config(root, ("brave",)), dataset_path=root / "one.json")
            _dataset(config.dataset_path, case_count=1)
            for result in (refused, answered, refused):
                with patch("harness.runner.run_agent", return_value=result):
                    execute(config, object())
            artifact = json.loads(next((root / "runs").rglob("trial-*.json")).read_text())
            self.assertEqual((artifact["result"]["status"], artifact["our_failure_attempts"]), ("ok", 1))


def _two_question_config(root: Path, vendors: tuple[str, ...]) -> RunnerConfig:
    dataset = root / "dataset.json"
    _dataset(dataset, case_count=2)
    return RunnerConfig(
        dataset_path=dataset,
        output_dir=root / "runs",
        vendor_keys=vendors,
        trial_count=1,
        research_mode="search_only",
        agent=AgentConfig(max_fetches=0, max_fetches_per_turn=None),
    )


class ObjectiveSearchTest(unittest.TestCase):
    def test_parallel_agent_writes_objective_and_search_query(self) -> None:
        tool_call = [{
            "type": "function_call", "name": "web_search", "call_id": "call-1",
            "arguments": json.dumps({"objective": "Find YC fintech companies.", "search_query": "YC fintech"}),
        }]
        vendor_call = VendorCall("ok", 5, {}, {}, None, [], 0.005, hits=[])
        for vendor_key in ("parallel_advanced", "parallel_fast"):
            with self.subTest(vendor=vendor_key):
                client = FakeClient([FakeResponse({}, tool_call), FakeResponse({"companies": []})])
                with patch("harness.agent.search", return_value=vendor_call) as search_mock:
                    result = run_agent("Find companies", vendor_key=vendor_key, client=client, config=AgentConfig())
                self.assertEqual(result.status, "ok", result.error)
                tool = client.responses.requests[0]["tools"][0]
                self.assertEqual(tool["parameters"]["required"], ["objective", "search_query"])
                search_mock.assert_called_once_with(
                    vendor_key, "YC fintech", max_results=AgentConfig().max_results,
                    objective="Find YC fintech companies.",
                )
                self.assertEqual(result.searches[0].query, "YC fintech")
                self.assertEqual(result.objective_fallbacks, [])
        client = FakeClient([FakeResponse({"companies": []})])
        run_agent("Find companies", vendor_key="brave", client=client, config=AgentConfig())
        self.assertEqual(client.responses.requests[0]["tools"][0]["parameters"]["required"], ["query"])

    def test_parallel_agent_writes_fetch_objective_other_tools_use_question(self) -> None:
        search_hit = VendorCall("ok", 5, {}, {}, None, [], 0.005, hits=[{"url": "https://a.test/page"}])
        page = VendorCall("ok", 5, {}, {}, None, [], 0.001)
        cases = (
            ("parallel_advanced", {"objective": "Find X.", "search_query": "x"},
             {"url": "https://a.test/page", "objective": "Funding round size for X."}, "Funding round size for X."),
            ("parallel_fast", {"objective": "Find X.", "search_query": "x"},
             {"url": "https://a.test/page", "objective": ""}, "Find companies"),
            ("exa_deep", {"query": "x"}, {"url": "https://a.test/page"}, "Find companies"),
        )
        for vendor_key, search_args, fetch_args, expected in cases:
            with self.subTest(vendor=vendor_key):
                client = FakeClient([
                    FakeResponse({}, [{"type": "function_call", "name": "web_search", "call_id": "s1",
                                       "arguments": json.dumps(search_args)}]),
                    FakeResponse({}, [{"type": "function_call", "name": "web_fetch", "call_id": "f1",
                                       "arguments": json.dumps(fetch_args)}]),
                    FakeResponse({"companies": []}),
                ])
                with (
                    patch("harness.agent.search", return_value=search_hit),
                    patch("harness.agent.fetch", return_value=page) as fetch_mock,
                ):
                    result = run_agent("Find companies", vendor_key=vendor_key, client=client, config=AgentConfig())
                self.assertEqual(result.status, "ok", result.error)
                fetch_mock.assert_called_once_with(vendor_key, "https://a.test/page", objective=expected)
                self.assertEqual(
                    client.responses.requests[0]["tools"][1]["parameters"]["required"],
                    ["url", "objective"] if vendor_key.startswith("parallel_") else ["url"],
                )
                if vendor_key == "parallel_fast":  # empty fetch objective: flagged and stored with the run
                    self.assertEqual(result.objective_fallbacks, [{
                        "tool": "web_fetch", "turn_index": 2, "call_index": 1,
                        "target": "https://a.test/page", "stand_in": "question",
                    }])
                    self.assertEqual(result.raw_model_payload()["objective_fallbacks"], result.objective_fallbacks)
                else:
                    self.assertEqual(result.objective_fallbacks, [])
                    self.assertNotIn("objective_fallbacks", result.raw_model_payload())


class TurnLimitTest(unittest.TestCase):
    def test_a_search_over_the_turn_limit_is_told_to_come_back_and_what_is_left(self) -> None:
        searches = [{"type": "function_call", "name": "web_search", "call_id": f"call-{n}",
                     "arguments": json.dumps({"query": f"q{n}"})} for n in (1, 2, 3)]
        client = FakeClient([FakeResponse({}, searches), FakeResponse({"companies": []})])
        vendor_call = VendorCall("ok", 5, {}, {}, None, [], 0.005, hits=[])
        with patch("harness.agent.search", return_value=vendor_call):
            result = run_agent("Find companies", vendor_key="brave", client=client, config=AgentConfig(max_fetches=0))
        self.assertEqual(result.status, "ok", result.error)
        self.assertEqual(len(result.searches), 2)
        sent = client.responses.requests[1]["input"]
        self.assertIn(
            {"role": "system", "content": "Budget: 8 turns, the last one only for the answer; 14 searches, at most 2 "
             "in one turn. A call over the per-turn limit does not run; make it again in a later turn."},
            sent,
        )
        refused = next(item for item in sent if item.get("type") == "function_call_output" and item["call_id"] == "call-3")
        self.assertEqual(json.loads(refused["output"]), {
            "error": "not run: at most 2 searches run in one turn; make this call again in a later turn",
            "searches_left": 12, "turns_left_for_tools": 6,
        })

    def test_on_the_last_turn_that_can_search_a_refused_call_is_told_to_answer_next(self) -> None:
        searches = [{"type": "function_call", "name": "web_search", "call_id": f"call-{n}",
                     "arguments": json.dumps({"query": f"q{n}"})} for n in (1, 2, 3)]
        client = FakeClient([FakeResponse({}, searches), FakeResponse({"companies": []})])
        vendor_call = VendorCall("ok", 5, {}, {}, None, [], 0.005, hits=[])
        with patch("harness.agent.search", return_value=vendor_call):
            run_agent("Find companies", vendor_key="brave", client=client, config=AgentConfig(max_turns=2, max_fetches=0))
        sent = client.responses.requests[1]["input"]
        refused = next(item for item in sent if item.get("type") == "function_call_output" and item["call_id"] == "call-3")
        self.assertEqual(json.loads(refused["output"]), {
            "error": "not run: at most 2 searches run in one turn; no later turn can call tools; answer next turn",
            "searches_left": 12, "turns_left_for_tools": 0,
        })


class FinalAnswerTest(unittest.TestCase):
    def test_the_answer_is_every_message_not_labelled_commentary(self) -> None:
        answer = json.dumps({"companies": [{"name": "Acme", "domain": "acme.example", "cited_urls": [], "evidence": []}]})
        cases = {
            "commentary before the answer": [final_answer("Checking the funding evidence.", "commentary"),
                                             final_answer(answer)],
            "a model that sends no phase": [final_answer(answer, None)],
        }
        vendor_call = VendorCall("ok", 5, {}, {}, None, [], 0.005, hits=[])
        for case, last_turn in cases.items():
            with self.subTest(case=case):
                client = FakeClient([
                    FakeResponse({}, [{"type": "function_call", "name": "web_search", "call_id": "call-1",
                                       "arguments": json.dumps({"query": "acme"})}]),
                    FakeResponse({}, last_turn),
                ])
                with patch("harness.agent.search", return_value=vendor_call):
                    result = run_agent("Find companies", vendor_key="brave", client=client,
                                       config=AgentConfig(max_fetches=0))
                self.assertEqual(result.status, "ok", result.error)
                self.assertEqual([company.name for company in parse_company_set(result.final_response)], ["Acme"])


class SearchThenAnswerClient(RawResponses):
    """Searches once, then answers after it sees the search result; safe to share across threads."""

    def __init__(self) -> None:
        self.responses = self

    def create(self, **request: object) -> FakeResponse:
        searched = any(isinstance(item, dict) and item.get("type") == "function_call_output" for item in request["input"])
        if searched:
            return FakeResponse({"companies": []})
        return FakeResponse({}, [{
            "type": "function_call", "name": "web_search", "call_id": "call-1",
            "arguments": json.dumps({"query": "company query"}),
        }])


class FakeUsage:
    input_tokens = 100
    input_tokens_details = None
    output_tokens = 20


class FakeResponse:
    def __init__(self, payload: dict, output: list[dict] | None = None) -> None:
        self.output = output or [final_answer(json.dumps(payload))]
        self.usage = FakeUsage()

    @property
    def output_text(self) -> str:
        """As the SDK builds it: every message's text joined, commentary included."""
        return "".join(part["text"] for item in self.output if item["type"] == "message" for part in item["content"])

    def model_dump(self, **_: object) -> dict:
        return {"model": "gpt-5.6-sol", "output": self.output}


def final_answer(text: str, phase: str | None = "final_answer") -> dict:
    """A message item as the Responses API returns it; `phase` None leaves the field out, as the SDK dump does."""
    item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    return item if phase is None else {**item, "phase": phase}


class FakeResponses(RawResponses):
    def __init__(self, responses: list[FakeResponse] | None = None) -> None:
        self.requests: list[dict] = []
        self.responses = list(responses or [])

    def create(self, **request: object) -> FakeResponse:
        self.requests.append(request)
        return self.responses.pop(0) if self.responses else FakeResponse({"companies": []})


class FakeClient:
    def __init__(self, responses: list[FakeResponse] | None = None) -> None:
        self.responses = FakeResponses(responses)


class ServedModelPricingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = AgentConfig(
            model="gpt-5.6-sol",
            model_input_usd_per_million=5.0,
            model_cached_input_usd_per_million=0.5,
            model_cache_write_usd_per_million=6.25,
            model_output_usd_per_million=30.0,
        )

    def test_each_response_is_priced_at_the_model_that_served_it(self) -> None:
        responses = [
            {"model": "gpt-6.1-sol", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}},
            {"model": "gpt-5.6-sol", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}},
        ]
        self.assertEqual(model_cost_from_responses(self.config, responses), 7.0)

    def test_a_served_model_without_a_list_price_is_rejected(self) -> None:
        responses = [{"model": "gpt-9-unknown", "usage": {"input_tokens": 1, "output_tokens": 0}}]
        with self.assertRaises(ValueError):
            model_cost_from_responses(self.config, responses)


if __name__ == "__main__":
    unittest.main()
