"""Explicit, deterministic HTML subtree extraction; never runs caller JavaScript."""

from __future__ import annotations

from dataclasses import dataclass

from cssselect import SelectorError
from lxml import etree, html
from lxml.cssselect import CSSSelector

from ..text import absolute_html_links, extract_html_fallback


@dataclass(frozen=True, slots=True)
class Selection:
    content: str
    links: list[str]
    matched: bool


def compile_selector(selector: str) -> CSSSelector:
    if not selector.strip() or len(selector) > 300:
        raise ValueError("selector must contain 1-300 characters")
    try:
        return CSSSelector(selector, translator="html")
    except SelectorError as exc:
        raise ValueError(f"Unsupported CSS selector: {exc}") from exc


# Preserve line boundaries and code, rather than asking a main-content heuristic to decide
# which parts of an explicitly chosen subtree to discard.
_BLOCK = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "figcaption",
        "figure",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "p",
        "pre",
        "section",
        "tr",
    }
)
_SKIP = frozenset({"script", "style", "template", "svg", "noscript"})


def _subtree_text(node) -> str:
    parts: list[str] = []

    def visit(element) -> None:
        tag = element.tag
        if not isinstance(tag, str) or tag in _SKIP:
            return
        if tag in _BLOCK:
            parts.append("\n")
        if tag == "pre":
            parts.extend(("\x60\x60\x60\n", element.text_content(), "\n\x60\x60\x60"))
        else:
            if element.text:
                parts.append(element.text)
            for child in element:
                visit(child)
                if child.tail:
                    parts.append(child.tail)
        if tag in {"td", "th"}:
            parts.append("\t")
        if tag in _BLOCK:
            parts.append("\n")

    visit(node)
    return "".join(parts).strip()


def select_html(markup: str, url: str, selector: str) -> Selection:
    compiled = compile_selector(selector)
    try:
        tree = html.fromstring(absolute_html_links(markup, url))
    except (ValueError, etree.ParserError):
        return Selection("", [], False)
    matches = compiled(tree)
    selected = set(matches)
    # Nested matches would duplicate content and links.
    roots = [
        node for node in matches if not any(parent in selected for parent in node.iterancestors())
    ]
    links: list[str] = []
    texts: list[str] = []
    for node in roots:
        if any(ancestor.tag in _SKIP for ancestor in (node, *node.iterancestors())):
            continue
        texts.append(_subtree_text(node))
        _, _, node_links = extract_html_fallback(html.tostring(node, encoding="unicode"), url)
        links.extend(node_links)
    return Selection(
        "\n\n".join(text for text in texts if text), list(dict.fromkeys(links)), bool(matches)
    )
