"""Plan or explicitly execute the file-backed company-search benchmark."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from dotenv import load_dotenv

from .agent import MODEL_LIST_PRICES, AgentConfig
from .latency import unmarked_trials, write_report
from . import model_client
from .model_client import build_openai_client
from .runner import RESEARCH_MODES, RunnerConfig, execute, runner_plan
from .search_tools import DEFAULT_VENDOR_KEYS, VENDORS, validate_vendor_keys


ROOT = Path(__file__).resolve().parents[1]


def _csv(raw: str) -> tuple[str, ...]:
    values = tuple(part.strip() for part in raw.split(",") if part.strip())
    validate_vendor_keys(values)
    return values


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path)
    parser.add_argument("--out-dir", type=Path, help="output folder (default runs); required with --latency and --summary-only")
    parser.add_argument("--vendors", default=",".join(DEFAULT_VENDOR_KEYS))
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--vendor-concurrency", type=int, default=11)
    parser.add_argument("--trial-concurrency", type=int, default=3)
    parser.add_argument("--query-offset", type=int, default=0)
    parser.add_argument("--query-limit", type=int)
    parser.add_argument("--research-mode", choices=RESEARCH_MODES, default="search_and_fetch")
    parser.add_argument("--model", default="gpt-5.6-sol")
    parser.add_argument("--reasoning-effort", default="medium")
    parser.add_argument("--max-turns", type=int, default=8)
    parser.add_argument("--max-searches", type=int, default=14)
    parser.add_argument("--max-searches-per-turn", type=int, default=2)
    parser.add_argument("--max-results", type=int, default=10)
    parser.add_argument("--max-fetches", type=int, default=14)
    parser.add_argument("--max-fetches-per-turn", type=int, default=2)
    parser.add_argument("--max-output-tokens", type=int, default=6000)
    parser.add_argument("--model-input-usd-per-million", type=float)
    parser.add_argument("--model-cached-input-usd-per-million", type=float)
    parser.add_argument("--model-cache-write-usd-per-million", type=float)
    parser.add_argument("--model-output-usd-per-million", type=float)
    parser.add_argument("--retry-errors", action="store_true")
    parser.add_argument("--case-keys", help="comma-separated case keys (item ids) to run")
    parser.add_argument(
        "--latency",
        action="store_true",
        help="latency pass: forces --trials 1 --vendor-concurrency 1 --trial-concurrency 1, warm-up per setup, writes latency.md/json",
    )
    parser.add_argument(
        "--summary-only",
        action="store_true",
        help="rebuild latency.md/json from an existing --out-dir and exit",
    )
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm-paid", action="store_true")
    args = parser.parse_args()
    if args.summary_only:
        if args.out_dir is None:
            parser.error("--summary-only needs an explicit --out-dir")
        write_report(args.out_dir.resolve())
        return 0
    if args.dataset is None:
        parser.error("--dataset is required")
    if args.latency:
        if args.out_dir is None:
            parser.error("--latency needs its own --out-dir; latency artifacts must not share a folder with accuracy trials")
        if unmarked_trials(args.out_dir.resolve()):
            parser.error(f"--out-dir {args.out_dir} holds accuracy trials without the latency marker; use a new folder")
        args.trials = 1
        args.vendor_concurrency = 1
        args.trial_concurrency = 1
    given = (
        args.model_input_usd_per_million,
        args.model_cached_input_usd_per_million,
        args.model_cache_write_usd_per_million,
        args.model_output_usd_per_million,
    )
    if all(price is None for price in given):
        if args.model not in MODEL_LIST_PRICES:
            parser.error(
                f"no list price for model {args.model!r}: pass all four --model-*-usd-per-million prices"
            )
        prices = MODEL_LIST_PRICES[args.model]
    elif any(price is None for price in given):
        parser.error("pass all four --model-*-usd-per-million prices, or none to use the model's list price")
    else:
        prices = given

    env_file = args.env_file or (ROOT / ".env.local")
    load_dotenv(env_file)
    if not args.env_file:
        load_dotenv(ROOT / ".env")

    vendors = _csv(args.vendors)
    native = [key for key in vendors if key in VENDORS and VENDORS[key].native_search]
    if native and args.latency:
        parser.error(f"{', '.join(native)} search inside the model call: no per-search latency to measure")
    if native and model_client.provider() != "openai":
        parser.error(f"{', '.join(native)} need the OpenAI API: set OPENAI_API_KEY and no AZURE_OPENAI_* variables")
    agent = AgentConfig(
        model=args.model,
        reasoning_effort=args.reasoning_effort,
        max_turns=args.max_turns,
        max_searches=args.max_searches,
        max_results=args.max_results,
        max_searches_per_turn=args.max_searches_per_turn,
        max_fetches=0 if args.research_mode == "search_only" else args.max_fetches,
        max_fetches_per_turn=(
            None if args.research_mode == "search_only" else args.max_fetches_per_turn
        ),
        max_output_tokens=args.max_output_tokens,
        model_input_usd_per_million=prices[0],
        model_cached_input_usd_per_million=prices[1],
        model_cache_write_usd_per_million=prices[2],
        model_output_usd_per_million=prices[3],
    )
    config = RunnerConfig(
        dataset_path=args.dataset.resolve(),
        output_dir=(args.out_dir or Path("runs")).resolve(),
        vendor_keys=vendors,
        trial_count=args.trials,
        vendor_concurrency=args.vendor_concurrency,
        trial_concurrency=args.trial_concurrency,
        query_offset=args.query_offset,
        query_limit=args.query_limit,
        research_mode=args.research_mode,
        retry_errors=args.retry_errors,
        agent=agent,
        case_keys=tuple(args.case_keys.split(",")) if args.case_keys else None,
        latency=args.latency,
    )
    plan = runner_plan(config)
    print(json.dumps(plan, indent=2))
    if not args.execute:
        return 0
    if not args.confirm_paid:
        parser.error("paid execution requires both --execute and --confirm-paid")

    missing = [name for name in plan["required_env_when_executed"] if not os.getenv(name, "").strip()]
    if missing:
        parser.error(f"missing environment variables: {', '.join(missing)}")

    client = build_openai_client()
    result = execute(config, client)
    if args.latency:
        write_report(config.output_dir)
    print(json.dumps(result, indent=2))
    return 0 if all(row["complete"] for row in result["vendors"]) else 3


if __name__ == "__main__":
    raise SystemExit(main())
