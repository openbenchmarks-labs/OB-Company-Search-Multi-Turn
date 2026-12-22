"""Shared pieces every search tool adapter uses.

There is deliberately no generic HTTP fallback here. A tool without a
documented native fetch endpoint exposes search only.
"""

from __future__ import annotations

import errno
import re
import socket
import threading
import time
from dataclasses import asdict, dataclass
from http.cookiejar import DefaultCookiePolicy
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
import yaml
from urllib3.exceptions import NameResolutionError

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
REDACTED = "***REDACTED***"
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
LOCAL_ERRNOS = frozenset({errno.EMFILE, errno.ENFILE, errno.EADDRNOTAVAIL})
# The key is refused or the account is out of credit (Tavily: 432 plan limit, 433 pay-as-you-go limit):
# every later call to the tool fails the same way.
ACCOUNT_STATUS = {401, 402, 432, 433}
# Some tools report an empty balance with HTTP 429 and a code in the body (Linkup: INSUFFICIENT_FUNDS_CREDITS).
ACCOUNT_CODES = {"INSUFFICIENT_FUNDS_CREDITS"}
_SITE_INCLUDE_RE = re.compile(r"(?<![-\w])site:([^\s]+)", re.I)

_SESSIONS: dict[str, requests.Session] = {}
_SESSIONS_LOCK = threading.Lock()
_CONNECT = threading.local()


def connect_ms() -> float:
    """Milliseconds this thread has spent opening connections (DNS, TCP and TLS) so far. A timer subtracts the
    change over the call it times, so no latency includes our connection setup, whichever call opens one."""
    return getattr(_CONNECT, "ms", 0.0)


def _timed(connection_cls: type) -> type:
    class TimedConnection(connection_cls):
        def connect(self) -> None:
            started = time.perf_counter()
            try:
                super().connect()
            finally:
                _CONNECT.ms = connect_ms() + (time.perf_counter() - started) * 1000

    return TimedConnection


class _HTTPPool(HTTPConnectionPool):
    ConnectionCls = _timed(HTTPConnection)


class _HTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _timed(HTTPSConnection)


class _TimedAdapter(HTTPAdapter):
    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _HTTPPool, "https": _HTTPSPool}


def session_for(url: str) -> requests.Session:
    """The kept-open session for the URL's host, so calls reuse its connections."""
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    with _SESSIONS_LOCK:
        session = _SESSIONS.get(origin)
        if session is None:
            session = requests.Session()
            session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
            adapter = _TimedAdapter()
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            _SESSIONS[origin] = session
    return session


@dataclass(frozen=True)
class VendorSpec:
    key: str
    provider_slug: str
    provider_name: str
    config_slug: str
    endpoint: str
    env_keys: tuple[str, ...]
    search_unit_cost_usd: float | None
    native_fetch: bool
    fetch_endpoint: str | None
    fetch_kind: str | None
    request_config: dict[str, Any]
    fetch_unit_cost_usd: float | None = None
    web_search: bool = True
    search_only: bool = False  # never run in search+fetch
    native_search: bool = False  # the model's own hosted search inside its call (agent._run_native)
    mcp_search: bool = False  # hosted MCP tool loop (agent._run_mcp, e.g. Firecrawl Scout + Alexandria)

    def public_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["env_keys"] = list(self.env_keys)
        return value


@dataclass
class VendorCall:
    status: str
    latency_ms: int
    raw_request: dict[str, Any]
    raw_response: Any
    error: str | None
    attempts: list[dict[str, Any]]
    cost_usd: float | None
    hits: list[dict[str, Any]] | None = None
    page: dict[str, Any] | None = None
    knowledge: list[dict[str, Any]] | None = None
    account_refused: bool = False  # set by an adapter whose API reports a refused account its own way (Octen: 403)

    def account_error(self) -> bool:
        if self.account_refused:
            return True
        if not self.attempts:
            return False
        if self.attempts[-1].get("status_code") in ACCOUNT_STATUS:
            return True
        error = self.raw_response.get("error") if isinstance(self.raw_response, dict) else None
        return isinstance(error, dict) and error.get("code") in ACCOUNT_CODES


class StopTool(RuntimeError):
    """A failure every later trial would repeat: the runner stops the tool, and a resumed run retries the trial."""

    reason = ""


class VendorAccountError(StopTool):
    reason = "tool key refused or out of credit"


class ModelCallError(StopTool):
    reason = "model call failed"


class OurSideError(StopTool):
    reason = "our side failed"


def tool_config(tool: str) -> dict[str, Any]:
    return yaml.safe_load((TOOLS_DIR / f"{tool}.yaml").read_text(encoding="utf-8"))


