"""Replay each setup's stored search requests against its vendor API: no model, no judge, one call in flight.

Usage:
  python -m harness.search_replay --source runs --out replays/<name> [--setups a,b] [--calls-per-setup 20]
  add --execute --confirm-paid to execute; without them only the plan and a list-price estimate are printed.
  python -m harness.search_replay --out replays/<name> --summary-only
"""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from dotenv import load_dotenv

from .latency import median, percentile
from .search_tools import VENDORS, search, validate_vendor_keys

ROOT = Path(__file__).resolve().parents[1]
SOURCE_MIN_AGE = timedelta(hours=48)
WARM_UP_QUERY = "company search warm-up"


def stored_searches(source: Path, vendor_keys: tuple[str, ...] | None) -> dict[str, list[dict[str, Any]]]:
    """Each setup's distinct stored search requests, in trial and turn order. A query and objective are taken once:
    trials of a question often open with the same search, and its second send in the pass could come from the
    vendor's cache. A request kept once carries the latest time it was stored, for the source age check."""
    by_setup: dict[str, list[dict[str, Any]]] = defaultdict(list)
    taken: dict[tuple[str, str, str | None], dict[str, Any]] = {}
    for path in sorted(source.rglob("trial-*.json")):
        artifact = json.loads(path.read_text())
        vendor = artifact["vendor_key"]
        if vendor_keys is not None and vendor not in vendor_keys:
            continue
        for trace in artifact["result"]["searches"]:
            objective = (trace["call"]["raw_request"].get("body") or {}).get("objective")
            key = (vendor, trace["query"], objective)
            if key in taken:
                taken[key]["completed_at"] = max(taken[key]["completed_at"], artifact["completed_at"])
                continue
            taken[key] = {
                "source": str(path),
                "completed_at": artifact["completed_at"],
                "query": trace["query"],
                "objective": objective,
                "max_results": artifact["agent_config"]["max_results"],
                "stored_request": trace["call"]["raw_request"],
            }
            by_setup[vendor].append(taken[key])
    return dict(by_setup)


def check_source_age(setups: dict[str, list[dict[str, Any]]], allow_recent: bool) -> None:
    newest = max(datetime.fromisoformat(r["completed_at"]) for rows in setups.values() for r in rows)
    if datetime.now(timezone.utc) - newest < SOURCE_MIN_AGE and not allow_recent:
        raise ValueError(
            f"source answers are newer than 48 h (newest {newest.isoformat()}): vendor caches may answer; "
            "pass --allow-recent-source to replay anyway"
        )


def _providers(vendors: Iterable[str]) -> dict[str, list[str]]:
    """Group setups by provider: the key's part before the first underscore (parallel_fast, parallel_advanced)."""
    by_provider: dict[str, list[str]] = defaultdict(list)
    for vendor in vendors:
        by_provider[vendor.split("_")[0]].append(vendor)
    return by_provider


