"""Operator-controlled ordering of known, reviewed render backends."""

from __future__ import annotations

import asyncio

from ..config import Settings
from ..storage import SQLiteStore
from .base import RenderBackend
from .crawl4ai import Crawl4AIReader


def _chromium(
    settings: Settings, store: SQLiteStore, semaphore: asyncio.Semaphore
) -> RenderBackend:
    return RenderBackend(
        "chromium",
        Crawl4AIReader(
            store=store,
            browser_user_agent=settings.browser_user_agent,
            accept_language=settings.browser_accept_language,
            stealth=settings.browser_stealth,
            channel=settings.browser_channel,
            proxy=settings.browser_proxy,
            challenge_grace_seconds=settings.browser_challenge_grace_seconds,
            max_content_chars=settings.document_max_chars,
            max_concurrent_renders=settings.browser_max_concurrent_renders,
            render_semaphore=semaphore,
            allow_private_urls=settings.allow_private_urls,
            allow_proxy_fake_ips=settings.allow_proxy_fake_ips,
        ),
        visual=True,
        actions=True,
        selector=True,
    )


# Only explicitly reviewed factories belong here. No dynamic module or executable discovery.
_FACTORIES = {"chromium": _chromium}


def renderer_names(settings: Settings) -> tuple[str, ...]:
    names = tuple(name.strip() for name in settings.render_backends.split(",") if name.strip())
    if not names or len(set(names)) != len(names):
        raise ValueError("WEB_SEARCH_RENDER_BACKENDS must list unique backend names")
    unknown = set(names) - _FACTORIES.keys()
    if unknown:
        raise ValueError("Unsupported render backend(s): " + ", ".join(sorted(unknown)))
    # Retain the existing Chromium disable switch for compatibility.
    return tuple(name for name in names if name != "chromium" or settings.enable_crawl4ai)


def create_renderers(
    settings: Settings, *, store: SQLiteStore, semaphore: asyncio.Semaphore
) -> tuple[RenderBackend, ...]:
    return tuple(_FACTORIES[name](settings, store, semaphore) for name in renderer_names(settings))
