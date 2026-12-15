"""Scores saved run files against ground truth and builds the board."""

from __future__ import annotations

import argparse
import json
import statistics
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from harness.dataset import normalize_company_name
from harness.search_tools import assert_mode_allowed


QUALITY_METRICS = ("precision", "recall", "f1", "exact_set_accuracy")


def _domain(value: Any) -> str:
    raw = str(value or "").strip().casefold()
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    return (parsed.hostname or "").removeprefix("www.").rstrip(".")


def _name(value: Any) -> str:
    """Match names with accents folded, so Jüsto and Justo agree; entity keys keep the dataset's own form."""
    folded = unicodedata.normalize("NFKD", str(value or ""))
    return normalize_company_name("".join(c for c in folded if not unicodedata.combining(c)))


def _gold_lookup(gold: list[dict[str, Any]]) -> tuple[set[str], dict[str, str]]:
    identities: set[str] = set()
    lookup: dict[str, str] = {}
    for member in gold:
        identity = str(member["entity_key"])
        identities.add(identity)
        domain = _domain(member.get("domain"))
        if domain:
            lookup[f"domain:{domain}"] = identity
        for name in [member.get("name"), *(member.get("aliases") or [])]:
            normalized = _name(name)
            if normalized:
                lookup[f"name:{normalized}"] = identity
    return identities, lookup


def score_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    """Score one immutable trial artifact without model or network calls."""
    gold, lookup = _gold_lookup(artifact["case"]["gold"])
    predicted: set[str] = set()
    supported = 0
    if artifact.get("result", {}).get("status") == "ok" and not artifact.get("parse_error"):
        for index, company in enumerate(artifact.get("parsed_companies") or []):
            domain_key = f"domain:{_domain(company.get('domain'))}"
            name_key = f"name:{_name(company.get('name'))}"
            identity = lookup.get(domain_key) if _domain(company.get("domain")) else None
            identity = identity or lookup.get(name_key) or f"prediction:{index}:{name_key}"
            if identity not in predicted and company.get("cited_urls"):
                supported += 1
            predicted.add(identity)

    true_positive = len(gold & predicted)
    false_positive = len(predicted - gold)
    false_negative = len(gold - predicted)
    precision = true_positive / len(predicted) if predicted else 0.0
    recall = true_positive / len(gold) if gold else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    result = artifact.get("result") or {}
    calls = [*(result.get("searches") or []), *(result.get("fetches") or [])]
    vendor_costs = [row.get("call", {}).get("cost_usd") for row in calls]
    known_vendor_costs = [float(value) for value in vendor_costs if value is not None]
    model_cost = result.get("model_cost_usd")
    total_cost = (
        sum(known_vendor_costs) + float(model_cost)
        if model_cost is not None and len(known_vendor_costs) == len(vendor_costs)
        else None
    )
    return {
        "research_mode": artifact["research_mode"],
        "vendor_key": artifact["vendor_key"],
        "vendor": artifact["vendor"],
        "case_key": artifact["case"]["case_key"],
        "trial_index": int(artifact["trial_index"]),
        "status": result.get("status"),
        "stop_reason": result.get("stop_reason"),
        "our_failure": result.get("our_failure"),
        "our_failure_attempts": int(artifact.get("our_failure_attempts") or (1 if result.get("our_failure") else 0)),
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "exact_set_accuracy": float(false_positive == 0 and false_negative == 0),
        "cited_return_rate": supported / len(predicted) if predicted else 0.0,
        "latency_ms": int(result.get("latency_ms") or 0),
        "model_turn_count": int(result.get("model_turn_count") or 0),
        "cost_usd": total_cost,
    }


# Same limit as harness.runner.OUR_FAILURE_ATTEMPTS: tries a trial gets before it is left unscored.
OUR_FAILURE_ATTEMPTS = 3


def load_artifacts(root: Path) -> list[dict[str, Any]]:
    paths = sorted(root.rglob("trial-*.json"))
    if not paths:
        raise ValueError(f"no trial artifacts found beneath {root}")
    artifacts = []
    for path in paths:
        try:
            artifact = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read run artifact {path}: {exc}") from exc
        if artifact.get("schema_version") != "multi-turn-company-search-run-v1":
            raise ValueError(f"unsupported run artifact schema in {path}")
        artifacts.append(artifact)
    return artifacts


def _mean(rows: list[dict[str, Any]], key: str) -> float:
    return statistics.fmean(float(row[key]) for row in rows)


def _percent_summary(values: list[float]) -> dict[str, float]:
    return {
        "mean_pct": round(statistics.fmean(values) * 100, 2),
        "sd_pp": round(statistics.stdev(values) * 100, 2) if len(values) > 1 else 0.0,
    }


def _assert_complete(
    grouped: dict[tuple[str, str], list[dict[str, Any]]], expected_trials: int
) -> None:
    expected_indexes = set(range(1, expected_trials + 1))
    cases: dict[tuple[str, str], set[str]] = {}
    for (mode, vendor), rows in grouped.items():
        indexes = {row["trial_index"] for row in rows}
        if indexes != expected_indexes:
            raise ValueError(
                f"{mode}/{vendor} has trial indexes {sorted(indexes)}; "
                f"expected {sorted(expected_indexes)}"
            )
        per_trial = {
            trial: {row["case_key"] for row in rows if row["trial_index"] == trial}
            for trial in expected_indexes
        }
        first = per_trial[1]
        if not first or any(case_keys != first for case_keys in per_trial.values()):
            raise ValueError(f"{mode}/{vendor} does not have identical cases in every trial")
        identities = [(row["trial_index"], row["case_key"]) for row in rows]
        if len(identities) != len(set(identities)):
            raise ValueError(f"{mode}/{vendor} contains duplicate trial/case artifacts")
        cases[(mode, vendor)] = first
    for mode in sorted({mode for mode, _ in cases}):
        every_case = set().union(*(found for (m, _), found in cases.items() if m == mode))
        short = sorted(
            f"{mode}/{vendor} is missing {len(every_case - found)} of {len(every_case)} questions"
            for (m, vendor), found in cases.items()
            if m == mode and found != every_case
        )
        if short:
            raise ValueError("; ".join(short))


