"""Octen: Web Search Premier. Search only."""

from __future__ import annotations

import os
from typing import Any

from .. import tool_api
from ..tool_api import VendorCall, VendorSpec, hit


def search(spec: VendorSpec, query: str, max_results: int) -> VendorCall:
    call = tool_api.request(
        method="POST", url="https://api.octen.ai/search-premier",
        headers={"x-api-key": os.environ["OCTEN_API_KEY"], "Content-Type": "application/json"},
        body={**spec.request_config, "query": query, "count": max_results},
    )
    # Octen answers 403 when the balance is empty or no payment method is set: every later call fails the same way.
    call.account_refused = bool(call.attempts) and call.attempts[-1].get("status_code") == 403
    return call


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    return [
        hit(item.get("url"), item.get("title"), item.get("highlight"), {"time_published": item.get("time_published")})
        for item in (payload.get("data") or {}).get("results") or []
    ]
