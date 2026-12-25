from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from web_research.config import Settings
from web_research.isolation.transport import BrokerTransport, request_payload
from web_research.search.base import SearchProviderError, SearchRequest
from web_research.search.health import EngineHealth
from web_research.search.keyless import (
    ExaEndpoint,
    FirecrawlEndpoint,
    KeylessSearchProvider,
)
from web_research.search.searxng import SearXNGError
from web_research.server import web_search
from web_research.storage import SQLiteStore


@pytest.fixture
def store(tmp_path):
    value = SQLiteStore(tmp_path / "search.db")
    yield value
    value.close()


async def test_firecrawl_uses_only_broker_and_search_endpoint(store):
    provider = KeylessSearchProvider(FirecrawlEndpoint(), store)
    assert isinstance(provider.client._transport, BrokerTransport)
    await provider.client.aclose()
    seen = []

    def reply(request):
        seen.append(request)
        assert request.url == "https://api.firecrawl.dev/v2/search"
        assert "authorization" not in request.headers
        body = json.loads(request.content)
        assert body == {"query": "q", "limit": 4, "sources": ["web"], "tbs": "qdr:m"}
        assert request_payload(request, request.content)["method"] == "POST"
        return httpx.Response(
            200,
            json={
                "success": True,
                "data": {
                    "web": [
                        {"url": "https://example.com/a", "title": "A", "description": "Snippet"},
                        {"url": "https://example.com/a#duplicate", "title": "Dup"},
                        {"url": "javascript:alert(1)", "title": "Invalid"},
                    ]
                },
            },
        )

    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False)
    try:
        result = await provider.search(SearchRequest("q", limit=4, time_range="month"))
        assert [(hit.url, hit.engines, hit.snippet) for hit in result] == [
            ("https://example.com/a", ["firecrawl"], "Snippet")
        ]
        assert provider.report()["status"] == "working"
        assert len(seen) == 1
    finally:
        await provider.close()


@pytest.mark.parametrize("sse", [False, True])
async def test_exa_stateless_response_and_bounded_result_parser(store, sse):
    provider = KeylessSearchProvider(ExaEndpoint(), store)
    await provider.client.aclose()

    def reply(request):
        assert request.url.host == "mcp.exa.ai"
        assert request.url.params["tools"] == "web_search_exa"
        assert json.loads(request.content) == {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "web_search_exa", "arguments": {"query": "q", "numResults": 2}},
        }
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "Title: A\nURL: https://example.com/a\nPublished: 2026-09-10\n"
                        "Highlights:\nURL: https://example.net/not-a-real-result\n---\n"
                        "Title: B\nURL: https://example.com/b\nHighlights: two",
                    }
                ]
            },
        }
        if sse:
            return httpx.Response(
                200,
                text="event: message\ndata: " + json.dumps(payload) + "\n\n",
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(200, json=payload)

    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False)
    try:
        results = await provider.search(SearchRequest("q", limit=2))
        assert [hit.url for hit in results] == ["https://example.com/a", "https://example.com/b"]
        assert results[0].published_at.startswith("2026-09-10")
        assert results[0].engines == ["exa"]
    finally:
        await provider.close()


async def test_quota_and_health_persist_across_provider_instances_and_searx_reset(store):
    provider = KeylessSearchProvider(FirecrawlEndpoint(), store)
    await provider.client.aclose()
    request_count = 0

    def reply(_request):
        nonlocal request_count
        request_count += 1
        return httpx.Response(429, headers={"Retry-After": "7200"})

    provider.client = httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False)
    try:
        with pytest.raises(SearchProviderError, match="429"):
            await provider.search(SearchRequest("q"))
        assert provider.report()["retry_at"] >= provider.health.clock() + 7190
        health = EngineHealth(store)
        health.failed("google cse", "timeout")
        assert health.reset(exclude_prefix="provider:") == 1
        peer = KeylessSearchProvider(FirecrawlEndpoint(), store)
        try:
            with pytest.raises(SearchProviderError, match="cooling_down"):
                await peer.search(SearchRequest("q"))
        finally:
            await peer.close()
        assert request_count == 1
        assert provider.report()["failures"] == 1
    finally:
        await provider.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"success": False},
        {"success": True, "data": {}},
        {"success": True, "data": {"web": [{"url": "invalid"}]}},
    ],
)
async def test_bad_firecrawl_responses_not_verified_as_empty(store, payload):
    provider = KeylessSearchProvider(FirecrawlEndpoint(), store)
    await provider.client.aclose()
    provider.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)), trust_env=False
    )
    try:
        with pytest.raises(SearchProviderError):
            await provider.search(SearchRequest("q"))
        assert provider.report()["successes"] == 0
        assert provider.report()["failures"] == 1
    finally:
        await provider.close()


