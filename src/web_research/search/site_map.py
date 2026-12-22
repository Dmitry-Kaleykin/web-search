"""Bounded in-domain URL discovery; no crawling of candidate content or model calls."""

from __future__ import annotations

import gzip
import io
import posixpath
import re
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from lxml import etree, html

from ..models import SearchResult
from ..readers.http import HTTPReader
from ..safety.urls import canonicalize_url
from ..text import absolute_html_links, compact_text, tokens

MAX_FETCHES = 16
MAX_CANDIDATES = 10_000
MAX_BYTES = 5_000_000
MAX_TOTAL_BYTES = 12_000_000
MAX_SITEMAP_DEPTH = 3
_MARKDOWN_LINK = re.compile(r"\[([^\]\n]{1,300})\]\(([^\s)]+)\)")


def _origin(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        raise ValueError("site must be a public HTTP(S) URL without credentials")
    return (
        parts.scheme,
        parts.hostname.lower(),
        parts.port or (443 if parts.scheme == "https" else 80),
    )


@dataclass
class SiteInventory:
    site: str
    candidates: dict[str, SearchResult] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    successful_sources: int = 0

    def ranked(self, query: str, *, page: int, limit: int) -> list[SearchResult]:
        terms = _words(query)

        def score(item: SearchResult) -> tuple[int, int, str]:
            title = _words(item.title) if item.title != item.url else set()
            path = _words(unquote(urlsplit(item.url).path))
            return (-len(terms & (title | path)), -len(terms & title), item.url)

        matches = [item for item in self.candidates.values() if not terms or score(item)[0] < 0]
        ranked = sorted(matches, key=score)
        start = (page - 1) * limit
        return [
            SearchResult(item.url, item.title, item.snippet, item.engines, rank=i)
            for i, item in enumerate(ranked[start : start + limit], start=start + 1)
        ]


def _words(value: str) -> set[str]:
    return tokens(re.sub(r"[-_/.:]", " ", value))


class SiteMapper:
    def __init__(self, reader: HTTPReader, site: str) -> None:
        self.reader = reader
        self.site = canonicalize_url(site)
        self.origin = _origin(self.site)
        parts = urlsplit(self.site)
        self.root = f"{parts.scheme}://{parts.netloc}/"
        self.path = posixpath.normpath(unquote(parts.path or "/")).rstrip("/")
        self.inventory = SiteInventory(self.site)
        self.seen: set[str] = set()
        self.total_bytes = 0
        self.request_count = 0
        self.robots: RobotFileParser | None = None

    def same_origin(self, url: str) -> bool:
        try:
            return len(url) <= 4096 and _origin(url) == self.origin
        except ValueError:
            return False

    def _in_section(self, url: str) -> bool:
        path = posixpath.normpath(unquote(urlsplit(url).path or "/"))
        return not self.path or path == self.path or path.startswith(self.path + "/")

    def add(self, url: str, source: str, title: str = "") -> None:
        if not self.same_origin(url) or not self._in_section(url):
            return
        url = canonicalize_url(url)
        existing = self.inventory.candidates.get(url)
        if existing:
            if source not in existing.engines:
                existing.engines.append(source)
            if title and existing.title == existing.url:
                existing.title = title[:300]
            return
        if len(self.inventory.candidates) >= MAX_CANDIDATES:
            self._warn("site_map_candidate_limit")
            return
        self.inventory.candidates[url] = SearchResult(
            url=url, title=title[:300] or url, engines=[source]
        )

    def _warn(self, warning: str) -> None:
        if warning not in self.inventory.warnings and len(self.inventory.warnings) < 30:
            self.inventory.warnings.append(warning)

    async def fetch(self, url: str, *, robots: bool = True):
        if not self.same_origin(url):
            self._warn("site_map_out_of_scope_url")
            return None
        url = canonicalize_url(url)
        if url in self.seen:
            return None
        if self.request_count >= MAX_FETCHES or self.total_bytes >= MAX_TOTAL_BYTES:
            self._warn("site_map_fetch_budget")
            return None

        def allowed(candidate: str) -> bool:
            return self.same_origin(candidate) and (
                not robots
                or self.robots is None
                or self.robots.can_fetch(self.reader.user_agent, candidate)
            )

        if not allowed(url):
            self._warn("site_map_robots_disallowed")
            return None
        self.seen.add(url)

        def allowed_hop(candidate: str) -> bool:
            if self.request_count >= MAX_FETCHES:
                self._warn("site_map_fetch_budget")
                return False
            if not allowed(candidate):
                self._warn("site_map_out_of_scope_or_robots")
                return False
            self.request_count += 1
            return True

        try:
            final, response = await self.reader.fetch_response(url, allowed_url=allowed_hop)
        except Exception as exc:
            self._warn(f"site_map_fetch_failed:{type(exc).__name__}")
            return None
        if response.status_code in {404, 410}:
            return None
        if response.status_code >= 400:
            self._warn(f"site_map_http_{response.status_code}")
            return None
        data = response.content
        remaining = min(MAX_BYTES, MAX_TOTAL_BYTES - self.total_bytes)
        try:
            if data.startswith(b"\x1f\x8b"):
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    data = stream.read(remaining + 1)
        except (OSError, EOFError):
            self._warn("site_map_invalid_gzip")
            return None
        if len(data) > remaining:
            self._warn("site_map_byte_budget")
            self.total_bytes = MAX_TOTAL_BYTES
            return None
        self.total_bytes += len(data)
        return final, data, response.headers.get("content-type", "")

    async def discover(self) -> SiteInventory:
        from ..safety.urls import validate_public_url

        await validate_public_url(
            self.site,
            allow_private=self.reader.allow_private_urls,
            allow_proxy_fake_ips=self.reader.allow_proxy_fake_ips,
        )
        robots = await self.fetch(urljoin(self.root, "robots.txt"), robots=False)
        sitemaps: list[str] = []
        if robots is None and self.inventory.warnings:
            # Missing robots is normal; a failed/denied request is not permission to crawl.
            self._warn("site_map_robots_unavailable")
            return self.inventory
        if robots:
            final, data, content_type = robots
            text = data.decode("utf-8-sig", errors="replace")
            if "html" not in content_type.lower() and not text.lstrip().startswith("<"):
                self.robots = RobotFileParser(final)
                self.robots.parse(text.splitlines())
                sitemaps = [
                    urljoin(final, line.split(":", 1)[1].strip())
                    for line in text.splitlines()
                    if line.strip().lower().startswith("sitemap:")
                ][:MAX_FETCHES]

        # Fetch the supplied section and the home page only, not arbitrary candidates.
        for url in dict.fromkeys((self.site, self.root)):
            item = await self.fetch(url)
            if item is None:
                continue
            final, data, content_type = item
            text = data.decode("utf-8", errors="replace")
            if "html" in content_type.lower() or text.lstrip().lower().startswith(
                ("<html", "<!doctype")
            ):
                try:
                    tree = html.fromstring(absolute_html_links(text, final))
                except (ValueError, etree.ParserError):
                    self._warn("site_map_invalid_html")
                    continue
                self.inventory.successful_sources += 1
                for anchor in tree.xpath("//a[@href]"):
                    self.add(anchor.get("href"), "site_links", compact_text(anchor.text_content()))
        for url in dict.fromkeys(
            (
                urljoin(self.root, "llms.txt"),
                urljoin(self.root, urlsplit(self.site).path.rstrip("/") + "/llms.txt"),
            )
        ):
            if not self.same_origin(url):
                continue
            item = await self.fetch(url)
            if item is not None:
                final, data, content_type = item
                if "html" not in content_type.lower() and not data.lstrip().startswith(b"<"):
                    self.inventory.successful_sources += 1
                    for match in _MARKDOWN_LINK.finditer(data.decode("utf-8", errors="replace")):
                        self.add(urljoin(final, match[2]), "llms_txt", match[1])

        # Breadth-first traversal of sitemap indexes only. No content page traversal.
        frontier = deque(
            (url, 0) for url in dict.fromkeys([*sitemaps, urljoin(self.root, "sitemap.xml")])
        )
        while frontier:
            if self.request_count >= MAX_FETCHES or self.total_bytes >= MAX_TOTAL_BYTES:
                self._warn("site_map_fetch_budget")
                break
            url, depth = frontier.popleft()
            if depth > MAX_SITEMAP_DEPTH:
                self._warn("site_map_sitemap_depth_limit")
                continue
            item = await self.fetch(url)
            if item is None:
                continue
            final, data, _ = item
            try:
                root = ElementTree.fromstring(data, forbid_dtd=True)
            except (ElementTree.ParseError, DefusedXmlException):
                self._warn("site_map_invalid_xml")
                continue
            kind = root.tag.rsplit("}", 1)[-1]
            if kind not in {"urlset", "sitemapindex"}:
                self._warn("site_map_not_a_sitemap")
                continue
            self.inventory.successful_sources += 1
            for entry in root:
                loc = next(
                    (child.text for child in entry if child.tag.rsplit("}", 1)[-1] == "loc"), None
                )
                if not loc:
                    continue
                target = urljoin(final, loc.strip())
                if kind == "sitemapindex":
                    if len(frontier) < MAX_CANDIDATES and self.same_origin(target):
                        frontier.append((target, depth + 1))
                    elif not self.same_origin(target):
                        self._warn("site_map_out_of_scope_url")
                    else:
                        self._warn("site_map_candidate_limit")
                else:
                    self.add(target, "sitemap")
        return self.inventory
