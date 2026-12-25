"""Ordered discovery routes. Query only the primary pool unless it produces no usable results."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Protocol

from ..models import SearchResult
from ..storage import SQLiteStore
from .base import SearchProvider, SearchProviderError, SearchRequest
from .common import parse_engine_list
from .keyless import ENDPOINTS, KeylessSearchProvider


class ManagedPool(SearchProvider, Protocol):
    healthy_engines: list[str]
    last_warnings: list[str]
    last_cache_hit: bool
    last_retrieved_at: str | None

    def cached_search(self, query: str, **kwargs) -> list[SearchResult] | None: ...
    def engine_report(self) -> dict[str, dict]: ...
    def reload_catalog(self) -> None: ...


def configured_engines(primary: str, reserve: str, fallback: str) -> list[str]:
    names = parse_engine_list(fallback)
    if unknown := set(names) - ENDPOINTS.keys():
        raise ValueError(f"Unknown keyless search providers: {', '.join(sorted(unknown))}")
    pool = parse_engine_list(",".join((primary, reserve)))
    if set(pool) & set(names):
        raise ValueError("Search provider names overlap with SearXNG engine names")
    return [*pool, *names]


class SearchRouter:
    def __init__(
        self,
        primary: ManagedPool,
        store: SQLiteStore,
        *,
        primary_engines: str,
        fallback_providers: str,
        engine: str | None,
        cache_ttl: int,
        fallback_timeout: float = 6,
    ):
        self.primary = primary
        self.store = store
        self.pool = parse_engine_list(primary_engines)
        self.providers = {
            name: KeylessSearchProvider(ENDPOINTS[name](), store, timeout=fallback_timeout)
            for name in parse_engine_list(fallback_providers)
        }
        self.engine = engine
        self.cache_ttl = cache_ttl
        self.last_requested_engines = [engine] if engine else list(self.pool)
        self.last_cache_hit = False
        self.last_retrieved_at: str | None = None
        self.last_warnings: list[str] = []

    @property
    def _routed_cache(self) -> bool:
        return self.engine in self.providers or (self.engine is None and bool(self.providers))

    def _cache_key(self, request: SearchRequest) -> str:
        value = [
            "search-router-v1",
            self.pool,
            list(self.providers),
            self.engine,
            request.query,
            request.limit,
            request.page,
            request.language,
            request.time_range,
        ]
        return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()

    def _primary_arguments(self, request: SearchRequest) -> dict:
        return dict(
            limit=request.limit,
            page=request.page,
            language=request.language,
            time_range=request.time_range,
            engines=",".join(self.last_requested_engines),
        )

    def _copy_primary(self) -> None:
        self.last_warnings.extend(self.primary.last_warnings)
        self.last_cache_hit = self.primary.last_cache_hit
        self.last_retrieved_at = self.primary.last_retrieved_at

    def cached_search(self, request: SearchRequest) -> list[SearchResult] | None:
        if self._routed_cache:
            cached = self.store.get_search_entry(self._cache_key(request), self.cache_ttl)
            if cached is None:
                return None
            self.last_cache_hit = True
            self.last_warnings = list(cached.warnings)
            self.last_retrieved_at = cached.retrieved_at
            if cached.requested_engines is not None:
                self.last_requested_engines = cached.requested_engines
            return cached.results
        if not self.last_requested_engines:
            return None
        results = self.primary.cached_search(request.query, **self._primary_arguments(request))
        if results is not None:
            self._copy_primary()
        return results

    def _cache(self, request: SearchRequest, results: list[SearchResult]) -> None:
        if results and self._routed_cache:
            self.store.put_search(
                self._cache_key(request),
                results,
                retrieved_at=self.last_retrieved_at,
                warnings=self.last_warnings,
                requested_engines=self.last_requested_engines,
            )

    async def search(self, request: SearchRequest, *, refresh: bool = False) -> list[SearchResult]:
        if not refresh:
            cached = self.cached_search(request)
            if cached is not None:
                return cached
        self.last_warnings = []
        self.last_cache_hit = False
        self.last_retrieved_at = None
        self.last_requested_engines = [self.engine] if self.engine else list(self.pool)
        completed = False
        failure: SearchProviderError | None = None
        if self.engine not in self.providers:
            try:
                if not self.last_requested_engines:
                    raise SearchProviderError("No search engines configured")
                results = await self.primary.search(
                    request.query,
                    refresh=refresh or self._routed_cache,
                    **self._primary_arguments(request),
                )
                completed = True
            except SearchProviderError as exc:
                failure = exc
                results = []
            finally:
                self._copy_primary()
            if results:
                self._cache(request, results)
                return results
            if self.engine or not self.providers:
                if failure:
                    raise failure
                return []
            if failure:
                self.last_warnings.append(f"search_primary_failed: {failure}")

        candidates = [self.engine] if self.engine else list(self.providers)
        for name in candidates:
            provider = self.providers[name]
            if reason := provider.endpoint.unsupported(request):
                self.last_warnings.append(f"search_engine_skipped:{name}:{reason}")
                if self.engine:
                    raise SearchProviderError(f"{name}: {reason}")
                continue
            if name not in self.last_requested_engines:
                self.last_requested_engines.append(name)
            try:
                results = await provider.search(request)
                completed = True
            except SearchProviderError as exc:
                failure = exc
                self.last_warnings.append(f"search_provider_failed:{name}: {exc}")
                continue
            self.last_retrieved_at = provider.last_retrieved_at
            if results:
                if self.engine is None:
                    self.last_warnings.append(f"search_fallback_used:{name}")
                self._cache(request, results)
                return results
        if not completed:
            raise failure or SearchProviderError("No provider supports the requested parameters")
        return []

    def reload_catalog(self) -> None:
        self.primary.reload_catalog()

    def engine_report(self) -> dict[str, dict]:
        report = self.primary.engine_report()
        for name, entry in report.items():
            if name != "searxng":
                entry["pool"] = "primary" if name in self.pool else "reserve"
        report.update(
            {
                name: {**provider.report(), "pool": "fallback"}
                for name, provider in self.providers.items()
            }
        )
        return report

    def engine_health(self) -> dict[str, str]:
        now = time.time()
        return {
            name: f"{entry['reason']} ({max(0, int((entry['retry_at'] or now) - now))}s; "
            f"{entry['status']})"
            for name, entry in self.engine_report().items()
            if entry["status"] in {"cooling_down", "recovering", "disabled", "missing"}
        }

    def available_engines(self) -> list[str]:
        waiting = {name.casefold() for name in self.engine_health()}
        return [
            name
            for name in [*self.primary.healthy_engines, *self.providers]
            if name.casefold() not in waiting
            and (name in self.providers or "searxng" not in waiting)
        ]

    async def close(self) -> None:
        try:
            await self.primary.close()
        finally:
            for provider in self.providers.values():
                await provider.close()
