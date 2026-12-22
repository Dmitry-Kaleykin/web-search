from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..models import Document


class Reader(Protocol):
    async def read(self, url: str) -> Document: ...

    async def close(self) -> None: ...


class Renderer(Protocol):
    async def read(
        self,
        url: str,
        *,
        query: str | None = None,
        visual: bool = False,
        actions: list[dict] | None = None,
        selector: str | None = None,
    ) -> Document: ...

    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RenderBackend:
    """An ordered, capability-aware reader registration, not a network permission."""

    name: str
    reader: Renderer
    visual: bool = False
    actions: bool = False
    selector: bool = False
    timeout_seconds: float | None = None

    def supports(self, *, visual: bool, actions: bool, selector: bool) -> bool:
        return (
            (not visual or self.visual)
            and (not actions or self.actions)
            and (not selector or self.selector)
        )


def cap_content(content: str, max_chars: int, *, method: str) -> tuple[str, str | None]:
    """Bound document text at reader output.

    Cap extraction before caching so live reads, cached reads, and continuation snapshots
    share the same text. This memory/storage bound is separate from the smaller per-response
    output limit: callers can page through retained text, but not the discarded tail.
    A truncation warning exposes that limitation; this is not a research completion threshold.

    Returns the text and a warning string when it was capped, so the truncation is visible in
    the document rather than inferred from a short answer.
    """
    if max_chars <= 0 or len(content) <= max_chars:
        return content, None
    return content[:max_chars], f"content_truncated:{len(content)}>{max_chars}:{method}"
