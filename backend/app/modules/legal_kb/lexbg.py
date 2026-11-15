# DDC-CWICR-OE: DataDrivenConstruction · OpenConstructionERP
"""lex.bg consolidated-legislation fetcher + structural parser.

lex.bg serves consolidated acts as windows-1251 HTML with a regular
scaffold: ``<div class="Part|Heading|Section">`` wrappers whose
``<p class="Title">`` carries the structural label, ``<b>Чл. N.</b>`` marks
every article, and ``Приложение № N`` marks annexes. This module turns that
scaffold into citeable records — one per article/annex — each carrying its
part/chapter/section/article-number provenance.

Pure functions where possible: ``parse_lexbg_html`` has no I/O so it is
unit-testable on fixtures; ``fetch`` is the only network call.
"""

from __future__ import annotations

import hashlib
import html as html_mod
import logging
import re
from typing import Any

import httpx

logger = logging.getLogger(__name__)

PARSER_VERSION = "lexbg-articles-1"

# Structural events in document order. The class wrappers nest, so we scan
# for every marker position and sort — the nearest preceding marker of each
# level becomes the chunk's provenance.
_PART_RE = re.compile(
    r'class="Part"[^>]*>.*?<p class="Title">(.*?)</p>', re.S | re.I)
_HEADING_RE = re.compile(
    r'class="Heading"[^>]*>.*?<p class="Title">(.*?)</p>', re.S | re.I)
_SECTION_RE = re.compile(
    r'class="Section"[^>]*>.*?<p class="Title">(.*?)</p>', re.S | re.I)
_SUBTITLE_RE = re.compile(r'<p class="Title">(.*?)</p>', re.S | re.I)
_ARTICLE_RE = re.compile(r"<b>\s*Чл\.\s*([0-9]+[а-яa-z]?)\.\s*</b>", re.I)
_ANNEX_RE = re.compile(r"Приложение №\s*(\d+)")

_TAG_RE = re.compile(r"<[^>]+>")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_WS_RE = re.compile(r"[ \t]+")
_NL_RE = re.compile(r"\n{3,}")


def _clean_title(raw: str) -> str:
    """Title fragment -> single-line label (drops <br> and tags)."""
    t = _TAG_RE.sub(" ", raw)
    t = html_mod.unescape(t).replace("\xa0", " ")
    return _WS_RE.sub(" ", t).strip(" .\xa0")


def _html_to_text(fragment: str) -> str:
    """HTML fragment -> readable text, <br> preserved as line breaks."""
    t = _SCRIPT_RE.sub(" ", fragment)
    t = _COMMENT_RE.sub(" ", t)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = _TAG_RE.sub(" ", t)
    t = html_mod.unescape(t).replace("\xa0", " ")
    lines = [_WS_RE.sub(" ", ln).strip() for ln in t.split("\n")]
    text = "\n".join(ln for ln in lines if ln)
    return _NL_RE.sub("\n\n", text).strip()


def _block_start(html: str, pos: int) -> bool:
    """True when ``pos`` begins a fresh block — only whitespace then a tag
    boundary ('>') precedes it. Real ``Чл. N.``/``Приложение № N`` markers
    open a new element; mid-sentence cross-references ("...изискванията на
    чл. 36...") do not — filtering them is what keeps concluding-provision
    references from minting phantom articles."""
    i = pos - 1
    while i >= 0 and html[i] in " \t\r\n":
        i -= 1
    return i >= 0 and html[i] == ">"


