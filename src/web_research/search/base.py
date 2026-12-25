from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from ..models import SearchResult


@dataclass(frozen=True, slots=True)
class SearchRequest:
    query: str
    limit: int = 10
    page: int = 1
    language: str | None = None
    time_range: str | None = None


class SearchProviderError(RuntimeError):
    """An expected retrieval failure; another provider may still be available."""


class SearchProvider(Protocol):
    async def search(
        self,
        query: str,
        *,
        page: int = 1,
        language: str | None = None,
        time_range: str | None = None,
        categories: str | None = None,
        limit: int = 10,
        engines: str | None = None,
        refresh: bool = False,
    ) -> list[SearchResult]: ...

    async def close(self) -> None: ...
