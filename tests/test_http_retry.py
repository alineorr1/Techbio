"""Transient retries for the shared HTTP client (Europe PMC 503 / timeouts)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from src.http import HttpClient


def _client(tmp_path: Path, handler, **kwargs) -> HttpClient:
    http = HttpClient(
        requests_per_second=1000,
        backoff_base=0.0,
        cache_dir=tmp_path,
        **kwargs,
    )
    http._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return http


def test_503_then_200_succeeds_after_three_calls(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] < 3:
            return httpx.Response(503, json={"error": "unavailable"})
        return httpx.Response(200, json={"ok": True})

    async def _run() -> dict:
        http = _client(tmp_path, handler)
        try:
            return await http.get_json("https://example.test/europepmc")
        finally:
            await http._client.aclose()

    assert asyncio.run(_run()) == {"ok": True}
    assert calls["n"] == 3


def test_read_timeout_then_200_succeeds_after_two_calls(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("read timed out", request=request)
        return httpx.Response(200, json={"ok": True})

    async def _run() -> dict:
        http = _client(tmp_path, handler)
        try:
            return await http.get_json("https://example.test/europepmc")
        finally:
            await http._client.aclose()

    assert asyncio.run(_run()) == {"ok": True}
    assert calls["n"] == 2


def test_503_forever_raises_after_max_attempts(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503, json={"error": "unavailable"})

    async def _run() -> None:
        http = _client(tmp_path, handler, max_attempts=3)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await http.get_json("https://example.test/europepmc")
        finally:
            await http._client.aclose()

    asyncio.run(_run())
    assert calls["n"] == 3


def test_404_is_not_retried(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(404, json={"error": "missing"})

    async def _run() -> None:
        http = _client(tmp_path, handler)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await http.get_json("https://example.test/missing")
        finally:
            await http._client.aclose()

    asyncio.run(_run())
    assert calls["n"] == 1


def test_503_response_is_not_cached(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "unavailable"})

    url = "https://example.test/europepmc"

    async def _run() -> None:
        http = _client(tmp_path, handler, max_attempts=1)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await http.get_json(url)
            assert http.cache_get("GET", url) is None
        finally:
            await http._client.aclose()

    asyncio.run(_run())
