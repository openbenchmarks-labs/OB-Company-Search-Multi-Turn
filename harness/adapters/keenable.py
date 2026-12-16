"""Keenable: search in the setup's mode, and Keenable's own fetch as the page fetch."""

from __future__ import annotations

import os
from typing import Any

from .. import tool_api
from ..tool_api import VendorCall, VendorSpec, hit, page


def search(spec: VendorSpec, query: str, max_results: int) -> VendorCall:
    mode = spec.request_config["mode"]
    return tool_api.request(
        method="POST", url="https://api.keenable.ai/v1/search",
        headers={"X-API-Key": os.environ["KEENABLE_API_KEY"], "Content-Type": "application/json"},
        body={"query": query, "max_results": max_results, **spec.request_config},
        timeout=90 if mode == "pro" else 45,
    )


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    return [
        hit(item.get("url"), item.get("title"), item.get("snippet") or item.get("description"))
        for item in payload.get("results") or []
    ]


def fetch(spec: VendorSpec, url: str, objective: str, max_chars: int | None) -> VendorCall:
    """Keenable's defaults: its indexed copy when it has one, else a live read; pages up to its own 50,000 characters."""
    return tool_api.request(
        method="POST", url="https://api.keenable.ai/v1/fetch",
        headers={"X-API-Key": os.environ["KEENABLE_API_KEY"], "Content-Type": "application/json"},
        body={"urls": [url]},
        timeout=90,
    )


def read_page(spec: VendorSpec, url: str, payload: Any, max_chars: int | None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    item = (payload.get("results") or [{}])[0]
    if item.get("status") != "ok":
        error = item.get("error") or {}
        raise RuntimeError(f"Keenable fetch {item.get('status') or 'failed'}: {error.get('code') or error.get('message') or ''}".strip())
    result = page(spec, url, item.get("content") or "", item.get("url") or url, item.get("title") or "", max_chars)
    result["truncated"] = result["truncated"] or bool(item.get("truncated"))
    return result
