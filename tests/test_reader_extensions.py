from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from web_research.models import Document
from web_research.readers.base import RenderBackend
from web_research.readers.http import HTTPReader
from web_research.readers.router import LayeredReader
from web_research.readers.selection import select_html
from web_research.readers.settling import settle_content
from web_research.storage import SQLiteStore

URL = "http://127.0.0.1/example"


def test_selection_preserves_code_tables_links_and_deduplicates_nested_matches():
    selection = select_html(
        """<html><head><base href="/docs/"></head><body>
        <aside>Unrelated</aside><main><div class="part">Chosen <a href="next">Link</a>
        <pre>if x:\n    print(x)</pre><table><tr><td>A</td><td>B</td></tr></table>
        <script>not content</script></div></main></body></html>""",
        URL,
        "main, .part",
    )
    assert selection.content.count("Chosen") == 1
    assert "Unrelated" not in selection.content
    assert "not content" not in selection.content
    assert "if x:\n    print(x)" in selection.content
    assert "A\tB" in selection.content
    assert selection.links == ["http://127.0.0.1/docs/next"]
    with pytest.raises(ValueError):
        select_html("<p>hi</p>", URL, "main[")


async def test_selector_is_part_of_cache_identity_and_does_not_poison_full_read(tmp_path):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200,
            text="<html><title>Example</title><body>"
            "<main>Primary main content</main><aside>Specific note</aside>"
            "</body></html>",
            headers={"content-type": "text/html"},
        )

    store = SQLiteStore(tmp_path / "docs.sqlite3")
    primary = HTTPReader(store=store, allow_private_urls=True)
    await primary._client.aclose()
    primary._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    router = LayeredReader(primary)
    try:
        full = await router.read(URL, render="never")
        selected = await router.read(URL, render="never", selector="aside")
        cached = await router.read(URL, render="never", selector="aside")
        assert "Primary main content" in full.content
        assert selected.content == cached.content == "Specific note"
        assert "cache_hit" in cached.warnings
        assert len(calls) == 2
        missing = await router.read(URL, render="never", selector=".missing")
        assert missing.content == ""
        assert "browser_recommended:selector_empty" in missing.warnings
        assert "Primary main content" in (await router.read(URL, render="never")).content
    finally:
        await router.close()
        store.close()


def backend(name, result=None, *, error=None, **capabilities):
    reader = SimpleNamespace(
        read=AsyncMock(return_value=result, side_effect=error), close=AsyncMock()
    )
    return RenderBackend(name, reader, **capabilities)


def doc(content, method, warnings=None):
    return Document(URL, URL, "Example", content, method, warnings=warnings or [])


async def test_primary_renderer_is_replaced_on_incomplete_or_error_and_skipped_for_unsupported():
    primary = backend("http", doc("Loading", "http")).reader
    first = backend("lightweight", doc("Loading", "lightweight"))
    second = backend("chromium", doc("Recovered article", "chromium"), visual=True, actions=True)
    router = LayeredReader(primary, renderers=[first, second])
    try:
        result = await router.read(URL)
        assert result.method == "chromium"
        assert "render_backend_incomplete:lightweight" in result.warnings
        first.reader.read.reset_mock()
        result = await router.read(URL, actions=[{"kind": "scroll"}])
        assert result.method == "chromium"
        first.reader.read.assert_not_awaited()
    finally:
        await router.close()
    first.reader.close.assert_awaited_once()
    second.reader.close.assert_awaited_once()


async def test_actions_are_never_replayed_after_a_backend_failure():
    primary = backend("http", doc("Static text", "http")).reader
    first = backend("first", error=RuntimeError("interaction failed"), actions=True)
    second = backend("second", doc("Rendered", "second"), actions=True)
    result = await LayeredReader(primary, renderers=[first, second]).read(
        URL, actions=[{"kind": "click", "selector": "button"}]
    )
    assert result.method == "http"
    assert any(w.startswith("browser_fallback_failed:") for w in result.warnings)
    second.reader.read.assert_not_awaited()


async def test_readiness_waits_only_for_a_loading_shell():
    now = [0.0]
    state = {"body": "Loading", "rootEmpty": True}

    async def wait(ms):
        now[0] += ms / 1000
        if now[0] >= 0.5:
            state.update(body="Loaded article", rootEmpty=False)

    page = SimpleNamespace(
        evaluate=AsyncMock(side_effect=lambda *_: state.copy()),
        wait_for_timeout=AsyncMock(side_effect=wait),
    )
    assert await settle_content(page, clock=lambda: now[0]) == (500, True)
    page.wait_for_timeout.reset_mock()
    assert await settle_content(page) is None
    page.wait_for_timeout.assert_not_awaited()


async def test_readiness_wait_is_bounded():
    now = [0.0]

    async def wait(ms):
        now[0] += ms / 1000

    page = SimpleNamespace(
        evaluate=AsyncMock(return_value={"body": "Loading", "rootEmpty": True}),
        wait_for_timeout=AsyncMock(side_effect=wait),
    )
    assert await settle_content(page, budget_seconds=0.5, clock=lambda: now[0]) == (500, False)


def test_renderer_registry_only_allows_reviewed_backends():
    from web_research.config import Settings
    from web_research.readers.registry import renderer_names

    assert renderer_names(Settings()) == ("chromium",)
    assert renderer_names(Settings(enable_crawl4ai=False)) == ()
    with pytest.raises(ValueError, match="Unsupported render backend"):
        renderer_names(Settings(render_backends="obscura,chromium"))
    with pytest.raises(ValueError, match="unique"):
        renderer_names(Settings(render_backends="chromium,chromium"))
