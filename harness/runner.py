"""File-backed orchestration for the multi-turn company-search benchmark."""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent import (
    PROTOCOL_VERSION,
    AgentConfig,
    model_cost_from_responses,
    result_manifest,
    run_agent,
)
from .answer_parser import parse_company_set
from .dataset import load_artifact
from .model_client import required_model_env
from .search_tools import (
    VENDORS,
    assert_mode_allowed,
    capability_inventory,
    required_env,
    search,
    validate_vendor_keys,
)

RESEARCH_MODES = ("search_and_fetch", "search_only")
# A trial whose page read failed is asked again on resume, up to this many tries in all.
OUR_FAILURE_ATTEMPTS = 3


@dataclass(frozen=True)
class RunnerConfig:
    dataset_path: Path
    output_dir: Path = Path("runs")
    vendor_keys: tuple[str, ...] = tuple(VENDORS)
    trial_count: int = 3
    vendor_concurrency: int = 11
    trial_concurrency: int = 3
    query_offset: int = 0
    query_limit: int | None = None
    research_mode: str = "search_and_fetch"
    retry_errors: bool = False
    agent: AgentConfig = AgentConfig()
    case_keys: tuple[str, ...] | None = None
    latency: bool = False

    def validate(self) -> None:
        if not self.dataset_path.exists():
            raise ValueError(f"dataset does not exist: {self.dataset_path}")
        if not self.vendor_keys:
            raise ValueError("at least one vendor is required")
        if len(self.vendor_keys) != len(set(self.vendor_keys)):
            raise ValueError("vendor keys must be unique")
        validate_vendor_keys(self.vendor_keys)
        assert_mode_allowed(self.vendor_keys, self.research_mode)
        if self.trial_count <= 0:
            raise ValueError("trial_count must be positive")
        if self.vendor_concurrency <= 0 or self.trial_concurrency <= 0:
            raise ValueError("concurrency values must be positive")
        if self.query_offset < 0:
            raise ValueError("query_offset cannot be negative")
        if self.query_limit is not None and self.query_limit <= 0:
            raise ValueError("query_limit must be positive when supplied")
        if self.research_mode not in RESEARCH_MODES:
            raise ValueError(f"research_mode must be one of {RESEARCH_MODES}")
        if self.research_mode == "search_only" and self.agent.max_fetches != 0:
            raise ValueError("search_only mode requires max_fetches=0")
        if self.research_mode == "search_and_fetch" and self.agent.max_fetches <= 0:
            raise ValueError("search_and_fetch mode requires max_fetches > 0")
        self.agent.validate()
        if self.latency and (self.trial_count != 1 or self.vendor_concurrency != 1 or self.trial_concurrency != 1):
            raise ValueError("latency pass runs one trial, one setup and one item at a time")


def _selected_cases(config: RunnerConfig) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    payload, _ = load_artifact(config.dataset_path)
    cases = list(payload["cases"])
    if config.query_offset >= len(cases):
        raise ValueError("query_offset must be smaller than the dataset")
    end = None if config.query_limit is None else config.query_offset + config.query_limit
    selected = cases[config.query_offset:end]
    if config.case_keys is not None:
        missing = set(config.case_keys) - {case["case_key"] for case in selected}
        if missing:
            raise ValueError(f"case keys not in the selection: {sorted(missing)}")
        selected = [case for case in selected if case["case_key"] in config.case_keys]
    if not selected:
        raise ValueError("query selection is empty")
    return payload, selected


