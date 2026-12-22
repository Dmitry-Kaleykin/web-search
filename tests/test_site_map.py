from __future__ import annotations

import gzip
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from web_research.config import Settings
from web_research.readers.http import HTTPReader
from web_research.search.site_map import SiteMapper
from web_research.server import web_search
from web_research.storage import SQLiteStore

BASE = "http://127.0.0.1"
SITE = BASE + "/docs/"
HEADERS = {"content-type": "application/xml"}


def sitemap(*urls):
    return (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(f"<url><loc>{url}</loc></url>" for url in urls)
        + "</urlset>"
    )


async def make_reader(handler):
    reader = HTTPReader(allow_private_urls=True)
    await reader._client.aclose()
    reader._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return reader


async def test_nested_sitemaps_llms_and_section_links_rank_and_deduplicate():
    requests = []

    def handle(request):
        requests.append(str(request.url))
        path = request.url.path
        if path == "/robots.txt":
            return httpx.Response(200, text=f"User-agent: *\nSitemap: {BASE}/index.xml")
        if path == "/docs/":
            return httpx.Response(
                200,
                text='<a href="api">Request interception</a>',
                headers={"content-type": "text/html"},
            )
        if path == "/llms.txt":
            return httpx.Response(200, text=f"[Request interception guide]({BASE}/docs/api)")
        if path == "/index.xml":
            return httpx.Response(
                200,
                text=f"""<sitemapindex>
                <sitemap><loc>{BASE}/urls.xml.gz</loc></sitemap>
                <sitemap><loc>http://192.168.1.1/private.xml</loc></sitemap>
                <sitemap><loc>{BASE}/index.xml</loc></sitemap></sitemapindex>""",
            )
        if path == "/urls.xml.gz":
            return httpx.Response(
                200,
                content=gzip.compress(
                    sitemap(
                        BASE + "/docs/api",
                        BASE + "/docs/request",
                        BASE + "/docs-other/request",
                        "http://192.168.1.1/request",
                    ).encode()
                ),
                headers=HEADERS,
            )
        return httpx.Response(404)

    reader = await make_reader(handle)
    try:
        inventory = await SiteMapper(reader, SITE).discover()
        ranked = inventory.ranked("request interception", page=1, limit=10)
        assert [x.url for x in ranked] == [BASE + "/docs/api", BASE + "/docs/request"]
        assert ranked[0].engines == ["site_links", "llms_txt", "sitemap"]
        assert "site_map_out_of_scope_url" in inventory.warnings
        assert BASE + "/docs/api" not in requests
        assert len(requests) == len(set(requests))
        assert all(url.startswith(BASE + "/") for url in requests)
        assert inventory.ranked("*", page=2, limit=1)[0].rank == 2
    finally:
        await reader.close()


async def test_redirect_is_checked_before_request_and_robots_are_respected():
    requests = []

    def handle(request):
        requests.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /docs/")
        if request.url.path == "/sitemap.xml":
            return httpx.Response(302, headers={"location": "http://192.168.1.1/internal"})
        return httpx.Response(404)

    reader = await make_reader(handle)
    try:
        result = await SiteMapper(reader, SITE).discover()
        assert "site_map_out_of_scope_or_robots" in result.warnings
        assert "site_map_robots_disallowed" in result.warnings
        assert SITE not in requests
        assert all(url.startswith(BASE + "/") for url in requests)
    finally:
        await reader.close()


async def test_xml_entities_are_rejected_without_fetching():
    def handle(request):
        if request.url.path == "/sitemap.xml":
            return httpx.Response(
                200,
                text='<!DOCTYPE urlset [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                "<urlset><url><loc>&x;</loc></url></urlset>",
            )
        return httpx.Response(404)

    reader = await make_reader(handle)
    try:
        result = await SiteMapper(reader, BASE).discover()
        assert not result.candidates
        assert "site_map_invalid_xml" in result.warnings
    finally:
        await reader.close()


async def test_denied_robots_does_not_trigger_discovery():
    requests = []

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(403)

    reader = await make_reader(handle)
    try:
        result = await SiteMapper(reader, BASE).discover()
        assert requests == ["/robots.txt"]
        assert "site_map_robots_unavailable" in result.warnings
    finally:
        await reader.close()


async def test_site_map_mcp_caches_metadata_and_never_uses_searxng(tmp_path):
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=sitemap(BASE + "/docs/request"))
        return httpx.Response(404)

    reader = await make_reader(handle)
    store = SQLiteStore(tmp_path / "cache.sqlite3")
    runtime = SimpleNamespace(reader=SimpleNamespace(primary=reader), store=store)
    ctx = SimpleNamespace(report_progress=AsyncMock())
    try:
        with (
            patch(
                "web_research.server.Settings.from_env", return_value=Settings(data_dir=tmp_path)
            ),
            patch("web_research.server._shared_reader_runtime", return_value=runtime),
            patch("web_research.server.SearXNGSearchProvider", side_effect=AssertionError),
        ):
            first = await web_search("request", ctx, mode="site_map", site=SITE)
            count = len(calls)
            second = await web_search("request", ctx, mode="site_map", site=SITE)
            assert first.outcome == "success"
            assert first.results[0].url == BASE + "/docs/request"
            assert second.cache_hit
            assert second.retrieved_at == first.retrieved_at
            assert second.warnings == first.warnings
            assert second.engine_health == {}
            assert len(calls) == count
            await web_search("request", ctx, mode="site_map", site=SITE, refresh=True)
            assert len(calls) > count
            with pytest.raises(ValueError, match="does not support"):
                await web_search("request", ctx, mode="site_map", site=SITE, time_range="year")
    finally:
        await reader.close()
        store.close()


async def test_isolated_site_mapper_uses_broker_for_all_metadata_requests(monkeypatch):
    from web_research.isolation.transport import BrokerTransport

    monkeypatch.setenv("WEB_SEARCH_ISOLATED_WORKER", "1")
    requests = []

    async def route(self, request):
        requests.append((request.method, str(request.url)))
        if request.url.path == "/sitemap.xml":
            return httpx.Response(200, text=sitemap("https://example.com/docs/reference"))
        return httpx.Response(404)

    monkeypatch.setattr(BrokerTransport, "handle_async_request", route)
    reader = HTTPReader()
    try:
        inventory = await SiteMapper(reader, "https://example.com/docs/").discover()
        assert "https://example.com/docs/reference" in inventory.candidates
        assert all(
            method == "GET" and url.startswith("https://example.com/") for method, url in requests
        )
        assert not any(url.endswith("/reference") for _, url in requests)
    finally:
        await reader.close()


async def test_request_budget_counts_redirects(monkeypatch):
    monkeypatch.setattr("web_research.search.site_map.MAX_FETCHES", 3)
    seen = []

    def handle(request):
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": f"/redirect-{len(seen)}"})

    reader = await make_reader(handle)
    try:
        inventory = await SiteMapper(reader, SITE).discover()
        assert len(seen) == 3
        assert "site_map_fetch_budget" in inventory.warnings
    finally:
        await reader.close()