@pytest.fixture
def fixture(store, tmp_path):
    settings = Settings(
        data_dir=tmp_path,
        search_healthy_engines="general",
        search_reserve_engines="specialist",
        search_fallback_providers="firecrawl,exa",
    )
    return settings, SimpleNamespace(store=store), SimpleNamespace(report_progress=AsyncMock())


def found(url="https://example.com/a"):
    return {"results": [{"url": url, "engines": ["general"]}], "failures": []}


def calls(fixture, primary, firecrawl, exa):
    from contextlib import ExitStack

    settings, runtime, _ = fixture
    stack = ExitStack()
    stack.enter_context(patch("web_research.server.Settings.from_env", return_value=settings))
    stack.enter_context(patch("web_research.server._shared_reader_runtime", return_value=runtime))
    stack.enter_context(
        patch("web_research.search.searxng.SearXNGSearchProvider._request", primary)
    )
    stack.enter_context(patch.object(FirecrawlEndpoint, "fetch", firecrawl))
    stack.enter_context(patch.object(ExaEndpoint, "fetch", exa))
    return stack


async def test_primary_success_does_not_send_query_to_reserves_or_fallbacks(fixture):
    primary = AsyncMock(return_value=found())
    firecrawl, exa = AsyncMock(), AsyncMock()
    with calls(fixture, primary, firecrawl, exa):
        result = await web_search("q", fixture[2], diagnostics=True)
        assert result.outcome == "success"
        assert primary.call_args.args[0]["engines"] == "general"
        assert result.available_engines == ["general", "specialist", "firecrawl", "exa"]
        assert result.engine_status["specialist"]["pool"] == "reserve"
        assert result.engine_status["firecrawl"]["pool"] == "fallback"
        assert result.requested_engines == ["general"]
        firecrawl.assert_not_awaited()
        exa.assert_not_awaited()


async def test_fallback_order_cache_attribution_and_refresh(fixture):
    primary = AsyncMock(side_effect=SearXNGError("all unavailable"))
    firecrawl = AsyncMock(side_effect=SearchProviderError("unavailable"))
    exa = AsyncMock(return_value=[{"url": "https://example.com/exa", "title": "A"}])
    # Use EndpointFailure so the test observes a persisted negative health record too.
    from web_research.search.keyless import EndpointFailure

    firecrawl.side_effect = EndpointFailure("HTTP 429", 3600)
    with calls(fixture, primary, firecrawl, exa):
        first = await web_search("q", fixture[2], diagnostics=True)
        cached = await web_search("q", fixture[2], diagnostics=True)
        assert first.results[0].engines == ["exa"]
        assert first.requested_engines == ["general", "firecrawl", "exa"]
        assert first.engine_coverage["answered"] == ["exa"]
        assert "search_fallback_used:exa" in first.warnings
        assert cached.cache_hit and cached.warnings == first.warnings
        assert cached.requested_engines == first.requested_engines
        assert cached.retrieved_at == first.retrieved_at
        assert "firecrawl" not in first.available_engines
        primary.assert_awaited_once()
        firecrawl.assert_awaited_once()
        exa.assert_awaited_once()
        primary.side_effect = None
        primary.return_value = found()
        fresh = await web_search("q", fixture[2], diagnostics=True, refresh=True)
        assert fresh.results[0].engines == ["general"]
        assert not fresh.cache_hit
        again = await web_search("q", fixture[2], diagnostics=True)
        assert again.cache_hit and again.results == fresh.results
        assert again.requested_engines == ["general"]


