"""OpenAI web search: the model's hosted web_search tool, run inside the agent's model call (harness/agent.py
_run_native). Nothing here is called."""

from __future__ import annotations

from typing import Any

from ..tool_api import VendorCall, VendorSpec


def search(spec: VendorSpec, query: str, max_results: int) -> VendorCall:
    raise RuntimeError("openai_web_search searches inside the model call; there is no separate search request")


def parse_hits(payload: dict[str, Any], max_results: int) -> list[dict[str, Any]]:
    return []
