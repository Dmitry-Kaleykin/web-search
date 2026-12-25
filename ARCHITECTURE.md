# Architecture

The [isolated macOS runtime](docs/isolation.md) packages the entire reader/search stack
in a network-disabled container. Its only external retrieval path is a dedicated native
macOS broker that enforces public-web HTTP(S) with a fixed header list, credentials kept outside,
and GET, HEAD or a bounded POST. The older Python entrypoint remains available for development and
does not provide this OS boundary.

The calling model owns research reasoning. The MCP server supplies discovery and source access.

```text
Calling model
  |-- web_search(query, language, time_range, page, limit, refresh, engine)
  |      |-- bounded dispatch queue
  |      |-- SQLite search cache and persisted engine cooldowns
  |      |-- provider router
  |      |     |-- one SearXNG request, pinned to primary or explicitly selected engine
  |      |     `-- empty/unavailable only: Exa -> Firecrawl through native broker
  |      `-- ranked search results and retrieval diagnostics
  |
  |-- read_url(selected URL, ...)
  |      |-- URL/DNS/redirect safety and shared retrieval limits
  |      |-- HTTP + Trafilatura / document parsing
  |      |-- conditional Chromium rendering and read-only controls
  |      `-- immutable pageable text, metadata, links, optional images
  |
  `-- chooses follow-ups, evaluates evidence, and writes the final cited answer
```

## Boundaries

`server.py` exposes exactly `web_search` and `read_url`. It does not import or instantiate the
retired research controller, agent, model clients, or reranker; those modules have been removed.
There is no server-side query planning,
claim extraction, coverage calculation, semantic relevance gate, source-count rule, or synthesis.
The model interprets untrusted source content and is responsible for its final answer.

The caller procedure lives once in packaged `research_workflow.md`. `workflow.py` supplies short
guidance only for empty searches, access failures, and incomplete/error pages.
These are suggestions, not a confidence score or stopping gate. The caller keeps a compact evidence
note in its conversation and continuation summaries. It ends with supported completion, unproductive
available search paths, or a blocked/limited partial result, preserving outstanding gaps.
Pi can load `integrations/pi/workflow.mjs` to inject the shared procedure whenever both direct tools
are active and the same workflow is absent from the system context. It adds no tools, model calls,
or external storage and respects other system instructions.

`web_search` has a configurable 30-second default deadline covering dispatch queue and upstream
request time. Cache lookup precedes the dispatch gate; valid hits return without waiting for another
query or reading the backend inventory. Fresh dispatches remain serialized and reload persisted
health/inventory after waiting; the router rechecks the cache under the gate. The primary pool is
an explicit general-web engine list. An opt-in reserve pool is selectable by `engine`, but not
queried by default. A route may fall back on keyless providers only if the primary search fails or
is empty; no provider is retried and partial results are not discarded. The router and registry
separate endpoint-specific request/response parsing from cooldowns, caching and result attribution.
The direct endpoints use `BrokerTransport` exclusively, even outside the worker (no direct host
fallback). Their health keys are scoped to the endpoint and network policy independently of
SearXNG's catalog fingerprint. The explicit site_map mode instead performs bounded same-origin
metadata and seed-page discovery through the HTTP reader; it neither queries SearXNG nor crawls
candidates. The caller may choose one configured engine or direct provider with `engine`. Explicit
selection disables routing fallback, is part of cache identity, and cannot bypass cooldowns or
introduce unconfigured engines.
Identical concurrent calls share one operation, including refreshes. Cancellation of the last waiter
propagates and closes the HTTP client. Successful empty searches are distinguished
from backend failures; partial upstream failures preserve returned results and diagnostics.
Search caches retain the original retrieval timestamp and warnings, including skipped engines.
Current engine cooldowns are reported separately so recovery does not erase a cached result's
limited retrieval conditions. Legacy cache rows explicitly report missing provenance.

`read_url` keeps the existing shared, bounded reader runtime, document safety, browser actions,
visual output, and snapshot pagination. Optional query-focused extraction chooses a content window;
it does not score evidence or claim that the page answers the question. Publication dates and page
status remain metadata for the calling model to inspect.
A CSS selector selects HTML subtrees before snapshotting. An ordered capability-aware rendering
chain is registered at runtime construction; backend order is included in cache identity.
See [reader extensions](docs/reader-extensions.md).
The doctor performs a cache-bypassing public documentation read through this same reader stack,
in addition to checking search and installed components. HTTP extraction resolves links against
the final page URL and HTML base before converting to Markdown.

## Compatibility

Tool names and the `read_url` schema are retained. The `web_search` input and output schemas change:
`effort` and `freshness` are replaced by search controls; `results` replace `answer_markdown`,
coverage, research traces, and synthesis outcomes. Clients must reload tool schemas after restart.
Sampling capability, sampling approval, model endpoints, and reranker endpoints are unnecessary.
The doctor and console report retrieval readiness without probing model services.

Retired Python research APIs, model/reranker settings, and their deterministic ledger evaluations
have been removed. The [historical design note](docs/legacy-research-architecture.md) points to their
Git revision. Existing SQLite `research_runs` and `events` tables remain untouched and are reported
as historical records; fresh stores create only caches, snapshots, engine health, and backend metadata. Production
research history belongs to the caller's session. See [README.md](README.md) for setup and limits.

## Evaluation boundaries

`web-search-eval check` exercises actual MCP retrieval against controlled responses, without network
or model calls. The console uses this mode and propagates failures. `web-search-eval retrieval`
records a live retrieval baseline. Neither mode grades research reasoning. `web-search-eval research`
explicitly invokes the configured Pi caller. Benchmark cases, the comparison policy, and the Pi
adapter are packaged under `benchmark_data/`, independent of checkout paths. Generated reports and
private caller logs stay outside the package.

`research_benchmark.py` is an opt-in evaluation runner, outside the production path. An isolated Pi
caller receives only the two actual MCP schemas. Controlled cases replace search/HTTP network
boundaries while retaining tool validation, reading, cache behavior, and outputs. Separate live cases
use the real network. Authored references check requested facts against quoted passages actually read;
final prose and the quality of the stopping rationale still require review. Time/call ceilings stop
evaluation runaway and fail the run; they are not evidence thresholds.

Engine access history and transactional recovery leases live in `search/health.py` and SQLite.
`engine_status`, requested engines and call timings are opt-in with `diagnostics=true`.
Default results retain evidence, original retrieval warnings, current cooldowns and eligible engines.
Per-engine timing headers can
verify successful empty execution; unsupported filters and absent attribution do not certify health.
Backend inventory is read from the local `/config` endpoint and cached, with explicit uncertainty if
it is unavailable. See [search availability](docs/search-availability.md) for the operational policy.
