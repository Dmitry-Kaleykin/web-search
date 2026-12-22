from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Sequence
from contextlib import suppress
from typing import Literal

from ..models import Document
from ..text import tokens
from .base import Reader, RenderBackend
from .quality import (
    cacheable_document,
    document_has_error,
    document_needs_rendering,
    has_meaningful_text,
)
from .selection import compile_selector

RenderMode = Literal["auto", "never", "always"]


class LayeredReader:
    def __init__(
        self,
        primary: Reader,
        browser: Reader | None = None,
        *,
        renderers: Sequence[RenderBackend] = (),
        read_semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.primary = primary
        # Legacy single-browser construction is retained for existing callers/tests.
        if browser is not None and renderers:
            raise ValueError("Supply either browser or renderers, not both")
        self.renderers = tuple(renderers) or (
            (RenderBackend("chromium", browser, visual=True, actions=True, selector=True),)
            if browser is not None
            else ()
        )
        if len({backend.name for backend in self.renderers}) != len(self.renderers):
            raise ValueError("Render backend names must be unique")
        self.browser = self.renderers[0].reader if self.renderers else None
        self.store = getattr(primary, "store", None)
        self._pending: dict[str, asyncio.Task] = {}
        self._waiters: dict[str, int] = {}
        self._read_limit = read_semaphore or asyncio.Semaphore(8)

    async def close(self) -> None:
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.primary.close()
        await asyncio.gather(*(backend.reader.close() for backend in self.renderers))

    async def read(
        self,
        url: str,
        *,
        render: RenderMode = "auto",
        query: str | None = None,
        max_age_seconds: int | None = None,
        visual: bool = False,
        page: int = 1,
        actions: list[dict] | None = None,
        selector: str | None = None,
    ) -> Document:
        if selector is not None:
            compile_selector(selector)
        variant = json.dumps(
            [
                url,
                render,
                query,
                visual,
                page,
                actions,
                selector,
                [backend.name for backend in self.renderers],
            ],
            sort_keys=True,
        )
        cache_key = "read:v5:" + hashlib.sha256(variant.encode()).hexdigest()
        ttl = (
            getattr(self.primary, "cache_ttl_seconds", 21600)
            if max_age_seconds is None
            else max_age_seconds
        )
        if self.store and ttl > 0 and not actions:
            cached = await asyncio.to_thread(self.store.get_document, cache_key, ttl)
            if cached and cacheable_document(cached):
                cached.warnings.append("cache_hit")
                return cached
        key = f"{cache_key}:{ttl}"
        if key not in self._pending:

            async def retrieve():
                async with self._read_limit:
                    result = await asyncio.wait_for(
                        self._read(
                            url,
                            render=render,
                            query=query,
                            max_age_seconds=max_age_seconds,
                            visual=visual,
                            page=page,
                            actions=actions,
                            selector=selector,
                        ),
                        timeout=90,
                    )
                    if self.store and not actions and cacheable_document(result):
                        await asyncio.to_thread(self.store.put_document, cache_key, result)
                    return result

            self._pending[key] = asyncio.create_task(retrieve())
            self._waiters[key] = 0
        task = self._pending[key]
        self._waiters[key] += 1
        try:
            return copy.deepcopy(await asyncio.shield(task))
        finally:
            self._waiters[key] -= 1
            if self._waiters[key] == 0:
                self._pending.pop(key, None)
                self._waiters.pop(key, None)
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task

    async def _read(
        self,
        url: str,
        *,
        render: RenderMode,
        query: str | None,
        max_age_seconds: int | None,
        visual: bool,
        page: int,
        actions: list[dict] | None,
        selector: str | None,
    ) -> Document:
        if render not in {"auto", "never", "always"}:
            raise ValueError(f"Unsupported render mode: {render}")
        primary_error: Exception | None = None
        document: Document | None = None
        try:
            from .http import HTTPReader

            if isinstance(self.primary, HTTPReader):
                document = await self.primary.read(
                    url,
                    max_age_seconds=max_age_seconds,
                    visual=visual,
                    page=page,
                    **({"selector": selector} if selector is not None else {}),
                )
            else:
                document = await self.primary.read(
                    url, **({"selector": selector} if selector is not None else {})
                )
        except Exception as exc:
            primary_error = exc
            from .http import ResponseTooLargeError, UnsupportedContentError

            if selector is not None and isinstance(primary_error, UnsupportedContentError):
                raise
            if (
                render != "always"
                and not visual
                and not actions
                and isinstance(primary_error, (ResponseTooLargeError, UnsupportedContentError))
            ):
                # A browser downloads the same bytes and cannot render a body the transfer
                # budget refused, or a format it has no extractor for. Escalating only doubles
                # the cost of giving the same answer, and a large object is where that hurts.
                raise primary_error from exc

        if document is not None and document.content_type in {
            "application/pdf",
            "image/png",
            "image/jpeg",
            "image/webp",
        }:
            return document
        # Text, JSON and XML are already documents, not browser applications. Rendering them
        # can corrupt whitespace/markup and offers no recovery from a missing query term.
        if (
            document is not None
            and document.content_type
            and document.content_type not in {"text/html", "application/xhtml+xml"}
            and not visual
            and not actions
        ):
            return document
        if render == "never":
            if document is not None:
                if _browser_recommended(document):
                    document.warnings.append("browser_render_skipped:render_never")
                return document
            assert primary_error is not None
            raise primary_error

        if (
            render == "auto"
            and not visual
            and not actions
            and document is not None
            and not _browser_recommended(document)
            and not _query_render_recommended(document, query)
        ):
            return document
        eligible = [
            backend
            for backend in self.renderers
            if backend.supports(visual=visual, actions=bool(actions), selector=selector is not None)
        ]
        if not eligible:
            if document is not None:
                document.warnings.append("browser_fallback_disabled")
                return document
            assert primary_error is not None
            raise primary_error

        failures: list[str] = []
        last_rendered: Document | None = None
        last_error: Exception | None = None
        for backend in eligible:
            kwargs = {}
            if query:
                kwargs["query"] = query
            if visual or actions:
                kwargs.update(query=query, visual=visual, actions=actions)
            if selector is not None:
                kwargs["selector"] = selector
            try:
                async with asyncio.timeout(backend.timeout_seconds):
                    rendered = await backend.reader.read(url, **kwargs)
            except Exception as exc:
                last_error = exc
                failures.append(f"render_backend_failed:{backend.name}:{type(exc).__name__}")
                # Never replay an interaction on another engine: it might already have occurred.
                if actions:
                    break
                continue
            if not _render_incomplete(rendered, visual=visual):
                rendered.warnings.extend(failures)
                return rendered
            if visual and not rendered.images:
                rendered.warnings.append("browser_output_incomplete:missing_visual")
            last_rendered = rendered
            failures.append(f"render_backend_incomplete:{backend.name}")
            if actions:
                break

        if last_rendered is not None and (
            actions
            or (visual and last_rendered.images)
            or not (document is not None and cacheable_document(document))
        ):
            last_rendered.warnings.extend(failures)
            return last_rendered
        if document is not None:
            document.warnings.extend(failures)
            if last_rendered is not None:
                document.warnings.append("browser_result_rejected:incomplete_or_error")
            else:
                document.warnings.append(
                    f"browser_fallback_failed:{type(last_error).__name__}:{last_error}"
                )
            return document
        assert primary_error is not None
        raise RuntimeError(
            f"Both HTTP and browser readers failed. HTTP: {primary_error}; browser: {last_error}"
        ) from last_error


def _render_incomplete(document: Document, *, visual: bool = False) -> bool:
    return (
        (visual and not document.images)
        or document_has_error(document)
        or document_needs_rendering(document)
        or (not has_meaningful_text(document.content) and not document.images)
        or any(w.startswith("browser_output_incomplete:") for w in document.warnings)
    )


def _browser_recommended(document: Document) -> bool:
    return document_needs_rendering(document)


def _query_render_recommended(document: Document, query: str | None) -> bool:
    if not query or document.method.startswith("crawl4ai"):
        return False
    query_tokens = tokens(query)
    # A Jaccard denominator grows with page length: it treated complete long docs as missing
    # relevant terms and launched Chromium unnecessarily. Check term presence instead.
    title_matches = bool(query_tokens & tokens(document.title))
    return title_matches and query_tokens.isdisjoint(tokens(document.content))
