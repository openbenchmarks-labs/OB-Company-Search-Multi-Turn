"""Firecrawl: web search (with enrichment: extra company results), and scrape as the page fetch."""

from __future__ import annotations

import os
from typing import Any

from .. import tool_api
from ..tool_api import VendorCall, VendorSpec, hit, page

# One credit at the Standard annual plan rate (tools/firecrawl.yaml). A search reports the credits it used
# (creditsUsed): 2 for plain results, 7 when enrichment adds additionalResults, 0 for empty results; the call is
# priced from that number.
CREDIT_USD = tool_api.tool_config("firecrawl")["usd_per_credit"]


def search(spec: VendorSpec, query: str, max_results: int) -> VendorCall:
    return tool_api.request(
        method="POST", url="https://api.firecrawl.dev/v2/search",
        headers={"Authorization": f"Bearer {os.environ['FIRECRAWL_API_KEY']}", "Content-Type": "application/json"},
        body={**spec.request_config, "query": query, "limit": max_results},
    )


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    data = payload.get("data") or {}
    rows = (data.get("web") or data.get("results") or []) if isinstance(data, dict) else data
    return [
        hit(item.get("url") or item.get("link"), item.get("title"), item.get("description") or item.get("snippet"))
        for item in rows or []
    ]


def parse_knowledge(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    """Enrichment results (data.additionalResults, e.g. company profiles). They ride beside the web hits, as You's
    knowledge answers do, so the setup keeps the same 10-hit cap as every other setup."""
    data = payload.get("data") or {}
    rows = data.get("additionalResults") if isinstance(data, dict) else None
    output = []
    for item in rows or []:
        if not isinstance(item, dict):
            continue
        inner = item.get("data") if isinstance(item.get("data"), dict) else {}
        url = item.get("url") or inner.get("url") or item.get("attachedToUrl")
        summary = item.get("summary") or inner.get("summary")
        if not (url or summary):
            continue
        output.append({
            "type": item.get("type"),
            "url": url,
            "title": item.get("title") or inner.get("title") or "",
            "summary": summary or "",
            **({"vertical": inner["vertical"]} if inner.get("vertical") else {}),
        })
    return output[:max_results]


def actual_cost(call: VendorCall, default: float | None) -> float | None:
    payload = call.raw_response if isinstance(call.raw_response, dict) else {}
    credits = payload.get("creditsUsed")
    if call.status != "ok" or isinstance(credits, bool) or not isinstance(credits, (int, float)) or credits < 0:
        return default
    return round(credits * CREDIT_USD, 6)


def fetch(spec: VendorSpec, url: str, objective: str, max_chars: int | None) -> VendorCall:
    return tool_api.request(
        method="POST", url="https://api.firecrawl.dev/v2/scrape",
        headers={"Authorization": f"Bearer {os.environ['FIRECRAWL_API_KEY']}", "Content-Type": "application/json"},
        body={"url": url, "formats": ["markdown"], "onlyMainContent": True},
    )


def read_page(spec: VendorSpec, url: str, payload: Any, max_chars: int | None) -> dict[str, Any]:
    payload = payload if isinstance(payload, dict) else {}
    item = payload.get("data") or {}
    metadata = item.get("metadata") or {}
    return page(spec, url, item.get("markdown") or "", metadata.get("sourceURL") or url, metadata.get("title") or "", max_chars)