def _events(html: str) -> list[tuple[int, str, str]]:
    """All structural markers as (offset, level, payload)."""
    evs: list[tuple[int, str, str]] = []
    for m in _PART_RE.finditer(html):
        evs.append((m.start(), "part", _clean_title(m.group(1))))
    for m in _HEADING_RE.finditer(html):
        evs.append((m.start(), "chapter", _clean_title(m.group(1))))
    for m in _SECTION_RE.finditer(html):
        evs.append((m.start(), "section", _clean_title(m.group(1))))
    # Bare <p class="Title"> that are NOT already inside a Part/Heading/
    # Section wrapper become 'subtitle' events (little section labels).
    covered = [(m.start(), m.end()) for rx in (_PART_RE, _HEADING_RE, _SECTION_RE)
               for m in rx.finditer(html)]

    def _is_covered(pos: int) -> bool:
        return any(s <= pos < e for s, e in covered)

    for m in _SUBTITLE_RE.finditer(html):
        if not _is_covered(m.start()):
            evs.append((m.start(), "subtitle", _clean_title(m.group(1))))
    for m in _ARTICLE_RE.finditer(html):
        if _block_start(html, m.start()):
            evs.append((m.start(), "article", m.group(1)))
    for m in _ANNEX_RE.finditer(html):
        if _block_start(html, m.start()):
            evs.append((m.start(), "annex", m.group(1)))
    evs.sort(key=lambda e: e[0])
    return evs


def parse_lexbg_html(html: str) -> list[dict[str, Any]]:
    """Parse a lex.bg consolidated-act page into citeable records.

    Returns records shaped::

        {"kind": "article"|"annex", "article_no": str|None,
         "annex_no": str|None, "title": str|None,
         "part": str|None, "chapter": str|None, "section": str|None,
         "text": str}

    Text runs from one article/annex marker to the next; the nearest
    preceding part/chapter/section/subtitle markers supply provenance.
    """
    evs = _events(html)
    if not any(l in ("article", "annex") for _, l, _ in evs):
        return []

    state = {"part": None, "chapter": None, "section": None, "subtitle": None}
    records: list[dict[str, Any]] = []

    open_rec: dict[str, Any] | None = None
    open_start = 0

    def _close(pos: int) -> None:
        nonlocal open_rec
        if open_rec is None:
            return
        body = _html_to_text(html[open_start:pos])
        open_rec["text"] = body
        if body:
            records.append(open_rec)
        open_rec = None

    for pos, lvl, payload in evs:
        # Boundary rules:
        #  - part/chapter/article/annex always close the open record
        #    (chapters never continue an article; annexes run to the next
        #    annex/article marker).
        #  - section/subtitle close an *article* record (a new labelled
        #    subsection ends the prose) but are ignored inside an *annex*
        #    (annex forms contain their own Title markup — splitting there
        #    would truncate them).
        if open_rec is not None:
            boundary = lvl in ("part", "chapter", "article", "annex") or (
                open_rec["kind"] == "article" and lvl in ("section", "subtitle"))
            if boundary:
                _close(pos)

        if lvl in ("part", "chapter", "section", "subtitle"):
            state[lvl] = payload or state[lvl]
            continue

        # content marker (article|annex)
        if lvl == "article":
            open_rec = {
                "kind": "article", "article_no": payload, "annex_no": None,
                "title": state["subtitle"], "part": state["part"],
                "chapter": state["chapter"], "section": state["section"],
            }
        else:  # annex
            open_rec = {
                "kind": "annex", "article_no": None, "annex_no": payload,
                "title": state["subtitle"], "part": state["part"],
                "chapter": state["chapter"], "section": state["section"],
            }
        open_start = pos

    _close(len(html))

    for r in records:
        r.pop("_start", None)
    return records


def detect_consolidation_label(text_head: str) -> str | None:
    """Pull the 'В сила от … / Обн. ДВ …' preamble line if present."""
    m = re.search(r"(В сила от[^<]{5,200})", text_head)
    return _clean_title(m.group(1)) if m else None


async def fetch(url: str, timeout: float = 60.0) -> tuple[bytes, str]:
    """GET a legal source page; returns (raw_bytes, content_type)."""
    async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as cli:
        resp = await cli.get(url, headers={
            "User-Agent": "OpenConstructionERP-legal-kb/0.1 (+https://local)",
            "Accept": "text/html,application/xhtml+xml",
        })
        resp.raise_for_status()
        return resp.content, resp.headers.get("content-type", "")


def decode_html(raw: bytes) -> str:
    """lex.bg serves windows-1251; try utf-8 strictly, then cp1251."""
    for enc in ("utf-8", "windows-1251", "cp1251", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def content_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()
