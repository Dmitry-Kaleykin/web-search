"""Bounded post-navigation readiness check for delayed JavaScript content."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .quality import has_meaningful_text, rendering_signals

# Only inspect the live document. Do not execute any caller-supplied expression.
_PROBE = """(selector = null) => {
    const body = document.body;
    const root = document.querySelector('#app,#root,#__next,#__nuxt,app-root');
    const chosen = selector ? document.querySelector(selector) : null;
    return {
        body: (body?.innerText || '').trim().slice(0, 4000),
        rootEmpty: !!root && !!document.scripts.length &&
            !(root.innerText || '').trim(),
        selected: selector ? (chosen?.innerText || '').trim().slice(0, 4000) : null
    };
}"""


async def settle_content(
    page: Any,
    *,
    selector: str | None = None,
    budget_seconds: float = 3.0,
    poll_ms: int = 250,
    clock=time.monotonic,
) -> tuple[int, bool] | None:
    """Return elapsed time and readiness only if a strong shell signal caused a wait."""
    started = clock()
    waited = False
    while True:
        remaining = budget_seconds - (clock() - started)
        if remaining <= 0:
            return (int((clock() - started) * 1000), False) if waited else None
        try:
            async with asyncio.timeout(min(remaining, 1.0)):
                state = (
                    await page.evaluate(_PROBE, selector)
                    if selector
                    else await page.evaluate(_PROBE)
                )
        except Exception:
            return (int((clock() - started) * 1000), False) if waited else None
        if not isinstance(state, dict) or not isinstance(state.get("body"), str):
            return None
        body = state["body"]
        pending = (
            not has_meaningful_text(body)
            or bool(rendering_signals(body))
            or bool(state.get("rootEmpty"))
            or (selector is not None and not has_meaningful_text(state.get("selected") or ""))
        )
        if not pending:
            return (int((clock() - started) * 1000), True) if waited else None
        waited = True
        remaining = budget_seconds - (clock() - started)
        if remaining <= 0:
            return int((clock() - started) * 1000), False
        try:
            async with asyncio.timeout(remaining):
                await page.wait_for_timeout(min(poll_ms, max(1, int(remaining * 1000))))
        except Exception:
            return int((clock() - started) * 1000), False
