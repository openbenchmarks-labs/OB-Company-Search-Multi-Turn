"""Search replay offline: one stored request is sent once per pass."""
import json
import tempfile
import unittest
from pathlib import Path

from harness import search_replay


def _trial(folder: Path, name: str, vendor: str, completed_at: str, searches: list[tuple[str, str | None]]) -> None:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "vendor_key": vendor,
        "completed_at": completed_at,
        "agent_config": {"max_results": 10},
        "result": {"searches": [
            {"query": query, "call": {"raw_request": {"body": {"query": query, "objective": objective}}}}
            for query, objective in searches
        ]},
    }))


class StoredSearches(unittest.TestCase):
    def test_trials_that_open_with_one_search_send_it_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            for trial in (1, 2, 3):
                _trial(source, f"q1/trial-{trial}.json", "exa", f"2026-12-01T10:0{trial}:00+00:00",
                       [("lenders like Brex", None), (f"follow-up {trial}", None)])
            found = search_replay.stored_searches(source, None)
            queries = [row["query"] for row in found["exa"]]
            self.assertEqual(queries, ["lenders like Brex", "follow-up 1", "follow-up 2", "follow-up 3"])
            sent = [found[vendor][index]["query"] for vendor, index in search_replay.schedule(found)]
            self.assertEqual(len(sent), len(set(sent)))
            # the request kept once is dated by its last send, so the 48 h check sees the newest
            self.assertEqual(found["exa"][0]["completed_at"], "2026-12-01T10:03:00+00:00")

    def test_same_query_with_another_objective_or_setup_is_its_own_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp)
            _trial(source, "q1/a/trial-1.json", "parallel", "2026-12-01T10:00:00+00:00",
                   [("lenders", "find lenders"), ("lenders", "find fintech lenders")])
            _trial(source, "q1/b/trial-1.json", "exa", "2026-12-01T10:00:00+00:00", [("lenders", None)])
            found = search_replay.stored_searches(source, None)
            self.assertEqual(len(found["parallel"]), 2)
            self.assertEqual(len(found["exa"]), 1)


if __name__ == "__main__":
    unittest.main()
