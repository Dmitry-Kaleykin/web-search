# Search availability

The server still exposes only `web_search` and `read_url`. It does not call a model or require paid
search APIs. Access health is separate from result relevance and research completion.

## What a search does

A valid cached result remains usable while engines are blocked. Its original retrieval time and
warnings remain unchanged. Reading the cache does not establish engine recovery.

Cache hits bypass the fresh-search queue and preserve both retrieval provenance and current
cooldowns. Refreshes and expired entries still wait for serialized dispatch; a queued call rechecks
the cache and reloads persisted engine state before sending a request.

For fresh discovery, the server excludes engines on cooldown or already being tested for recovery.
It makes at most one SearXNG search request. With the isolated fallback profile, a failed or empty
primary search can then make one request each to Exa and Firecrawl, in that order, stopping when
results arrive. No provider is retried. Simultaneous identical calls within one MCP server share
the entire route, including `refresh=true`. Different queries still use the bounded, serialized queue.
Cancelling one waiter leaves other waiters running; cancelling the last stops the shared operation.

The server also reads the local backend's `/config` inventory, cached for 15 minutes. It filters
missing/disabled engines and engines that do not support the requested pagination or time filter.
It never silently removes a requested filter. If none can execute the request, diagnostics say so.
An unavailable inventory is retried after one minute; discovery can continue with configuration
explicitly marked unverified. These metadata reads do not query external search engines.
The doctor forces a fresh inventory check. Enabled engines outside the operator's configured pool
are not automatically admitted: being enabled does not establish useful coverage.

## Health and recovery

`engine_status` is returned with `diagnostics=true`. It reports each configured engine and the
SearXNG endpoint, including status, consecutive failures, repeated-failure flag, success/failure
counts, last observed success/failure, last successful execution latency, and estimated next retry.
Timestamps are Unix seconds. Missing observations are null, not inferred successes.

- `untested`: no verified execution recorded.
- `working`: verified execution observed in the last day; not a promise about the next request.
- `unverified`: the last success is older than a day.
- `cooling_down`: a failed or inconclusive attempt requires waiting.
- `recovery_due`: the wait expired, but recovery has not been verified.
- `recovering`: another request holds the engine's recovery lease.
- `disabled` / `missing`: excluded by the backend inventory.

Verification uses attributed results or SearXNG's per-engine `Server-Timing` entries. A successfully
executed empty search is healthy. An empty aggregate response without execution evidence proves
neither success nor failure for an individual engine. Unsupported filters do not count as failures.
Latency is unavailable when the backend supplies attribution but no engine timing.

Initial waits match the bundled SearXNG suspension policy: one hour for rate limiting, one day for
access denial/CAPTCHA, and the longer documented waits for reCAPTCHA and Cloudflare CAPTCHA.
Transport failures start with a shorter wait. Consecutive failures increase the delay, with a bounded
local backoff; an explicit `Retry-After` is never shortened, including HTTP-date headers. Suspension
reports are recorded without counting them as new failed upstream attempts.

SearXNG's JSON response does not expose the exact remaining engine suspension time. Consequently,
retry timestamps are estimates. Remote instances may have different policies. An expired wait
allows a guarded probe; it never establishes recovery by itself.

At most one recovering engine is included in each search. A SQLite transaction grants an exclusive,
expiring recovery lease across MCP/doctor processes sharing the data directory. Crashes cannot leave
permanent leases. Failure extends the wait; verified success restores normal use. Inconclusive or
cancelled probes release the lease and wait before another attempt, without inventing failures.
A late response cannot erase a newer recorded failure. There is no background engine-probing loop.

### Which engines took part

`engine_status` answers "what does the health ledger say?". It does not answer "did these engines
take part in this search?", and an aggregate `outcome: success` is compatible with a fleet where
only one engine answered. `engine_coverage`, also returned with `diagnostics=true`, answers that
second question for the request that produced the response:

- `requested`: the primary/explicit selection plus fallback providers reached by the router;
  cooldowns and unsupported filters may prevent actual dispatch. Unreached fallback providers
  and unselected reserves do not appear in this list.
- `answered`: engines observed in the result attribution of this response.
- `silent`: requested engines neither answered nor explained by a cooldown, recovery lease or other
  `engine_status` entry. Silence with no recorded reason is what this field exists to surface.
- `attribution`: `absent` when the backend gave no per-engine attribution at all, which makes
  silence meaningless - nothing can be inferred from it. `present` otherwise.
- `never_verified`: requested engines whose status is `untested` with no recorded success. Their
  silence means a broken or walled integration rather than an empty query.

The field is omitted when diagnostics are not requested, and current engine evidence is deliberately
not placed in `warnings`, because warnings belong to the retrieval record and a cache hit must
reproduce them. `tools/check_isolation.py` prints the same report for the installed runtime and
fails when a primary/requested engine is missing or disabled; unrequested missing reserve engines
are reported as notes. A fallback success is reported as such, not as a successful SearXNG search.

A wait recorded under a different backend build or a different local network policy is evidence
about something that no longer exists, so a change in the backend fingerprint - SearXNG version,
enabled engine table and policy revision - discards its recorded waits (not direct-provider
quota waits) and reports
`engine_health_reset:backend_changed:<n>` or `engine_health_reset:unfingerprinted_history:<n>`.
The first fingerprinted inspection of a store written before fingerprints existed therefore starts
from no evidence rather than inheriting waits it cannot explain.

The existing SQLite health table is upgraded without deleting cooldowns or historical journals.
Recent health records survive expiry and maintenance; records unused for 90 days may be pruned.
Use a separate data directory for a different SearXNG backend, as caches and engine history belong
to the configured instance.

## Isolated search pools (experimental expansion)

