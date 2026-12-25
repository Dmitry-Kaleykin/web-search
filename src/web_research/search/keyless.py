"""Anonymous search endpoints; all outbound HTTP uses the native broker, never host sockets."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from ..isolation.transport import POLICY_ID, BrokerFailure, BrokerTransport
from ..models import SearchResult
from ..storage import SQLiteStore
from .base import SearchProviderError, SearchRequest
from .common import parse_results, retry_after_seconds
from .health import EngineHealth


class KeylessEndpoint(Protocol):
    name: str

    def unsupported(self, request: SearchRequest) -> str | None: ...

    async def fetch(self, client: httpx.AsyncClient, request: SearchRequest) -> list[dict]: ...


class EndpointFailure(SearchProviderError):
    def __init__(self, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


def _status(response: httpx.Response) -> None:
    if not response.is_success:
        raise EndpointFailure(f"HTTP {response.status_code}", retry_after_seconds(response))


def _json(response: httpx.Response) -> dict:
    _status(response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise EndpointFailure("malformed JSON response") from exc
    if not isinstance(payload, dict):
        raise EndpointFailure("invalid JSON response")
    return payload


def _unsupported(request: SearchRequest, *, time_filter: bool = False) -> str | None:
    if request.page != 1:
        return "paging_unsupported"
    if request.language:
        return "language_unsupported"
    if request.time_range and not time_filter:
        return "time_filter_unsupported"
    return None


class FirecrawlEndpoint:
    name = "firecrawl"
    url = "https://api.firecrawl.dev/v2/search"

    def unsupported(self, request: SearchRequest) -> str | None:
        return _unsupported(request, time_filter=True)

    async def fetch(self, client: httpx.AsyncClient, request: SearchRequest) -> list[dict]:
        # Discovery only: don't request scraping or a generated answer.
        body = {"query": request.query, "limit": request.limit, "sources": ["web"]}
        if request.time_range:
            body["tbs"] = {"day": "qdr:d", "month": "qdr:m", "year": "qdr:y"}[request.time_range]
        payload = _json(await client.post(self.url, json=body))
        data = payload.get("data")
        if payload.get("success") is not True or not isinstance(data, dict):
            raise EndpointFailure("invalid search response")
        rows = data.get("web")
        if not isinstance(rows, list):
            raise EndpointFailure("missing web results array")
        if rows and not any(isinstance(row, dict) for row in rows):
            raise EndpointFailure("invalid web results array")
        return [
            {
                "url": row.get("url"),
                "title": row.get("title"),
                "content": row.get("description"),
                "published_at": row.get("publishedDate") or row.get("published_at"),
            }
            for row in rows
            if isinstance(row, dict)
        ]


class ExaEndpoint:
    name = "exa"
    url = "https://mcp.exa.ai/mcp?tools=web_search_exa"

    def unsupported(self, request: SearchRequest) -> str | None:
        return _unsupported(request)

    async def fetch(self, client: httpx.AsyncClient, request: SearchRequest) -> list[dict]:
        # Only the stateless public search tool; never expose or dispatch arbitrary remote tools.
        response = await client.post(
            self.url,
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "web_search_exa",
                    "arguments": {"query": request.query, "numResults": request.limit},
                },
            },
        )
        _status(response)
        if "text/event-stream" in response.headers.get("content-type", "").lower():
            payload = _rpc_event(response.text)
        else:
            payload = _json(response)
        if payload.get("jsonrpc") != "2.0" or payload.get("id") != 1:
            raise EndpointFailure("invalid MCP response")
        if "error" in payload:
            raise _rpc_error(payload.get("error"))
        result = payload.get("result")
        if not isinstance(result, dict):
            raise EndpointFailure("missing MCP result")
        if result.get("isError"):
            raise _rpc_error(result.get("content"))
        content = result.get("content")
        if not isinstance(content, list):
            raise EndpointFailure("missing MCP content")
        blocks = [
            item["text"]
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ]
        if not blocks:
            raise EndpointFailure("missing search text")
        rows = [row for block in blocks for row in _exa_rows(block)]
        if not rows and not all(
            block.strip().lower().rstrip(".")
            in {"no results found", "no search results found", "no results"}
            for block in blocks
        ):
            raise EndpointFailure("unrecognized search response format")
        return rows


def _rpc_event(text: str) -> dict:
    # The broker buffers bounded responses. A persistent SSE stream times out rather than
    # opening a second connection or requiring session-specific headers to be forwarded.
    for event in text.replace("\r\n", "\n").split("\n\n"):
        data = "\n".join(
            line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")
        )
        if not data:
            continue
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("id") == 1:
            return payload
    raise EndpointFailure("missing MCP response event")


def _rpc_error(value: object) -> EndpointFailure:
    # Do not log arbitrary remote text, which could contain the original search query.
    description = str(value).lower()
    if "429" in description or "rate limit" in description:
        return EndpointFailure("rate limit")
    if "403" in description or "access denied" in description:
        return EndpointFailure("access denied")
    return EndpointFailure("remote MCP error")


def _exa_rows(text: str) -> list[dict]:
    rows = []
    # The hosted tool returns labelled text rather than a structured search-results schema.
    # Require title and URL in the header, never treat a label inside highlights as a URL.
    for block in text.replace("\r\n", "\n").split("\n---\n"):
        row: dict = {}
        lines = []
        in_content = False
        for line in block.strip().splitlines():
            if in_content:
                lines.append(line)
            elif line.startswith(("Highlights:", "Text:", "Content:")):
                in_content = True
                lines.append(line.split(":", 1)[1].strip())
            elif line.startswith("Title:") and "title" not in row:
                row["title"] = line[6:].strip()
            elif line.startswith("URL:") and "url" not in row:
                row["url"] = line[4:].strip()
            elif line.startswith(("Published:", "Published Date:")):
                row["published_at"] = line.split(":", 1)[1].strip()
        if row.get("title") and row.get("url"):
            row["content"] = "\n".join(lines).strip()
            rows.append(row)
    return rows


class KeylessSearchProvider:
    """One fixed endpoint, health ledger + exclusive recovery lease, one request per attempt."""

    def __init__(self, endpoint: KeylessEndpoint, store: SQLiteStore, *, timeout: float = 6):
        self.endpoint = endpoint
        self.name = endpoint.name
        self.health = EngineHealth(store)
        self.health_key = f"provider:{self.name}:{POLICY_ID}"
        self.timeout = timeout
        self.last_retrieved_at: str | None = None
        self.last_warnings: list[str] = []
        self.client = httpx.AsyncClient(
            transport=BrokerTransport(),
            trust_env=False,
            follow_redirects=False,
            timeout=timeout,
            headers={"Accept": "application/json", "User-Agent": "LocalResearchBot/0.1"},
        )

    def report(self) -> dict:
        return self.health.snapshot([self.health_key])[self.health_key]

    async def close(self) -> None:
        await self.client.aclose()

    async def search(self, request: SearchRequest) -> list[SearchResult]:
        self.last_retrieved_at = None
        self.last_warnings = []
        if reason := self.endpoint.unsupported(request):
            raise SearchProviderError(reason)
        status = self.report()["status"]
        if status in {"cooling_down", "recovering"}:
            raise SearchProviderError(f"{self.name} is {status}")
        lease = None
        if status == "recovery_due":
            lease = self.health.claim(self.health_key, self.timeout + 5)
            if not lease:
                raise SearchProviderError(f"{self.name} recovery already in progress")
        started_at = self.health.clock()
        started = time.monotonic()
        try:
            async with asyncio.timeout(self.timeout):
                rows = await self.endpoint.fetch(self.client, request)
            normalized = []
            for row in rows:
                try:
                    url = urlsplit(str(row.get("url") or ""))
                    if url.scheme not in {"http", "https"} or not url.hostname:
                        continue
                except ValueError:
                    continue
                normalized.append({**row, "engine": self.name})
            results = parse_results(normalized, request.limit, set())
            if rows and not results:
                raise EndpointFailure("no valid search result URLs")
            self.last_retrieved_at = datetime.now(UTC).isoformat()
            self.health.succeeded(
                self.health_key,
                len(results),
                (time.monotonic() - started) * 1000,
                started_at=started_at,
            )
            return results
        except EndpointFailure as exc:
            self.health.failed(self.health_key, str(exc), exc.retry_after)
            raise
        except BrokerFailure as exc:
            reason = {
                "policy": "network policy refused search request",
                "too_large": "local network response byte limit",
                "cancelled": "local network request cancelled",
            }.get(exc.kind, "local network connection failure")
            self.health.failed(self.health_key, reason)
            raise SearchProviderError(reason) from exc
        except (httpx.HTTPError, OSError) as exc:
            # BrokerTransport's Unix-socket connect can fail with OSError (not HTTPError).
            self.health.failed(self.health_key, "local network connection failure")
            raise SearchProviderError(f"{self.name} transport failure") from exc
        finally:
            if lease:
                self.health.release(self.health_key, lease, inconclusive=True)


ENDPOINTS: dict[str, type[KeylessEndpoint]] = {
    "firecrawl": FirecrawlEndpoint,
    "exa": ExaEndpoint,
}