def runner_plan(config: RunnerConfig) -> dict[str, Any]:
    config.validate()
    payload, cases = _selected_cases(config)
    return {
        "mode": "offline-dry-run",
        "dataset_slug": payload["dataset"]["slug"],
        "dataset_sha256": payload["content_sha256"],
        "dataset_path": str(config.dataset_path),
        "output_dir": str(config.output_dir),
        "vendors": list(config.vendor_keys),
        "research_mode": config.research_mode,
        "question_count": len(cases),
        "trial_count": config.trial_count,
        "planned_agent_runs": len(config.vendor_keys) * len(cases) * config.trial_count,
        "agent": asdict(config.agent),
        "concurrency": {
            "vendor_workers": min(config.vendor_concurrency, len(config.vendor_keys)),
            "trial_workers_per_vendor": min(config.trial_concurrency, config.trial_count),
            "questions_per_vendor": "sequential",
        },
        "native_tools": {
            "openai_web_search": False,
            "openai_web_fetch": False,
            "vendor_search": True,
            "fetch_enabled": config.research_mode == "search_and_fetch",
        },
        "capabilities": capability_inventory(),
        "required_env_when_executed": [
            *required_model_env(),
            *required_env(config.vendor_keys),
        ],
        "writes": "local JSON only; paid calls require --execute --confirm-paid",
    }


def _artifact_path(
    config: RunnerConfig,
    dataset_slug: str,
    vendor_key: str,
    case_key: str,
    trial_index: int,
) -> Path:
    return (
        config.output_dir
        / dataset_slug
        / config.research_mode
        / vendor_key
        / case_key
        / f"trial-{trial_index}.json"
    )


def _completed_trials(
    config: RunnerConfig, dataset: dict[str, Any], cases: list[dict[str, Any]],
) -> set[Path]:
    receipt = {"slug": dataset["dataset"]["slug"], "content_sha256": dataset["content_sha256"]}
    agent = {
        name: value for name, value in asdict(config.agent).items()
        if not name.endswith("_usd_per_million")
    }
    complete = set()
    for vendor in config.vendor_keys:
        for case in cases:
            for trial in range(1, config.trial_count + 1):
                path = _artifact_path(config, receipt["slug"], vendor, case["case_key"], trial)
                if not path.is_file():
                    continue
                try:
                    artifact = json.loads(path.read_text())
                    result = artifact["result"]
                    status = result["status"]
                    protocol = result["raw_model_response"]["protocol_version"]
                    saved_agent = {
                        name: value for name, value in artifact["agent_config"].items()
                        if not name.endswith("_usd_per_million")
                    }
                except (OSError, KeyError, AttributeError, TypeError, json.JSONDecodeError) as exc:
                    raise ValueError(f"cannot resume from unreadable trial {path}; use a new --out-dir") from exc
                if (artifact["dataset"] != receipt or saved_agent != agent or protocol != PROTOCOL_VERSION
                        or bool(artifact.get("latency")) != config.latency):
                    raise ValueError(f"trial {path} used different run inputs; use a new --out-dir")
                if result.get("our_failure"):
                    # Asked again on resume until OUR_FAILURE_ATTEMPTS tries were blocked; then left unscored.
                    if int(artifact.get("our_failure_attempts") or 1) >= OUR_FAILURE_ATTEMPTS:
                        complete.add(path)
                elif not result.get("stop_reason") and (status == "ok" or (status == "error" and not config.retry_errors)):
                    complete.add(path)
    return complete


def _blocked_attempts(path: Path) -> int:
    """How many earlier tries of this trial ended with a page read failed."""
    if not path.is_file():
        return 0
    artifact = json.loads(path.read_text())
    return int(artifact.get("our_failure_attempts") or (1 if artifact["result"].get("our_failure") else 0))


def _reprice_saved(path: Path, agent: AgentConfig) -> None:
    artifact = json.loads(path.read_text())
    result = artifact["result"]
    cost = model_cost_from_responses(agent, result["raw_model_response"]["responses"])
    if result["model_cost_usd"] == cost:
        return
    result["model_cost_usd"] = cost
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(artifact, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)