def sibling_offsets(vendors: list[str], n: int) -> dict[str, int]:
    """Query offset per setup: the k-th of a provider's S setups is shifted k*n/S queries, so siblings reach
    the same query at least n/S rounds apart (n/2 for the usual pair)."""
    return {v: k * n // len(modes) for modes in _providers(vendors).values() for k, v in enumerate(modes)}


def query_indices(setups: dict[str, list[dict[str, Any]]]) -> dict[str, list[int]]:
    """Per setup, the stored query it sends in each round. A provider's setups share n, its shortest stored list,
    so every sibling sends n queries and starts n/S queries apart."""
    indices: dict[str, list[int]] = {}
    for members in _providers(setups).values():
        n = min(len(setups[v]) for v in members)
        offset = sibling_offsets(members, n)
        for vendor in members:
            indices[vendor] = [(r + offset[vendor]) % n for r in range(n)]
    return indices


def schedule(setups: dict[str, list[dict[str, Any]]]) -> list[tuple[str, int]]:
    """(setup, stored query index) per call: round-robin over setups, rotating who goes first each round."""
    indices = query_indices(setups)
    keys = sorted(indices)
    order: list[tuple[str, int]] = []
    for round_index in range(max(len(ix) for ix in indices.values())):
        shift = round_index % len(keys)
        for vendor in keys[shift:] + keys[:shift]:
            if round_index < len(indices[vendor]):
                order.append((vendor, indices[vendor][round_index]))
    return order


def plan(setups: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    indices = query_indices(setups)
    return {
        "mode": "search-replay-plan",
        "sibling_offsets": {vendor: ix[0] for vendor, ix in sorted(indices.items())},
        "calls_per_setup": {vendor: len(ix) for vendor, ix in sorted(indices.items())},
        "total_calls": sum(len(ix) for ix in indices.values()),
        "list_price_estimate_usd": round(
            sum(len(ix) * (VENDORS[vendor].search_unit_cost_usd or 0.0) for vendor, ix in indices.items()), 4
        ),
        "warm_up_calls": len(setups),
        "writes": "calls.jsonl, summary.md, summary.json under --out",
    }


def _done(calls_path: Path) -> set[tuple[str, int, str]]:
    if not calls_path.is_file():
        return set()
    return {
        (row["vendor"], row["index"], row["source"])
        for row in map(json.loads, calls_path.read_text().splitlines())
    }


def replay(setups: dict[str, list[dict[str, Any]]], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    calls_path = out / "calls.jsonl"
    done = _done(calls_path)
    for vendor, rows in sorted(setups.items()):
        search(vendor, WARM_UP_QUERY, max_results=rows[0]["max_results"], objective=WARM_UP_QUERY)
    with calls_path.open("a") as handle:
        for vendor, index in schedule(setups):
            record = setups[vendor][index]
            if (vendor, index, record["source"]) in done:
                continue
            call = search(
                vendor, record["query"], max_results=record["max_results"], objective=record["objective"]
            )
            handle.write(json.dumps({
                "vendor": vendor,
                "index": index,
                "source": record["source"],
                "query": record["query"],
                "status": call.status,
                "latency_ms": call.latency_ms,
                "error": call.error,
                "attempts": len(call.attempts),
                "cost_usd": call.cost_usd,
                "same_request": call.raw_request == record["stored_request"],
            }) + "\n")
            handle.flush()


def summarize(out: Path) -> list[dict[str, Any]]:
    rows_by_vendor: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for line in (out / "calls.jsonl").read_text().splitlines():
        row = json.loads(line)
        rows_by_vendor[row["vendor"]].append(row)
    summary = []
    for vendor, rows in sorted(rows_by_vendor.items()):
        ok = [row["latency_ms"] for row in rows if row["status"] == "ok"]
        costs = [row["cost_usd"] for row in rows if row["cost_usd"] is not None]
        summary.append({
            "vendor": vendor,
            "calls": len(rows),
            "errors": len(rows) - len(ok),
            "error_rate": round((len(rows) - len(ok)) / len(rows), 4),
            "median_ms": median(ok),
            "p10_ms": percentile(ok, 10),
            "p90_ms": percentile(ok, 90),
            "p95_ms": percentile(ok, 95),
            "max_ms": max(ok) if ok else None,
            "retried": sum(1 for row in rows if row["attempts"] > 1),
            "request_differs": sum(1 for row in rows if not row["same_request"]),
            "cost_usd": round(sum(costs), 4) if costs else None,
        })
    return summary


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def write_summary(out: Path) -> None:
    rows = summarize(out)
    (out / "summary.json").write_text(json.dumps({"rows": rows}, indent=2) + "\n")
    lines = [
        "# Search replay",
        "",
        "| setup | calls | errors | error rate | median ms | p10 ms | p90 ms | p95 ms | max ms | retried | request differs | cost USD |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {row['vendor']} | {row['calls']} | {row['errors']} | {row['error_rate']:.4f} | "
            f"{_cell(row['median_ms'])} | {_cell(row['p10_ms'])} | {_cell(row['p90_ms'])} | "
            f"{_cell(row['p95_ms'])} | {_cell(row['max_ms'])} | {row['retried']} | "
            f"{row['request_differs']} | {'-' if row['cost_usd'] is None else row['cost_usd']} |"
        )
    (out / "summary.md").write_text("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", type=Path, help="directory of trial-N.json answer files from an accuracy run")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--setups", help="comma-separated setup keys; default: every setup in --source")
    parser.add_argument("--calls-per-setup", type=int, default=20)
    parser.add_argument("--allow-recent-source", action="store_true")
    parser.add_argument("--execute", action="store_true", help="execute the replay (paid vendor calls)")
    parser.add_argument("--confirm-paid", action="store_true")
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()

    if args.summary_only:
        write_summary(args.out)
        return 0
    if args.source is None:
        parser.error("--source is required")
    if args.calls_per_setup <= 0:
        parser.error("--calls-per-setup must be positive")
    vendor_keys = None
    if args.setups:
        vendor_keys = tuple(part.strip() for part in args.setups.split(",") if part.strip())
        validate_vendor_keys(vendor_keys)
    load_dotenv(ROOT / ".env.local")
    load_dotenv(ROOT / ".env")

    found = stored_searches(args.source, vendor_keys)
    if not found:
        parser.error(f"no stored search calls under {args.source}")
    check_source_age(found, args.allow_recent_source)
    setups = {vendor: rows[: args.calls_per_setup] for vendor, rows in found.items()}
    print(json.dumps(plan(setups), indent=2))
    if not args.execute:
        return 0
    if not args.confirm_paid:
        parser.error("paid execution requires both --execute and --confirm-paid")
    replay(setups, args.out)
    write_summary(args.out)
    print((args.out / "summary.md").read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
