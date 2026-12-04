"""String Web Access: Google search, and a readable Markdown fetch as the page fetch."""

from __future__ import annotations

import json
import os
from typing import Any

from .. import tool_api
from ..tool_api import VendorCall, VendorSpec, hit, page

SEARCH_URL = "https://request.usestring.ai/v1/search"
FETCH_URL = "https://request.usestring.ai/v1/fetch"


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {os.environ['STRING_API_KEY']}", "Content-Type": "application/json"}


def search(spec: VendorSpec, query: str, max_results: int) -> VendorCall:
    # No searchCount: one Google results page, about eight to ten results, billed as one search. Asking for more pages
    # bills each one, so the harness keeps the first max_results of the page.
    return tool_api.request(
        method="POST", url=SEARCH_URL, headers=_headers(),
        body={**spec.request_config, "query": query}, timeout=60,
    )


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    # A result has no url when Google linked it only through a redirect whose destination is not known.
    return [
        hit(item.get("url"), item.get("title"), item.get("snippet"), {"source": item.get("source"), "date": item.get("timestamp")})
        for item in payload.get("results") or []
        if isinstance(item, dict) and item.get("url")
    ]


def fetch(spec: VendorSpec, url: str, objective: str, max_chars: int) -> VendorCall:
    # readable keeps the page's main text and drops navigation, so the article fits the agent's page budget.
    return tool_api.request(
        method="POST", url=FETCH_URL, headers=_headers(),
        body={"url": url, "format": "markdown", "markdownMode": "readable"}, timeout=120,
    )


def read_page(spec: VendorSpec, url: str, payload: Any, max_chars: int) -> dict[str, Any]:
    # The Markdown arrives as text/markdown, which tool_api keeps under _raw. A page whose text is itself JSON parses.
    if isinstance(payload, dict) and set(payload) == {"_raw"}:
        text = payload["_raw"]
    else:
        text = json.dumps(payload) if payload not in (None, "", {}, []) else ""
    return page(spec, url, text, url, "", max_chars)