@pytest.mark.parametrize("time_range", [None, "month"])
async def test_exa_first_fallback_respects_filters(fixture, time_range):
    settings, runtime, ctx = fixture
    fixture = replace(settings, search_fallback_providers="exa,firecrawl"), runtime, ctx
    primary = AsyncMock(return_value={"results": [], "failures": []})
    firecrawl = AsyncMock(return_value=[{"url": "https://example.com/f", "title": "F"}])
    exa = AsyncMock(return_value=[{"url": "https://example.com/exa", "title": "A"}])
    with calls(fixture, primary, firecrawl, exa):
        result = await web_search("q", ctx, time_range=time_range, diagnostics=True)
        assert result.outcome == "success"
        if time_range is None:
            assert result.results[0].engines == ["exa"]
            assert result.requested_engines == ["general", "exa"]
            exa.assert_awaited_once()
            firecrawl.assert_not_awaited()
        else:
            assert result.results[0].engines == ["firecrawl"]
            assert "search_engine_skipped:exa:time_filter_unsupported" in result.warnings
            exa.assert_not_awaited()
            firecrawl.assert_awaited_once()


async def test_explicit_engine_selection_never_uses_another_provider(fixture):
    primary = AsyncMock(return_value={"results": [], "failures": []})
    firecrawl = AsyncMock(return_value=[])
    exa = AsyncMock(return_value=[])
    with calls(fixture, primary, firecrawl, exa):
        reserve = await web_search("q", fixture[2], engine="specialist", diagnostics=True)
        assert reserve.outcome == "empty"
        assert primary.call_args.args[0]["engines"] == "specialist"
        firecrawl.assert_not_awaited()
        explicit = await web_search("q", fixture[2], engine="firecrawl", diagnostics=True)
        assert explicit.outcome == "empty" and explicit.requested_engines == ["firecrawl"]
        assert explicit.engine_status["firecrawl"]["status"] == "working"
        primary.assert_awaited_once()
        firecrawl.assert_awaited_once()
        exa.assert_not_awaited()


async def test_filter_is_not_silently_removed_and_no_fanout(fixture):
    primary = AsyncMock(return_value={"results": [], "failures": []})
    firecrawl, exa = AsyncMock(), AsyncMock()
    with calls(fixture, primary, firecrawl, exa):
        result = await web_search("q", fixture[2], language="ru", diagnostics=True)
        assert result.outcome == "empty"
        assert "search_engine_skipped:firecrawl:language_unsupported" in result.warnings
        assert "search_engine_skipped:exa:language_unsupported" in result.warnings
        assert result.requested_engines == ["general"]
        pinned = await web_search("q", fixture[2], engine="exa", page=2, diagnostics=True)
        assert pinned.outcome == "backend_unavailable"
        assert "search_engine_skipped:exa:paging_unsupported" in pinned.warnings
        firecrawl.assert_not_awaited()
        exa.assert_not_awaited()


async def test_searx_endpoint_cooldown_does_not_hide_independent_providers(fixture, store):
    EngineHealth(store).failed("searxng", "HTTP 429")
    primary = AsyncMock()
    firecrawl = AsyncMock(return_value=[{"url": "https://example.com/f", "title": "F"}])
    exa = AsyncMock()
    with calls(fixture, primary, firecrawl, exa):
        result = await web_search("q", fixture[2], diagnostics=True)
        assert result.outcome == "success"
        assert result.available_engines == ["firecrawl", "exa"]
        primary.assert_not_awaited()
        exa.assert_not_awaited()


async def test_missing_broker_socket_advances_to_next_provider(fixture):
    primary = AsyncMock(return_value={"results": [], "failures": []})
    firecrawl = AsyncMock(side_effect=FileNotFoundError("broker socket"))
    exa = AsyncMock(return_value=[{"url": "https://example.com/exa", "title": "A"}])
    with calls(fixture, primary, firecrawl, exa):
        result = await web_search("q", fixture[2], diagnostics=True)
        assert result.outcome == "success" and result.results[0].engines == ["exa"]
        assert result.engine_status["firecrawl"]["fault"] == "local_transport"
        firecrawl.assert_awaited_once()
        exa.assert_awaited_once()