def build_leaderboard(
    artifacts: Iterable[dict[str, Any]], *, expected_trials: int = 3
) -> dict[str, Any]:
    if expected_trials <= 0:
        raise ValueError("expected_trials must be positive")
    artifact_list = list(artifacts)
    receipts = {
        (
            artifact.get("dataset", {}).get("slug"),
            artifact.get("dataset", {}).get("content_sha256"),
        )
        for artifact in artifact_list
    }
    if len(receipts) != 1 or not all(next(iter(receipts), (None, None))):
        raise ValueError("all artifacts must carry one identical dataset slug and content hash")
    dataset_slug, dataset_sha256 = next(iter(receipts))
    protocols = {artifact["result"]["raw_model_response"].get("protocol_version") for artifact in artifact_list}
    if len(protocols) != 1:
        raise ValueError(f"artifacts were made with different agent protocols: {sorted(map(str, protocols))}")
    settings: dict[str, set[str]] = defaultdict(set)
    for artifact in artifact_list:
        agent = {k: v for k, v in (artifact.get("agent_config") or {}).items() if not k.endswith("_usd_per_million")}
        settings[artifact["research_mode"]].add(json.dumps(agent, sort_keys=True))
    mixed = sorted(mode for mode, values in settings.items() if len(values) != 1)
    if mixed:
        raise ValueError(f"setups in {', '.join(mixed)} ran with different agent settings (model, budgets or effort)")
    assert_mode_allowed({a["vendor_key"] for a in artifact_list if a["research_mode"] == "search_and_fetch"},
                        "search_and_fetch")
    scored = [score_artifact(artifact) for artifact in artifact_list]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for row in scored:
        grouped[(row["research_mode"], row["vendor_key"])].append(row)
    if not grouped:
        raise ValueError("no artifacts supplied")
    _assert_complete(grouped, expected_trials)
    stopped = sorted({f"{row['research_mode']}/{row['vendor_key']}" for row in scored if row["stop_reason"]})
    if stopped:
        raise ValueError(f"{', '.join(stopped)} stopped early (tool account or model failure); resume the run first")

    retry = sorted({f"{row['research_mode']}/{row['vendor_key']}" for row in scored
                    if row["our_failure"] and row["our_failure_attempts"] < OUR_FAILURE_ATTEMPTS})
    if retry:
        raise ValueError(f"{', '.join(retry)} have trials to ask again (page read failed); "
                         "resume the run first")

    boards: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (mode, vendor_key), all_rows in grouped.items():
        # Still failed after every try: left out of this setup's score and counted.
        rows = [row for row in all_rows if not row["our_failure"]]
        for trial in range(1, expected_trials + 1):
            if not any(row["trial_index"] == trial for row in rows):
                raise ValueError(f"{mode}/{vendor_key} trial {trial} has no scored answer")
        trial_values = {
            metric: [
                _mean([row for row in rows if row["trial_index"] == trial], metric)
                for trial in range(1, expected_trials + 1)
            ]
            for metric in QUALITY_METRICS
        }
        costs = [row["cost_usd"] for row in rows]
        unpriced = sum(cost is None for cost in costs)
        latencies = sorted(row["latency_ms"] for row in rows)
        p95_index = max(0, int(0.95 * len(latencies) + 0.999999) - 1)
        boards[mode].append(
            {
                "vendor_key": vendor_key,
                "vendor": rows[0]["vendor"],
                "question_count": len({row["case_key"] for row in all_rows}),
                "trial_count": expected_trials,
                "agent_run_count": len(rows),
                "not_measured_run_count": len(all_rows) - len(rows),
                "error_run_count": sum(row["status"] != "ok" for row in rows),
                **{metric: _percent_summary(values) for metric, values in trial_values.items()},
                "cited_return_rate_pct": round(_mean(rows, "cited_return_rate") * 100, 2),
                "median_latency_ms": round(statistics.median(latencies)),
                "p95_latency_ms": latencies[p95_index],
                "mean_model_turn_count": round(_mean(rows, "model_turn_count"), 2),
                "mean_cost_usd": None if unpriced else round(statistics.fmean(costs), 6),
                "unpriced_run_count": unpriced,
            }
        )

    for rows in boards.values():
        rows.sort(
            key=lambda row: (-row["f1"]["mean_pct"], -row["precision"]["mean_pct"], row["vendor_key"])
        )
        for rank, row in enumerate(rows, start=1):
            row["rank"] = rank
    return {
        "schema_version": "multi-turn-company-search-leaderboard-v1",
        "dataset": {"slug": dataset_slug, "content_sha256": dataset_sha256},
        "aggregation": {
            "quality": "mean and sample standard deviation across trial-level question means",
            "expected_trials": expected_trials,
            "standard_deviation_unit": "percentage points",
        },
        "boards": dict(sorted(boards.items())),
    }


def write_leaderboard(payload: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build leaderboard JSON from local company-search trial artifacts.")
    parser.add_argument("--runs", type=Path, default=Path("runs"))
    parser.add_argument("--output", type=Path, default=Path("leaderboard.json"))
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()

    artifacts = load_artifacts(args.runs)
    leaderboard = build_leaderboard(artifacts, expected_trials=args.trials)
    write_leaderboard(leaderboard, args.output)
    print(json.dumps({"artifacts": len(artifacts), "output": str(args.output)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
