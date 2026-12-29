"""Jevlin: one search asks several indexes and returns one merged list. Fast tier under a named preset; search only."""

from __future__ import annotations

import os
from typing import Any

from .. import tool_api
from ..tool_api import VendorCall, VendorSpec, hit, site_scoped


OBJECTIVE_SEARCH = True   # Jevlin takes an `objective` beside the keyword query; the agent writes both


def search(spec: VendorSpec, query: str, max_results: int, objective: str | None = None) -> VendorCall:
    base = os.environ.get("JEVLIN_BASE_URL", "").strip().rstrip("/") or "https://api.jevlin.ai"
    n = max(1, min(max_results, 25))
    sent_query, hosts = site_scoped(spec, query)   # domain_filter takes bare hostnames, at most 16
    options = {k: v for k, v in spec.request_config.items() if k != "site_operator_policy"}
    body: dict[str, Any] = {"query": sent_query, "view": "merged", "max_results": n, "merged_limit": n,
                            "page_chars": 4000, "cache": "refresh", **options}
    if (objective or "").strip():
        body["objective"] = objective.strip()
    if hosts:
        body["domain_filter"] = hosts[:16]
    return tool_api.request(
        method="POST", url=f"{base}/v1/search",
        headers={"Authorization": f"Bearer {os.environ['JEVLIN_API_KEY']}", "Content-Type": "application/json"},
        body=body, timeout=60,
    )


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    return [
        hit(page.get("url"), page.get("title"), page.get("excerpt"))
        for page in payload.get("merged") or [] if isinstance(page, dict)
    ]
