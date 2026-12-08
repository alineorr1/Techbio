"""Rate-limited async HTTP with on-disk response cache.

Every external call goes through this module. Cache key is method + URL + body.
Transient statuses and transport errors are retried with exponential backoff.
Error responses are not cached.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from src.paths import HTTP_CACHE_DIR, ensure_dirs

# Statuses that are safe to retry: timeouts, rate limits, and gateway blips.
RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
RETRY_EXCEPTIONS = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.RemoteProtocolError,
)


@dataclass
class RateLimiter:
    requests_per_second: float
    _lock: asyncio.Lock = None  # type: ignore[assignment]
    _last: float = 0.0

    def __post_init__(self) -> None:
        self._lock = asyncio.Lock()
        self.min_interval = 1.0 / max(self.requests_per_second, 0.01)

    async def acquire(self) -> None:
        async with self._lock:
            now = time.monotonic()
            wait = self._last + self.min_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last = time.monotonic()


class HttpClient:
    def __init__(
        self,
        *,
        requests_per_second: float = 3.0,
        max_concurrency: int = 4,
        timeout: float = 60.0,
        cache_dir: Path | None = None,
        user_agent: str = "wh-failed-asset-triage/0.1 (research; local pipeline)",
        max_attempts: int = 5,
        backoff_base: float = 3.0,
        backoff_max: float = 60.0,
    ) -> None:
        ensure_dirs()
        self.limiter = RateLimiter(requests_per_second)
        self.sema = asyncio.Semaphore(max_concurrency)
        self.cache_dir = cache_dir or HTTP_CACHE_DIR
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.user_agent = user_agent
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = float(backoff_base)
        self.backoff_max = float(backoff_max)
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "HttpClient":
        self._client = httpx.AsyncClient(
            timeout=self.timeout,
            headers={"User-Agent": self.user_agent},
            follow_redirects=True,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _key(self, method: str, url: str, body: str | None) -> Path:
        blob = f"{method}\n{url}\n{body or ''}".encode()
        digest = hashlib.sha256(blob).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def cache_get(self, method: str, url: str, body: str | None = None) -> Any | None:
        path = self._key(method, url, body)
        if not path.exists():
            return None
        return json.loads(path.read_text())

    def cache_put(self, method: str, url: str, body: str | None, payload: Any) -> None:
        path = self._key(method, url, body)
        path.write_text(json.dumps(payload, ensure_ascii=False))

    def _backoff(self, attempt: int, resp: httpx.Response | None = None) -> float:
        """Seconds to wait before the next attempt.

        A numeric Retry-After wins and is capped at backoff_max. Otherwise
        wait backoff_base * 2**(attempt-1), also capped at backoff_max.
        """
        if resp is not None:
            raw = resp.headers.get("Retry-After")
            if raw is not None:
                try:
                    delay = float(str(raw).strip())
                except ValueError:
                    delay = None
                if delay is not None and delay >= 0:
                    return min(delay, self.backoff_max)
        growth = self.backoff_base * (2 ** (attempt - 1))
        return min(growth, self.backoff_max)

    async def _send_with_retry(
        self,
        send: Callable[[], Awaitable[httpx.Response]],
        label: str,
    ) -> httpx.Response:
        attempt = 1
        while True:
            last = attempt >= self.max_attempts
            try:
                resp = await send()
            except RETRY_EXCEPTIONS as exc:
                if last:
                    raise
                delay = self._backoff(attempt)
                print(
                    f"[http] transient {type(exc).__name__} on {label}; "
                    f"retrying in {delay:g}s"
                )
                await asyncio.sleep(delay)
                attempt += 1
                continue
            if resp.status_code in RETRY_STATUS and not last:
                delay = self._backoff(attempt, resp)
                print(
                    f"[http] transient {resp.status_code} on {label}; "
                    f"retrying in {delay:g}s"
                )
                await resp.aclose()
                await asyncio.sleep(delay)
                attempt += 1
                continue
            return resp

    async def get_json(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        skip_cache: bool = False,
    ) -> Any:
        if params:
            req = httpx.Request("GET", url, params=params)
            full = str(req.url)
        else:
            full = url
        if not skip_cache:
            hit = self.cache_get("GET", full)
            if hit is not None:
                return hit
        client = self._require()
        async with self.sema:
            await self.limiter.acquire()
            resp = await self._send_with_retry(
                lambda: client.get(url, params=params), full
            )
            resp.raise_for_status()
            payload = resp.json()
        self.cache_put("GET", full, None, payload)
        return payload

    async def post_json(
        self,
        url: str,
        *,
        json_body: dict[str, Any],
        skip_cache: bool = False,
    ) -> Any:
        body = json.dumps(json_body, sort_keys=True, separators=(",", ":"))
        if not skip_cache:
            hit = self.cache_get("POST", url, body)
            if hit is not None:
                return hit
        client = self._require()
        async with self.sema:
            await self.limiter.acquire()
            resp = await self._send_with_retry(
                lambda: client.post(url, json=json_body), url
            )
            resp.raise_for_status()
            payload = resp.json()
        self.cache_put("POST", url, body, payload)
        return payload

    def _require(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("HttpClient must be used as an async context manager")
        return self._client
