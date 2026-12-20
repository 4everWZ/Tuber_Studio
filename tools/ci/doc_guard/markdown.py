"""Read Markdown structure, keeping file and line for every diagnostic."""

import posixpath
import re
import unicodedata
from dataclasses import dataclass, field
from functools import cache
from urllib.parse import unquote, urlsplit


@cache
def parser():
    # Hook routing runs before a developer may have synced the dev dependencies.
    from markdown_it import MarkdownIt

    return MarkdownIt("commonmark").enable("table")


@dataclass
class Document:
    path: str
    headings: list[tuple[str, str]] = field(default_factory=list)
    anchors: set[str] = field(default_factory=set)
    links: list[tuple[int, str]] = field(default_factory=list)
    rows: list[tuple[int, str, list[str]]] = field(default_factory=list)
    headers: set[int] = field(default_factory=set)
    lines: list[tuple[int, str]] = field(default_factory=list)


def slug(title: str) -> str:
    return "".join(
        c
        for c in title.strip().lower().replace(" ", "-")
        if c.isalnum() or c in "-_" or unicodedata.category(c).startswith("M")
    )


def inline_parts(tokens):
    for token in tokens:
        yield token
        if token.children:
            yield from inline_parts(token.children)


def parse(path: str, source: str) -> Document:
    doc = Document(path)
    section = ""
    row = None
    heading = None
    for token in parser().parse(source):
        number = token.map[0] + 1 if token.map else 1
        if token.type == "heading_open":
            heading = token.tag
        elif token.type == "thead_open":
            doc.headers.add(number)
        elif token.type == "tr_open":
            row = []
            doc.rows.append((number, section, row))
        elif token.type == "tr_close":
            row = None
        elif token.type == "inline":
            parts = list(inline_parts(token.children or []))
            title = "".join(t.content for t in parts if t.type in ("code_inline", "text"))
            if heading:
                section = title
                doc.headings.append((heading, title))
                anchor = slug(title)
                unique = anchor
                n = 0
                while unique in doc.anchors:
                    n += 1
                    unique = f"{anchor}-{n}"
                doc.anchors.add(unique)
                heading = None
            if row is not None:
                row.append(token.content.strip())
            for item in parts:
                if item.type in ("link_open", "image"):
                    doc.links.append(
                        (number, item.attrGet("href" if item.type == "link_open" else "src") or "")
                    )
            doc.lines.extend(enumerate(token.content.splitlines(), number))
        elif token.type in ("fence", "code_block"):
            doc.lines.extend(enumerate(token.content.splitlines(), number + int(token.type == "fence")))
        elif token.type == "html_block":
            doc.anchors.update(re.findall(r"""<a\s+(?:name|id)=["']([^"']+)["']""", token.content))
    return doc


def resolve(source: str, dest: str) -> tuple[str, str] | None:
    """An external URI is not a local link. Never follow a path outside this checkout."""
    parsed = urlsplit(dest)
    if parsed.scheme or parsed.netloc:
        return None
    path = unquote(parsed.path)
    # Compare the spelling in Markdown with Git's case-sensitive inventory. Resolving
    # against Windows first would silently repair a broken link for Linux readers.
    if not path:
        return source, unquote(parsed.fragment)
    relative = path.lstrip("/") if path.startswith("/") else posixpath.join(posixpath.dirname(source), path)
    return posixpath.normpath(relative), unquote(parsed.fragment)
