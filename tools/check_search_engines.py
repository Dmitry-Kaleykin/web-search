#!/usr/bin/env python3
"""Probe selected search engines one at a time through the installed isolated MCP runtime."""

from __future__ import annotations

import argparse
import asyncio
import sys

from check_isolation import ROOT, CheckFailure, result_json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Generic, non-sensitive fixtures. Use --query to compare specific engine coverage/relevance.
CANDIDATES = {
    "brave": "Python asyncio TaskGroup cancellation",
    "yep": "Python asyncio TaskGroup cancellation",
    "fynd": "Python asyncio TaskGroup cancellation",
    "gabanza": "Python asyncio TaskGroup cancellation",
    "boardreader": "Python asyncio TaskGroup cancellation",
    "readerfunded": "open source software independent developers",
    "yandex": "Python asyncio TaskGroup cancellation",
    "firecrawl": "Python asyncio TaskGroup cancellation",
    "exa": "Python asyncio TaskGroup cancellation",
}


async def probe(engines: list[str], query: str | None) -> bool:
    params = StdioServerParameters(command=str(ROOT / "web-search-isolated"))
    all_ready = True
    async with (
        stdio_client(params) as streams,
        ClientSession(*streams, read_timeout_seconds=120) as session,
    ):
        await session.initialize()
        for engine in engines:
            try:
                output = result_json(
                    await session.call_tool(
                        "web_search",
                        {
                            "query": query or CANDIDATES.get(engine, "Python"),
                            "engine": engine,
                            "limit": 5,
                            "refresh": True,
                            "diagnostics": True,
                        },
                    )
                )
            except CheckFailure as exc:
                print(f"{engine}: MCP error ({exc})", flush=True)
                all_ready = False
                continue
            entry = (output.get("engine_status") or {}).get(engine, {})
            results = output.get("results") or []
            attributed = [hit for hit in results if engine in hit.get("engines", [])]
            ready = output.get("outcome") == "success" and bool(attributed)
            all_ready &= ready
            print(
                f"{engine}: {entry.get('status', 'unknown')}, "
                f"{len(attributed)} attributed results, outcome={output.get('outcome')}",
                flush=True,
            )
            for warning in output.get("warnings", []):
                print(f"  {warning}", flush=True)
            for hit in attributed[:3]:
                print(f"  {hit['title'][:140]} — {hit['url']}", flush=True)
    return all_ready


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", action="append", help="Repeat to select specific engines.")
    parser.add_argument("--query", help="Override the non-sensitive probe query.")
    args = parser.parse_args()
    if not asyncio.run(probe(args.engine or list(CANDIDATES), args.query)):
        sys.exit(1)


if __name__ == "__main__":
    main()
