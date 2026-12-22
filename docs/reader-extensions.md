# Reader extensions and site discovery

The MCP surface remains two tools. The calling model owns research decisions.

## Site discovery

`web_search(mode="site_map", site="https://example.com/docs", query="term")` uses the
existing HTTP reader and native broker in the isolated runtime, not SearXNG.
It does not fetch candidate content. It reads robots.txt, the seed and homepage, llms.txt
at root/section and sitemap documents/indexes. Candidate paths must be within the section,
and all fetches (including redirect hops) must share the exact origin. A denied or failed
robots.txt retrieval stops discovery rather than treating it as permission; 404/410 are
treated as missing. Existing URL validation, peer checking, and response size limits still apply.
No external sitemap or automatic scope expansion is permitted.

Limits: 16 HTTP request attempts including redirects, 3 nested sitemap levels, 10,000 candidate
URLs, 5 MB per retained body and 12 MB retained total (including bounded gzip expansion),
and the existing search deadline. Two site maps can execute concurrently per server.
The caller gets partial results when a deadline expires. No claim of comprehensive inventory
is made. Lexical matching ranks URL paths and link names; the sitemap lastmod field is not
a publication date. DTDs/entities are rejected. Site mode caches each query/page/limit variant
with retrieval time and original warnings, but does not cache timed-out or unavailable results.

## Renderer contract

`readers/base.py` defines `RenderBackend`: a name, reader implementing the Renderer protocol,
optional capabilities (visual, actions, selector), and optional per-backend timeout. The
registry in `readers/registry.py` constructs only allowlisted factories and the composition root
passes registrations in preference order to `LayeredReader`. `WEB_SEARCH_RENDER_BACKENDS`
is a comma-separated order (currently only chromium is supported); the existing
`WEB_SEARCH_ENABLE_CRAWL4AI` switch remains compatible. Keep cheap HTTP/native document extraction first; the chain is only entered
when rendering is requested or indicated. The first usable renderer wins. Unsupported capabilities
are skipped; a failure or incomplete result moves to the next eligible backend. Cache keys
include the selector and ordered backend names. The router never reruns an interaction on another
engine after it has started. A usable HTTP document is preserved when a browser fails, with
diagnostics; a partial visual or interaction result is retained when available.

The existing Chromium renderer probes for strong loading-shell/empty-root or selector signals
after navigation. It waits at most three additional seconds, without reloading the URL, and only
on non-action reads. Challenge handling remains separate. It reports wait duration/timeout rather
than claiming that all scripts or content completed. Rendering remains under the existing deadline.

## Experimental Obscura integration gate

Only Chromium is registered today. Obscura is **not installed or active**. The intended order
after acceptance is lightweight Obscura then Chromium; direct HTTP remains the static path.
A future adapter is registered as a RenderBackend before Chromium with only verified capabilities.
No arbitrary driver path or caller-supplied executable is accepted.

Before enabling a pinned Obscura build, prove that all navigation, redirect, script, CSS, image,
iframe and fetch/XHR traffic is intercepted and fulfilled exclusively through BrokerTransport
under the existing method, origin, credential and destination rules. Test denied local/file access,
loopback services, cross-origin writes, WebSockets, downloads and direct egress in the
network-disabled container. CDP support or an HTTP proxy flag alone is insufficient. Neither
the native broker nor container policy should be loosened. A backend with only partial interception
must not be enabled just to improve coverage.

Then compare on identical fixtures and public pages through the rebuilt isolated image:
successful evidence extraction and metadata, rejected/partial results, latency, memory, and
fallback frequency. Visuals and actions can continue to use Chromium until specifically verified.
Only make Obscura the preferred renderer after those checks pass.
