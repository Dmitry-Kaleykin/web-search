"""Shared result normalization and HTTP retry policy for search backends."""

from __future__ import annotations

import math
import time
from email.utils import parsedate_to_datetime
from typing import Any

from ..dates import normalize_published_at
from ..models import SearchResult
from ..safety.urls import canonicalize_url


def parse_results(
    raw_results: list[Any],
    limit: int,
    seen: set[str],
    *,
    start_rank: int = 1,
) -> list[SearchResult]:
    results: list[SearchResult] = []
    for rank, item in enumerate(raw_results, start=start_rank):
        if not isinstance(item, dict) or not item.get("url"):
            continue
        try:
            canonical = canonicalize_url(str(item["url"]))
        except (TypeError, ValueError):
            continue
        if canonical in seen:
            continue
        seen.add(canonical)
        engines_value = item.get("engines") or item.get("engine") or []
        if isinstance(engines_value, str):
            engines = [engines_value]
        elif isinstance(engines_value, list):
            engines = [str(value) for value in engines_value]
        else:
            engines = []
        results.append(
            SearchResult(
                url=str(item["url"]),
                title=str(item.get("title") or canonical).strip(),
                snippet=str(item.get("content") or "").strip(),
                engines=engines,
                published_at=published_at(item),
                rank=rank,
                score=float(item.get("score") or 0.0),
            )
        )
        if len(results) >= limit:
            break
    return results


def retry_after_seconds(response: Any) -> float | None:
    value = response.headers.get("retry-after", "").strip()
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            seconds = date.timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(1.0, seconds) if math.isfinite(seconds) else None


def parse_engine_list(value: str | None) -> list[str]:
    if not value:
        return []
    seen: set[str] = set()
    engines: list[str] = []
    for part in value.split(","):
        name = part.strip()
        if name and name.lower() not in seen:
            seen.add(name.lower())
            engines.append(name)
    return engines


def published_at(item: dict[str, Any]) -> str | None:
    for key in ("publishedDate", "published_at", "date"):
        value = item.get(key)
        if value:
            normalized = normalize_published_at(value)
            if normalized:
                return normalized
    return None
