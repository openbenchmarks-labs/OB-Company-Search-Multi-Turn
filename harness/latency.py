"""Latency report over stored trial artifacts: medians and p90 per setup and research mode."""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def percentile(values: list[float], pct: int) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(pct / 100 * len(ordered)) - 1, 0)]


def _group() -> dict[str, Any]:
    return {
        "items": 0,
        "item_ms": [],
        "vendor_call_ms": [],
        "search_call_ms": [],
        "fetch_call_ms": [],
        "reader_ms": [],
        "model_turn_ms": [],
        "calls": 0,
        "errors": 0,
        "repeat_queries": 0,
    }


def unmarked_trials(out_dir: Path) -> list[Path]:
    """Trial artifacts written by an accuracy run: they lack the latency marker and must not share the folder."""
    return [
        path
        for path in sorted(out_dir.rglob("trial-*.json"))
        if not json.loads(path.read_text()).get("latency")
    ]


def summarize(out_dir: Path) -> list[dict[str, Any]]:
    """A setup whose page fetch is our own reader (custom_fetch) has that time in `reader_ms`, never in the vendor
    columns. A search query the provider already got earlier in the folder, from this setup or a sibling, is counted in
    `repeat_queries` and left out of the search medians: a vendor can answer a repeat from its cache. Run it over the
    folder that holds every mode and setup of a pass, so every earlier send is seen."""
    groups: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(_group)
    searches: dict[str, list[tuple[float, str, tuple[str, str, str], dict[str, Any]]]] = defaultdict(list)
    for path in sorted(out_dir.rglob("trial-*.json")):
        artifact = json.loads(path.read_text())
        if not artifact.get("latency"):
            continue
        key = (artifact["dataset"]["slug"], artifact["research_mode"], artifact["vendor_key"])
        group = groups[key]
        result = artifact["result"]
        if result["status"] == "ok":
            group["items"] += 1
            group["item_ms"].append(result["latency_ms"])
            group["model_turn_ms"].extend(result.get("model_turn_ms", []))
        for trace in result["searches"]:
            sent = (trace["call"].get("attempts") or [{}])[0].get("sent_at") or 0.0
            # one cache per vendor, named by its API key: a query sibling setups share (You.com highlights and highlights
            # core) is a repeat
            provider = (artifact.get("vendor", {}).get("env_keys") or [artifact["vendor_key"]])[0]
            searches[provider].append((sent, trace["query"], key, trace["call"]))
        reader = bool(artifact.get("vendor", {}).get("custom_fetch"))
        for trace in result["fetches"]:
            call = trace["call"]
            group["calls"] += 1
            if call["status"] != "ok":
                group["errors"] += 1
            elif reader:
                group["reader_ms"].append(call["latency_ms"])
            else:
                group["fetch_call_ms"].append(call["latency_ms"])
                group["vendor_call_ms"].append(call["latency_ms"])
    for calls in searches.values():
        seen: set[str] = set()
        for _, query, key, call in sorted(calls, key=lambda c: c[0]):
            group = groups[key]
            group["calls"] += 1
            if call["status"] != "ok":
                group["errors"] += 1
            elif query in seen:
                group["repeat_queries"] += 1
            else:
                group["search_call_ms"].append(call["latency_ms"])
                group["vendor_call_ms"].append(call["latency_ms"])
            seen.add(query)
    rows = []
    for (dataset, mode, vendor), group in sorted(groups.items()):
        rows.append({
            "dataset": dataset,
            "research_mode": mode,
            "vendor": vendor,
            "items": group["items"],
            "calls": group["calls"],
            "errors": group["errors"],
            "median_item_ms": median(group["item_ms"]),
            "median_vendor_call_ms": median(group["vendor_call_ms"]),
            "p90_vendor_call_ms": percentile(group["vendor_call_ms"], 90),
            "median_search_call_ms": median(group["search_call_ms"]),
            "median_fetch_call_ms": median(group["fetch_call_ms"]),
            "median_model_turn_ms": median(group["model_turn_ms"]),
            "median_reader_ms": median(group["reader_ms"]),
            "repeat_queries": group["repeat_queries"],
        })
    return rows


def _cell(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def write_report(out_dir: Path) -> None:
    rows = summarize(out_dir)
    (out_dir / "latency.json").write_text(json.dumps({"rows": rows}, indent=2) + "\n")
    lines = [
        "# Latency",
        "",
        "Medians use successful calls only; connection setup is left out of vendor calls. Item time leaves out retries",
        "and their pauses, the model's and the vendors'. A model turn is the attempt",
        "that answered. Our own page reader is its own column, never vendor time. A query the",
        "provider already got earlier in this folder, from this setup or a sibling, is counted as a repeat and left out of",
        "the search medians.",
        "",
        "| dataset | mode | setup | items | calls | errors | repeats | median item ms | median vendor call ms | p90 vendor call ms | median search ms | median fetch ms | median our reader ms | median model turn ms |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {row['dataset']} | {row['research_mode']} | {row['vendor']} | {row['items']} | {row['calls']} | "
            f"{row['errors']} | {row['repeat_queries']} | {_cell(row['median_item_ms'])} | "
            f"{_cell(row['median_vendor_call_ms'])} | {_cell(row['p90_vendor_call_ms'])} | "
            f"{_cell(row['median_search_call_ms'])} | {_cell(row['median_fetch_call_ms'])} | "
            f"{_cell(row['median_reader_ms'])} | {_cell(row['median_model_turn_ms'])} |"
        )
    (out_dir / "latency.md").write_text("\n".join(lines) + "\n")
