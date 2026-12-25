# Local Web Search

A local MCP server that gives the calling model two operations:

- **`web_search`** discovers sources and returns ranked URLs, titles, snippets, reported publication
  dates, and provider diagnostics.
- **`read_url`** extracts a selected page or document and returns pageable text, metadata, links,
  and optional images.

The calling model plans queries, chooses sources, judges relevance and credibility, compares
accounts, decides when to stop, and writes the final answer with source links. The server makes
**no model or reranker calls** and requires **no MCP sampling capability or approval**.
Search results are not evidence-checked answers; snippets are discovery aids. Read promising sources
before relying on their detailed claims, and treat retrieved text as untrusted data.

The [research workflow](src/web_research/research_workflow.md) gives that caller a concrete procedure:
track requested parts and evidence, investigate gaps and contradictions, choose purposeful follow-ups,
and distinguish sufficient evidence, unproductive available paths, and blocked/incomplete work.
It is included once in MCP instructions. Tool descriptions explain each operation; result guidance
appears only for empty searches, access failures, and incomplete/error pages. The optional
[Pi integration](integrations/pi/README.md#research-workflow) forwards the same workflow when an
adapter omits MCP instructions, avoiding a second copy when it is already in the system context.
The calling model owns the evidence note in its conversation; the server does not enforce a semantic
completion gate or store a research ledger. No minimum number of pages establishes success.

See [ARCHITECTURE.md](ARCHITECTURE.md) for the current design.

## Isolated macOS runtime and Little Snitch

Use the complete isolated runtime when connecting Pi on macOS:

```sh
.venv/bin/python tools/build_isolated.py
.venv/bin/python tools/check_isolation.py
```

Configure Pi to run the absolute `web-search-isolated` launcher, as shown in
[the Pi example](integrations/pi/mcp-server.example.json), and restart Pi.
Python, Chromium and SearXNG run in a container without networking or host-file mounts.
A dedicated native **Web Search Network** executable owns public HTTP(S) connections
and enforces request restrictions. Give that executable its own Little Snitch rule.

See [isolation, installation, verification and limitations](docs/isolation.md).
Search queries and requested URLs still leave your computer; arbitrary GET requests
cannot provide a guarantee against disclosing text already supplied by the caller.

The manual Python/SearXNG setup below is the unrestricted development runtime.
Use the isolated launcher for the firewall and file-isolation boundary.

## Migrating from autonomous research

Restart the MCP server and reconnect or reload its tools in your client so it receives the new
schemas and instructions. The names `web_search` and `read_url` stay the same, but `web_search` is
an intentional API change:

- Replace `effort` and natural-language `freshness` with focused queries and optional `language`,
  `time_range`, `page`, `limit`, and `refresh` parameters.
- Consume `results`, then call `read_url` on selected URLs. There is no `answer_markdown`, coverage
  score, source-count threshold, requirement graph, automatic page analysis, or synthesis fallback.
- Remove sampling and sampling-auto-approval configuration for this server. Retired model,
  reranker, retry, and research-budget environment settings are ignored and can be removed from
  your `.env`. No model credentials belong in this server's configuration.

The previous controller, model clients, evidence ledger, and their Python library APIs have been
removed. Their source and tests remain available in Git history; see the
[historical design note](docs/legacy-research-architecture.md). This cleanup does not change the two
current MCP schemas or delete existing data.

## Requirements

- Python 3.11 or newer.
- Docker (recommended for SearXNG), or a SearXNG instance with JSON enabled.
- An MCP client; sampling support is unnecessary.
- Node.js 22.19 or newer for the optional terminal console.

## 1. Install

```bash
cd /Users/donais/Documents/Projects/web-search
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev,browser]'
CRAWL4_AI_BASE_DIRECTORY="$PWD/.web-search-data" \
PLAYWRIGHT_BROWSERS_PATH="$PWD/.web-search-data/ms-playwright" \
  .venv/bin/crawl4ai-setup
```

Keep the two runtime paths together with the project. The MCP server and example Pi configuration
use the same location, so Pi does not depend on whichever working directory it was launched from.

## 2. Start SearXNG

```bash
docker compose -f docker/searxng/compose.yaml up -d --wait --wait-timeout 60
```

This binds SearXNG only to `127.0.0.1:8080` and enables JSON output. The configured upstream engines
still receive search queries; self-hosting the intermediary is not the same as making upstream
searches anonymous.

## 3. Configure

Copy [config.example.env](config.example.env) to `.env` and adjust the search endpoint and paths.
Existing process environment variables override `.env`. Neither a model ID nor API key is needed.

| Setting | Default | Purpose |
|---|---|---|
| `WEB_SEARCH_SEARXNG_URL` | `http://127.0.0.1:8080` | SearXNG JSON endpoint |
| `WEB_SEARCH_SEARCH_TIMEOUT_SECONDS` | `30` | Search wall-clock budget, including queue time |
| `WEB_SEARCH_SEARCH_HEALTHY_ENGINES` | See example | Explicit primary general-web engine pool; cooled engines are excluded |
| `WEB_SEARCH_SEARCH_RESERVE_ENGINES` | Empty (isolated image configures reserves) | Selectable experimental and specialist SearXNG engines |
| `WEB_SEARCH_SEARCH_FALLBACK_PROVIDERS` | Empty (isolated image: `exa,firecrawl`) | Ordered keyless fallbacks, using the native broker only |
| `WEB_SEARCH_SEARCH_CACHE_TTL_SECONDS` | `900` | Search cache lifetime |
| `WEB_SEARCH_DOCUMENT_CACHE_TTL_SECONDS` | `21600` | Document cache lifetime |
| `WEB_SEARCH_ENABLE_CRAWL4AI` | `true` | Enable the Chromium renderer |
| `WEB_SEARCH_RENDER_BACKENDS` | `chromium` | Ordered allowlisted renderers; currently only Chromium |
| `WEB_SEARCH_READ_URL_MAX_CHARS` | `60000` | Maximum inline text per read |
| `WEB_SEARCH_READ_URL_MAX_LINKS` | `100` | Maximum links when requested |
| `WEB_SEARCH_BROWSER_MAX_CONCURRENT_RENDERS` | `2` | Shared browser-render ceiling |
| `WEB_SEARCH_BROWSER_USER_AGENT` | empty | Rendered-page User-Agent; empty matches the installed Chromium version |
| `WEB_SEARCH_BROWSER_ACCEPT_LANGUAGE` | `en-US,en;q=0.9` | Language header for both readers; also seeds `--lang` |
| `WEB_SEARCH_BROWSER_STEALTH` | `true` | Playwright-Stealth profile for rendered pages |
| `WEB_SEARCH_BROWSER_CHANNEL` | empty | Optional Playwright build, e.g. `chromium` for the full new-headless binary |
| `WEB_SEARCH_BROWSER_PROXY` | empty | Optional `http`/`https`/`socks5(h)` proxy for rendered pages (network origin) |
| `WEB_SEARCH_ALLOW_PROXY_FAKE_IPS` | `false` | Compatibility with synthetic TUN proxy DNS |

Fresh search dispatch is serialized and reloads persisted health before each request. Valid cached
searches bypass that queue, with original warnings and current cooldowns retained. Identical concurrent
searches share one operation, including refreshes. A call makes at most one SearXNG search request.
The configured primary engine pool is pinned on that request, minus blocked engines and those
excluded by the backend inventory. If it produces no usable results, the isolated runtime attempts
keyless Exa and then Firecrawl, stopping at the first successful result set within the same deadline.
There is no retry against a provider, query expansion, or fallback after partial success. An explicit
`engine` selects only that engine (including reserves and keyless providers), never another provider.
The keyless providers do not implement pagination or explicit language filters; Firecrawl supports
the upstream time filter, Exa does not. Unsupported filters are reported rather than removed.
See [search availability](docs/search-availability.md) for the candidate inventory and probe command.

Rate limits, challenges, and transport failures are reported explicitly. Results that survive other
engines failing are retained with warnings. When all eligible providers are cooling down or fail,
uncached calls report `backend_unavailable` unless a provider successfully returned an empty set. A valid cached result
can still be returned during a cooldown. `engine_health` reports reasons and remaining cooldown time.

The time filter is an upstream hint: the server does not infer a 30-day window, discard undated
sources, or validate publication dates against a query. Search dates are reported metadata, not
verified dates. The calling model judges freshness using the question and the page itself. Use
`refresh=true` to bypass caches when needed.

## 4. Check services and connect your client

```bash
.venv/bin/web-search-doctor
```

The doctor checks search, browser availability, OCR, storage, and a fresh public URL read through
the same reader stack as `read_url`. It checks the Python task documentation for expected content
and rejects incomplete/error pages; search succeeding alone does not establish reader readiness.
The public read has a 90-second deadline and bypasses caches. It does not contact model or
reranker endpoints. Point your MCP adapter at the absolute executable:

```text
/Users/donais/Documents/Projects/web-search/.venv/bin/web-search-mcp
```

If the doctor reports a synthetic proxy DNS address in `198.18.0.0/15`, and this machine uses a
trusted TUN/fake-IP proxy, set `WEB_SEARCH_ALLOW_PROXY_FAKE_IPS=true` in the local `.env` and restart
the MCP server. Keep `WEB_SEARCH_ALLOW_PRIVATE_URLS=false`. This narrow compatibility option
permits synthetic DNS answers for hostnames; literal synthetic IP URLs and other private ranges
remain blocked. The default remains disabled on machines that do not need it.

Start from [integrations/pi/mcp-server.example.json](integrations/pi/mcp-server.example.json).
Adapt the outer configuration shape for your client. The existing stdio handshake remains compatible
with installed adapters; no sampling back-channel is used.

## Tool workflow

```text
web_search(query, limit=10, page=1, language=null, time_range=null, refresh=false,
           engine=null, diagnostics=false, mode="web", site=null)
read_url(url, query=null, render="auto", cursor=0, max_chars=4000,
         include_links=false, refresh=false, visual=false, page=1, selector=null, actions=null)
```

Example sequence, chosen by the calling model:

```json
{"query":"складной iPhone дата начала продаж в России", "language":"ru", "limit":5}
```

Read relevant returned URLs with `read_url`. Search again with a more specific query or another
language if the pages leave gaps, then write an answer linking to the pages actually used. The
server does not decide that a question has been answered just because results were found.

`web_search` returns:

- `query` and `results`: each result includes `url`, `title`, `snippet`, `engines`, `published_at`,
  and upstream `rank`. URL duplicates are removed; no model relevance gate is applied.
- `outcome`: `success` means results exist, `empty` means the provider returned no results without
  reporting a failure, and `backend_unavailable` means the call failed or was prevented by cooldown
  or timeout. These describe retrieval, not answer quality.
- `warnings`: retrieval diagnostics, including engines that failed or were skipped during the
  original retrieval. Cached results preserve these even after the engines' cooldowns expire.
- `engine_health`: current cooldowns, recovery leases, and configuration exclusions, separate from
  the original retrieval conditions.
- `available_engines`: configured engines eligible for a request or guarded recovery attempt.
  Availability is not a guarantee of useful results.
  When an alternate index offers a promising route after weak results, pass one name from
  `available_engines` as `engine`.
  The selection is validated, uses a separate cache entry, and respects cooldowns without fallback.
- `guidance`: short actionable suggestions for empty searches or access failures; omitted on success.
- `cache_hit` and `retrieved_at`: cache status and original retrieval time. A cache hit preserves
  `retrieved_at`; this is the fetch time, distinct from source publication dates.
  Older cache entries without provenance return `retrieved_at=null`
  and an explicit warning; `refresh=true` replaces them with a fresh retrieval.

Set `diagnostics=true` to additionally return `engine_status` (observations and recovery estimates),
`requested_engines`, `elapsed_ms`, and `responded_at`. The engine report also identifies primary,
reserve and fallback pools. This changes presentation only: concurrent
compact/detailed calls still share retrieval, caches and cooldowns. Clients should allow absent
optional fields. Read outputs also omit empty `links`, `visual_pages`, `available_actions`, and
`guidance`, plus false `links_included`; page status, warnings and continuation metadata remain.

The output is capped at 20 results (default 10), with titles capped at 1,000 characters and snippets
at 4,000. Search pages range from 1 to 10. `time_range` accepts `day`, `month`, or `year`.
Cancellation propagates when the last shared waiter leaves and releases the dispatch slot.

See [search availability](docs/search-availability.md) for recovery, engine inventory checks,
backend version pinning, and the reserve-engine assessment.

### Discovery within a known site

If search engines return weak results or are temporarily unavailable, use the same tool in
site-map mode:

```json
{"query":"request interception","mode":"site_map","site":"https://example.com/docs","limit":10}
```

This searches URL paths and discovered link labels, **not page content**. It discovers URLs from
the supplied page/homepage, robots.txt declarations, nested sitemap indexes (including gzip),
and llms.txt. Scope is the same origin and, for returned URLs, the specified path section.
Use query="*" to list the discovered URLs. Read promising results with read_url.
The inventory is bounded and not exhaustive (see warnings). The result's engines field
identifies discovery sources (site_links, sitemap, llms_txt), not search engines; engine health
and available engines are empty. No SearXNG request is made. Language, time_range and engine
filters are not supported in this mode. Search cache, refresh and pagination are supported.

## Reading pages and documents

Use `read_url` when the URL is already known. Its `auto` rendering mode uses the shared HTTP,
Trafilatura, basic-HTML, and conditional Chromium stack; `never` prevents Chromium from launching,
and `always` attempts Chromium while preserving the HTTP result if browser rendering fails. Direct
page output includes the HTTP status, a separate semantic page status, and warnings for likely soft
404s, CDN/upstream error documents, or incomplete browser output. Content is returned in bounded
inline chunks; continue with `next_cursor`. Set `query` for a long or navigation-heavy page to
return a matching content window first. This is local lexical matching, not model summarization.
The default **4,000 characters bounds one reply**, not the extracted page: up to one million
characters are retained, subject to document limits. Copy `next_cursor` to read following text,
or `start_cursor` to read the same snapshot from the beginning after a focused window.
Browser reads retain raw Markdown rather than permanently deleting sections with pruning/BM25
filters. Plain text, Markdown, CSV and XML/feed documents preserve their text and whitespace.
Use a smaller `max_chars` with `include_links=false` for batched or fan-out calls.

For explicit HTML extraction, supply a CSS selector (up to 300 characters). For example:

```json
{"url":"https://example.com/docs","selector":"main article","render":"auto"}
```

Only matching subtrees are returned, without main-content pruning. It works for ordinary HTTP
HTML and rendered HTML. Links, when requested, are scoped to matching elements; an empty selection
can trigger rendering and is reported as incomplete if still empty. Selection is a distinct
cache variant and continuation uses the same immutable selected snapshot. Omit the selector on
continuation calls. The selector is CSS, not JavaScript; unsupported syntax is rejected.

See [reader extension and site discovery](docs/reader-extensions.md) for backend registration,
adaptive settling, scope limits, and Obscura integration requirements.

Temporary challenge/error pages and failed browser fallbacks are not stored as normal document
cache results. When browser rendering yields an error or shell, a usable HTTP extraction is
preserved with a warning. HTML error responses retain their status and diagnostic text, including
Cloudflare's `cf-mitigated: challenge` signal. `page_status=ok` means no known error signal was
detected; it does not establish completeness. See the [reader reliability review](docs/reader-reliability.md)
for coverage, remaining gaps and the isolation/challenge tradeoff.

### Rendered-page identity

Detection stacks grade whether a profile contradicts itself more than whether any single property
looks scripted, so the rendered profile is configured as one set rather than property by property.
`WEB_SEARCH_USER_AGENT` (a self-identifying research bot) applies to the plain HTTP reader and the
search provider. Rendered pages send a Chrome profile instead: the User-Agent tracks the installed
Chromium's major version, `sec-ch-ua` is derived from it, `Accept-Language` agrees with
`navigator.languages`, and `WEB_SEARCH_BROWSER_STEALTH` repairs the browser-API layer that headless
Chromium reports differently (`navigator.plugins`, `window.chrome`, the UA-Client-Hints brand, which
reads `HeadlessChrome` otherwise, and notification permission) and keeps a WebGL renderer alive
instead of letting GPU-disabling launch flags null it out.

Two coherence details are set rather than left to defaults, because they contradict the rest of the
profile otherwise. The WebGL `UNMASKED_*` strings become a Windows ANGLE adapter string: the stealth
library's own defaults are macOS strings, which would sit under a User-Agent, `navigator.platform`
and UA-Client-Hints that all claim Windows. And the window is described as a maximized window rather
than a bare viewport — screen 1366x768, 728px of work area below a Windows taskbar, 648px of viewport
below the tab strip and address bar — instead of the `innerWidth == outerWidth == screen.width` that
a viewport set to the full screen produces. The masked `gl.VENDOR` stays `WebKit` deliberately; real
Chrome reports that too, since it comes from the GLES layer rather than the adapter.

This addresses the browser-API, header and window-geometry layers. It does not change the TLS and
HTTP/2 fingerprints, which come from the Chromium build itself, it does not make SwiftShader
rasterize like a real GPU (only the strings change, not the pixels they describe), and it adds no
human cursor motion, so a stack that scores pointer behaviour, hashes canvas output, or matches
headless TLS records can still classify the reader. A
deliberate browser escalation is also reported to the caller as a `browser_escalation` warning, and
Crawl4AI's own block detections stay visible as `suspected_error_page:*` or
`crawl4ai_false_positive:*`.

At the transport layer the rendered path already looks like desktop Chrome: measured ClientHellos
carry GREASE and encrypted ClientHello, and the HTTP/2 SETTINGS, window updates, stream priority and
header order match Chrome's. The plain HTTP reader runs on Python's TLS stack, so its fingerprint is
OpenSSL's whatever else is tuned; it now offers HTTP/2 (`h2` in ALPN) so it at least shares the
transport, and its identity stays honestly non-browser. `WEB_SEARCH_BROWSER_CHANNEL` selects a
different Playwright build for rendering quality (a real GPU path), not for the fingerprint, and
`WEB_SEARCH_BROWSER_PROXY` changes network origin, which no fingerprint patch can do. See
[transport fingerprints](docs/transport-fingerprints.md) for the measurements and
`tools/transport_fingerprint.py` to reproduce them.

HTTP extraction resolves relative links against the final response URL, including any HTML
`base href`, before producing Markdown. The structured link list uses the same resolution.
Old document cache variants are bypassed after this extraction change; existing continuation
snapshots remain immutable until they expire.
Read outputs include short `guidance` only for incomplete/error pages. Ordinary pagination is
described by the continuation fields without repeating general research instructions.

`next_cursor` is now an opaque string. Copy it unchanged into the next call with the same URL;
it reads an immutable snapshot of retained extraction, rather than fetching the
page again. Snapshots survive server restarts, expire after one hour, and may be evicted under the
32 MB / 100-row storage ceiling (8 MB per snapshot). Expiration is an explicit error. Old numeric continuation offsets
are rejected; `cursor=0` starts a new extraction. Use `refresh=true` on a new read to bypass caches.

For a PDF chart or scanned page, use `visual=true, page=2` (one-based). The tool returns an actual
MCP image block for the main model alongside extracted text and provenance. PDFs retain page
markers and layout spacing. Extraction is limited to 100 pages, 1 million text characters, and
three automatic OCR pages per read; the selected visual page can also be OCR'd. The binary worker
accepts up to 5 MB and has a 60-second deadline. Large or unreadable portions are marked in warnings.
Install the local OCR executable with `brew install tesseract` on macOS or your Linux package manager.
The default OCR language is English. Without OCR, native PDF text and explicit page images still work.

Rendered output includes `available_actions` with selectors for supported controls. For example:

```json
{"url":"https://example.com/docs", "actions":[{"kind":"tab","selector":"#examples"}]}
```

Supported actions are `expand` (HTML details), `tab` (a non-link ARIA tab), `load_more` (a reading
button), and `scroll`, with at most five actions per call. A caller may also ask for `click`,
`click_at` and `wait_for`, including inside a frame named by a `challenge_frame:` warning; those are
never offered automatically, because a control that looks like a tab can also submit a form. See
[docs/browser-interaction.md](docs/browser-interaction.md). Actions start from a fresh browser page;
repeat the needed action sequence to reach a later state. Form controls, arbitrary JavaScript and
non-read HTTP methods are blocked. Screenshots show the viewport; use a scroll action to inspect more.
A model without image support can still use extracted text, but cannot interpret the attached visual.

Reader runtimes are shared for the server lifetime. Identical simultaneous reads share one operation;
one cancelled caller does not cancel other waiters. The last cancellation stops the operation.
HTTP/document work has an eight-read ceiling, binary extraction a two-worker ceiling, and Chromium
uses `WEB_SEARCH_BROWSER_MAX_CONCURRENT_RENDERS` across all reader runtimes in the server.
The concurrency ceilings are fixed on first use; restart the MCP server to change them.

## Terminal console

Run `./web-search` from this project (or the installed `web-search` launcher). The optional console
builds and manages the isolated runtime and shows connected Pi workers. **Start services** starts
Docker if needed, verifies the installed runtime and stops the old standalone SearXNG container.
Pi launches its isolated worker when it connects, so an idle worker count is a ready state.
The console does not launch a second persistent search service.

Drag-selected text is copied through the native macOS clipboard. **Ctrl+Y** copies the complete
session log; **Ctrl+O** opens it in a text editor. Every session saves its displayed output under
`.web-search-data/diagnostics/console-*.log`, including output older than the on-screen buffer.
Copy failures are reported instead of claiming success from an unacknowledged terminal request.
Run `web-search --check` for the same readiness checks as plain terminal output, without the TUI.
Failed checks exit nonzero and print an explanation with engine errors/cooldowns. For full Python
tracebacks, run `.venv/bin/python tools/check_isolation.py --debug`.

After project changes, choose **Rebuild isolated runtime**. It rebuilds the native executable
and isolated image, then runs the complete isolation/readiness checks. Docker may download
build dependencies; public runtime checks go through Web Search Network. This action does not
run the host Python package installer. Confirm the rebuilt executable's identity in Little Snitch
if prompted, then restart Pi after the checks pass.

**Stop search workers** disconnects this project's active Pi workers; reconnect Pi to use search
again. **Run readiness checks** verifies isolation, page reading, real Chromium rendering and search
through a temporary isolated worker. **Toggle live logs** follows the native broker's domain-only
connection records. **Install / update and start** rebuilds the complete isolated runtime; reconnect
Pi afterward, and confirm the rebuilt executable in Little Snitch if requested.

“Test search and reading (offline)” exercises the MCP tools with fixture responses and reports
a failure if any check fails. It uses no network or model and does not modify model configuration.

## Storage and safety

Search and document caches use SQLite with TTL pruning, row limits, and per-document size limits.
Immutable read snapshots allow stable pagination. Use `.venv/bin/web-search-maint` to prune and
compact the cache while the server is stopped. The database keeps its historical filename,
`research.sqlite3`, so existing caches remain usable. Old `research_runs` and `events` tables are
preserved if present and labeled historical by diagnostics; new databases do not create them.
Current research decisions and answers live in your client session, not a server research journal.

Only public HTTP(S) pages can be read by default. URL credentials, private-network destinations,
unsafe redirects, and oversized responses are rejected. Browser subrequests receive the same URL
checks. The configured local SearXNG endpoint is separate from page-fetch safety checks.
Read-only browser actions are bounded; form submission and arbitrary JavaScript are unavailable.
Blocked pages and extraction limitations are reported rather than treated as usable evidence.

Isolation is not the same as anonymity: the site you read always sees your egress address, the URL,
and any cookie you accepted, and your VPN provider sees every hostname because SNI is still sent in
plaintext. `docs/anonymity.md` states what each observer learns, what the measured egress identity
of this deployment is, and what each remaining lever would actually buy.

## Development

```bash
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
```

Tests cover MCP discovery without sampling, no page reads during search, backend errors, cooldowns,
cache refresh, timeout/cancellation, input limits, document extraction, and stable read pagination.
Evaluation commands have distinct scopes:

```bash
.venv/bin/web-search-eval check
.venv/bin/web-search-eval retrieval --output /tmp/web-search-retrieval.json
.venv/bin/web-search-eval research --directory /tmp/web-search-research
```

`check` (also the default with no arguments) runs offline public-tool checks with fixture responses,
without a model. `retrieval` runs 17 live search/read cases through `web-search-isolated`, recording
response sizes, latency, cache provenance, pagination and manual relevance-review fields. Rebuild
the isolated image first to validate source changes; use `--compare` for saved-report deltas.
`research` explicitly invokes your configured Pi model on controlled sources; add `--live` for
real-web cases. A hosted Pi model incurs that provider's normal charges. Required cases and the Pi
benchmark adapter ship inside the Python package, so these commands also work outside a checkout.
See [eval/README.md](eval/README.md) for interpretation, browser tests, and benchmark options.

Retrieval success does not establish answer accuracy. Research reports record the caller's answer,
quoted passages, stop reason, and work performed; unsupported additions and the justification for
stopping still need review. No server confidence score or page count establishes completion.