def load_setups(tool: str) -> list[VendorSpec]:
    specs = []
    for key, setup in tool_config(tool)["setups"].items():
        pricing = setup["pricing"]
        specs.append(VendorSpec(
            key=key,
            provider_slug=setup["provider_slug"],
            provider_name=setup["provider_name"],
            config_slug=setup["config_slug"],
            endpoint=setup["endpoint"],
            env_keys=tuple(setup["env_keys"]),
            search_unit_cost_usd=pricing["search_usd"],
            native_fetch=setup["native_fetch"],
            fetch_endpoint=setup.get("fetch_endpoint"),
            fetch_kind=setup.get("fetch_kind"),
            request_config=setup["request_config"],
            fetch_unit_cost_usd=pricing.get("fetch_usd"),
            web_search=setup.get("web_search", True),
            search_only=setup.get("search_only", False),
            native_search=setup.get("native_search", False),
            mcp_search=setup.get("mcp_search", False),
        ))
    return specs


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        key: REDACTED if any(token in key.lower() for token in ("key", "token", "authorization", "secret")) else value
        for key, value in headers.items()
    }


def json_or_text(response: Any) -> Any:
    try:
        return response.json()
    except ValueError:
        return {"_raw": str(getattr(response, "text", ""))[:100_000]}


def _our_side_failure(exc: BaseException) -> bool:
    """A DNS failure or exhausted local sockets: the request never reached the vendor."""
    pending: list[BaseException] = [exc]
    seen: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, (socket.gaierror, NameResolutionError)):
            return True
        if isinstance(current, OSError) and current.errno in LOCAL_ERRNOS:
            return True
        pending.extend(
            cause
            for cause in (current.__cause__, current.__context__, getattr(current, "reason", None), *current.args)
            if isinstance(cause, BaseException)
        )
    return False


def request(
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: int = 90,
    retries: int = 3,
    request_fn: Callable[..., Any] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> VendorCall:
    request_fn = request_fn or session_for(url).request
    attempts: list[dict[str, Any]] = []
    payload: Any = None
    error: str | None = None
    for attempt in range(1, retries + 2):
        sent_at = time.time()
        connect_before = connect_ms()
        attempt_started = time.perf_counter()
        try:
            response = request_fn(
                method=method, url=url, headers=headers, json=body, params=params, timeout=timeout
            )
            latency_ms = round((time.perf_counter() - attempt_started) * 1000 - (connect_ms() - connect_before))
            payload = json_or_text(response)
            attempts.append({
                "attempt": attempt,
                "status_code": response.status_code,
                "latency_ms": latency_ms,
                "sent_at": sent_at,
            })
            if response.ok:
                error = None
                break
            error = f"HTTP {response.status_code}: {str(payload)[:500]}"
            if response.status_code not in RETRYABLE_STATUS or attempt > retries:
                break
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            attempts.append({
                "attempt": attempt,
                "status_code": None,
                "latency_ms": round((time.perf_counter() - attempt_started) * 1000 - (connect_ms() - connect_before)),
                "sent_at": sent_at,
                "error": error,
            })
            if attempt > retries:
                if _our_side_failure(exc):
                    raise OurSideError(f"{type(exc).__name__}: {exc}") from exc
                break
        backoff_s = min(2 ** (attempt - 1), 8)
        attempts[-1]["backoff_ms"] = backoff_s * 1000
        sleep_fn(backoff_s)
    return VendorCall(
        status="ok" if error is None else "error",
        latency_ms=attempts[-1]["latency_ms"],
        raw_request={
            "method": method,
            "url": url,
            "headers": redact_headers(headers),
            "body": body,
            "params": params,
        },
        raw_response=payload,
        error=error,
        attempts=attempts,
        cost_usd=None,
    )


def split_site_filters(query: str) -> tuple[str, list[str]]:
    """Take positive site: filters out of a query: the query without them, and their hosts in order."""
    domains: list[str] = []
    seen: set[str] = set()

    def take(match: re.Match[str]) -> str:
        raw = match.group(1).strip("\"'").rstrip("/")
        raw = re.sub(r"^https?://", "", raw, flags=re.I).removeprefix("www.")
        host = raw.split("/", 1)[0].strip(".").lower()
        if host and host not in seen:
            seen.add(host)
            domains.append(host)
        return " "

    cleaned = re.sub(r"\s+", " ", _SITE_INCLUDE_RE.sub(take, query)).strip()
    return cleaned, domains


def site_scoped(spec: VendorSpec, query: str) -> tuple[str, list[str]]:
    """With site_operator_policy set, site: filters move out of the query into the tool's domain filter."""
    if not spec.request_config.get("site_operator_policy"):
        return query, []
    cleaned, domains = split_site_filters(query)
    return cleaned or " ".join(domains) or query, domains


def hit(url: Any, title: Any, snippet: Any, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "url": str(url or ""),
        "title": str(title or ""),
        "snippet": str(snippet or ""),
        "metadata": metadata or {},
    }


def clip(text: str, max_chars: int | None) -> tuple[str, bool]:
    """The text cut to max_chars, and whether it was cut. None leaves it whole: board runs send pages uncut."""
    if max_chars is None or len(text) <= max_chars:
        return text, False
    return text[:max_chars], True


def page(spec: VendorSpec, url: str, text: Any, final_url: Any, title: Any, max_chars: int | None) -> dict[str, Any]:
    if not str(text).strip():
        raise RuntimeError(f"{spec.key} native fetch returned no page content")
    kept, truncated = clip(str(text), max_chars)
    return {
        "requested_url": url,
        "final_url": str(final_url),
        "title": str(title),
        "text": kept,
        "truncated": truncated,
        "fetch_provider": spec.fetch_kind,
    }