The six previous general-web engines remain the primary pool: `google cse`, `duckduckgo web`,
`mwmbl`, `searchmysite`, `mojeek`, `crowdview`. The image now also configures the following
explicitly selectable candidates. They are experimental and are not automatically added to every query:

- General candidates: `brave`, `yep`, `fynd`, `gabanza`, `boardreader`, `yandex`.
- Independent writers: `readerfunded` via its [public JSON API](https://readerfunded.com/api).
  Its scope excludes most official documentation and broad web results; select it intentionally.
- Coding and discussion: `mdn`, `github`, `stackoverflow`, `microsoft learn`, `hackernews`, `npm`,
  `pypi`, `crates.io`, `pkg.go.dev`, `codeberg`, `huggingface`, `lobste.rs`.

These IDs are selectable with the existing `engine` parameter when the pinned SearXNG inventory
confirms they are enabled. The image build prunes incomplete reserve overrides that do not exist
in the bundled catalog (and fails if a primary engine is missing). Reserves with missing
integrations remain visibly excluded in the Python diagnostics. Move a
candidate into the primary pool only after a real isolated relevance/availability check. For
example, `web_search(query="Vue defineModel", engine="mdn", diagnostics=true)` queries only MDN.

The two direct fallbacks do not require keys: [Firecrawl search](https://docs.firecrawl.dev/features/search)
uses its JSON discovery endpoint, with date filtering; [Exa](https://exa.ai/mcp) uses only the
anonymous stateless `web_search_exa` tool over a bounded HTTP POST. Exa's text and finite SSE
response formats are parsed as untrusted discovery data. If a provider requires a new authentication
header, an open-ended stream, or session negotiation, it fails rather than weakening the broker.
Both direct providers skip explicit language filters and pages beyond page one; Exa also skips time
filters. To try the fallback on a query written in another language, write the query in that language
without an explicit locale filter. All calls share the original wall-clock deadline. Direct providers
have independent persisted cooldowns and recovery leases. The selected routing plan, results and
warnings are cached together; no primary result or partial success is replaced by a fallback.

All external traffic still uses the installed native broker. Runtime queries are sent to new providers
only when the route selects one; each external provider can see the query it receives. Neither the
broker header policy nor Docker network configuration has changed. No private API credentials are
introduced. The legacy host profile remains unchanged unless its reserve configuration is edited;
keyless adapters themselves never connect directly to the internet from the host.

After rebuilding the installed isolated image, run an explicit probe for each candidate (not an
unrestricted host benchmark):

```sh
.venv/bin/python tools/check_search_engines.py
.venv/bin/python tools/check_search_engines.py --engine firecrawl --engine exa
.venv/bin/python tools/check_search_engines.py --engine brave --engine yep --query 'Python asyncio TaskGroup cancellation'
```

The probe reports health, attributed result counts and a few top titles/URLs. A nonzero exit means
one or more selected engines lacked attributed results; that is not proof an index is broken.
Compare relevance across queries and languages before promotion. It never overrides cooldowns.
The isolated image is pinned, so a probe before rebuilding would only test the previous installation.

## Backend versions and reserve engines

Docker Compose pins the image digest of the tested local SearXNG version. An ordinary restart or
pull therefore cannot silently switch versions. To update, test a candidate image on a separate
local port, run the retrieval baseline against it, inspect source quality, and only then replace the
pinned digest. Keep the preceding digest for rollback. The container has a local readiness check;
the console waits for readiness on startup so initial searches do not race backend initialization.
This check contacts only the local configuration endpoint, not external engines.

On 2026-09-23, isolated Bing and Wiby searches were tested with English and Russian queries about
Python asyncio TaskGroup cancellation. Bing returned broad Python home/download/tutorial links,
with the same first five hits for both queries. Wiby executed successfully but returned no hits.
Neither was added to the default pool based on these results. This is a narrow coverage test, not a
claim that either engine is universally useless. Additional reserve candidates need comparable
language/topic checks before activation; successful HTTP responses alone are insufficient.

The regression suite covers schema migration, retained history, increasing waits, suspension echoes,
exclusive recovery leases, empty responses, unsupported filters, cache provenance, HTTP-date retry
headers, stale responses, cancellation, and simultaneous refresh calls. Use `web-search-doctor` for
current live access and the retrieval baseline for inspection of actual results.

## Validation on 2026-09-23

152 local tests passed, plus both optional Chromium integration tests and the Pi workflow test.
The built wheel passed offline MCP checks from outside the checkout. Live readiness and all four
retrieval-baseline cases passed. A startup disconnect was observed and addressed with the container
readiness check; the persisted endpoint cooldown expired normally and recovery then succeeded.
Searchmysite and Mojeek were each retried on separate subsequent searches, reported access denial,
and returned to cooldown. Other engines continued supplying results. These checks demonstrate
retrieval and recovery behavior, not general answer accuracy.

### Observations from the isolated probe (2026-12-22)

A single explicit probe per candidate on the user's installed runtime found:

| Candidate | Observed outcome |
| --- | --- |
| `exa` | Five results, including the official Python documentation and CPython source |
| `readerfunded` | Five results for its specialist query; remains a specialist reserve |
| `fynd` | One result, not relevant to the test query |
| `boardreader` | Verified empty search |
| `brave` | Rate limited |
| `yep` | Access denied |
| `gabanza` | Timeout |
| `yandex` | Parsing error |
| `firecrawl` | HTTP 403 |

Exa is therefore the first default direct fallback; Firecrawl remains second, notably for
requests with a time filter that Exa cannot honor. No reserve is promoted into the primary
pool. These observations measure one query per candidate on one network, not long-term
availability or general relevance. Explicit provider selection has a larger time budget than
automatic fallback, so the probe does not establish automatic fallback latency.
