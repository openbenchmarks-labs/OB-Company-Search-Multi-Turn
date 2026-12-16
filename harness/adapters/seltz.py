"""Seltz: company-scoped search, and Seltz's own fetch as the page fetch."""

from __future__ import annotations

import os
from typing import Any

from .. import tool_api
from ..tool_api import VendorCall, VendorSpec, hit, page


def search(spec: VendorSpec, query: str, max_results: int) -> VendorCall:
    return tool_api.request(
        method="POST", url="https://api.seltz.ai/v1/search",
        headers={"x-api-key": os.environ["SELTZ_API_KEY"], "Content-Type": "application/json"},
        body={"query": query, "max_results": max_results, "scope": "companies"},
        timeout=45,
    )


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    return [
        hit(item.get("url"), item.get("title") or item.get("name"), item.get("content") or item.get("snippet"), {"domain": item.get("domain")})
        for item in payload.get("documents") or []
    ]


def fetch(spec: VendorSpec, url: str, objective: str, max_chars: int | None) -> VendorCall:
    """Seltz's defaults: a stored copy when it has one, and its 75-second limit per URL. The tier sets the price."""
    return tool_api.request(
        method="POST", url="https://api.seltz.ai/v1/fetch",
        headers={"x-api-key": os.environ["SELTZ_API_KEY"], "Content-Type": "application/json"},
        body={"urls": [url], "tier": "pro"},
        timeout=90,
    )


def read_page(spec: VendorSpec, url: str, payload: Any, max_chars: int | None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    item = (payload.get("results") or [{}])[0]
    if item.get("status") != "ok":
        error = item.get("error") or {}
        raise RuntimeError(f"Seltz fetch {item.get('status') or 'failed'}: {error.get('code') or error.get('message') or ''}".strip())
    return page(spec, url, item.get("markdown") or "", item.get("final_url") or url, "", max_chars)
