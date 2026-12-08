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
        "model_turn_ms": [],
        "calls": 0,
        "errors": 0,
    }


def unmarked_trials(out_dir: Path) -> list[Path]:
    """Trial artifacts written by an accuracy run: they lack the latency marker and must not share the folder."""
    return [
        path
        for path in sorted(out_dir.rglob("trial-*.json"))
        if not json.loads(path.read_text()).get("latency")
    ]


def summarize(out_dir: Path) -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str], dict[str, Any]] = defaultdict(_group)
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
        for kind, traces in (("search", result["searches"]), ("fetch", result["fetches"])):
            for trace in traces:
                call = trace["call"]
                group["calls"] += 1
                if call["status"] != "ok":
                    group["errors"] += 1
                    continue
                group[f"{kind}_call_ms"].append(call["latency_ms"])
                group["vendor_call_ms"].append(call["latency_ms"])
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
        "Medians use successful calls only; connection setup is left out of vendor calls.",
        "",
        "| dataset | mode | setup | items | calls | errors | median item ms | median vendor call ms | p90 vendor call ms | median search ms | median fetch ms | median model turn ms |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in rows:
        lines.append(
            f"| {row['dataset']} | {row['research_mode']} | {row['vendor']} | {row['items']} | {row['calls']} | "
            f"{row['errors']} | {_cell(row['median_item_ms'])} | {_cell(row['median_vendor_call_ms'])} | "
            f"{_cell(row['p90_vendor_call_ms'])} | {_cell(row['median_search_call_ms'])} | "
            f"{_cell(row['median_fetch_call_ms'])} | {_cell(row['median_model_turn_ms'])} |"
        )
    (out_dir / "latency.md").write_text("\n".join(lines) + "\n")