def _run_trial(
    *,
    client: Any,
    config: RunnerConfig,
    dataset: dict[str, Any],
    case: dict[str, Any],
    vendor_key: str,
    trial_index: int,
    complete: set[Path],
) -> dict[str, Any]:
    path = _artifact_path(
        config,
        dataset["dataset"]["slug"],
        vendor_key,
        case["case_key"],
        trial_index,
    )
    if path in complete:
        _reprice_saved(path, config.agent)
        return {"status": "skipped", "path": str(path)}
    blocked_before = _blocked_attempts(path)
    result = run_agent(
        case["question"], vendor_key=vendor_key, client=client, config=config.agent
    )
    parsed: list[dict[str, Any]] = []
    parse_error: str | None = None
    if result.status == "ok":
        try:
            parsed = [asdict(company) for company in parse_company_set(result.final_response)]
        except ValueError as exc:
            parse_error = str(exc)
    artifact = {
        "schema_version": "multi-turn-company-search-run-v1",
        "dataset": {
            "slug": dataset["dataset"]["slug"],
            "content_sha256": dataset["content_sha256"],
        },
        "research_mode": config.research_mode,
        "vendor_key": vendor_key,
        "vendor": VENDORS[vendor_key].public_dict(),
        "case": {
            "case_key": case["case_key"],
            "question": case["question"],
            "gold": case["gold"],
        },
        "trial_index": trial_index,
        "agent_config": asdict(config.agent),
        "latency": config.latency,
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "result": result_manifest(result),
        "parsed_companies": parsed,
        "parse_error": parse_error,
        # Earlier tries of this trial that ended with a page read failed, plus this one if it did.
        "our_failure_attempts": blocked_before + (1 if result.our_failure else 0),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(artifact, indent=2, ensure_ascii=False) + "\n")
    temporary.replace(path)
    return {"status": result.status, "path": str(path), "parse_error": parse_error, "stop_reason": result.stop_reason}


def execute(config: RunnerConfig, client: Any) -> dict[str, Any]:
    """Execute configured paid calls and persist only local JSON artifacts.

    A tool keeps running through failed questions, which are saved and score zero. It stops when a failure
    would repeat on every later trial: its key refused or its account out of credit, or the model call
    failing (our side, never the tool's miss). The tool is then reported incomplete with the reason, the
    board refuses to build, and a resumed run retries the stopped trials."""
    config.validate()
    dataset, cases = _selected_cases(config)
    complete = _completed_trials(config, dataset, cases)

    def run_vendor(vendor_key: str) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        if config.latency and VENDORS[vendor_key].web_search and any(
            _artifact_path(config, dataset["dataset"]["slug"], vendor_key, case["case_key"], 1) not in complete
            for case in cases
        ):
            search(vendor_key, "company search warm-up", max_results=config.agent.max_results,
                   objective=cases[0]["question"])
        stopped: str | None = None
        for case in cases:
            with ThreadPoolExecutor(
                max_workers=min(config.trial_concurrency, config.trial_count)
            ) as pool:
                futures = [
                    pool.submit(
                        _run_trial,
                        client=client,
                        config=config,
                        dataset=dataset,
                        case=case,
                        vendor_key=vendor_key,
                        trial_index=trial_index,
                        complete=complete,
                    )
                    for trial_index in range(1, config.trial_count + 1)
                ]
                question_results = [future.result() for future in as_completed(futures)]
            results.extend(question_results)
            reasons = sorted({row["stop_reason"] for row in question_results if row.get("stop_reason")})
            if reasons:
                stopped = f"stopped on {case['case_key']}: {', '.join(reasons)}"
                break
        return {"vendor": vendor_key, "results": results, "complete": stopped is None, "stopped": stopped}

    with ThreadPoolExecutor(
        max_workers=min(config.vendor_concurrency, len(config.vendor_keys))
    ) as pool:
        futures = [pool.submit(run_vendor, key) for key in config.vendor_keys]
        vendors = [future.result() for future in as_completed(futures)]
    return {
        "dataset_slug": dataset["dataset"]["slug"],
        "research_mode": config.research_mode,
        "vendors": sorted(vendors, key=lambda row: row["vendor"]),
    }
