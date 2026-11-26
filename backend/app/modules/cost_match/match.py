"""V2 match - orchestration from text to a proposal card.

The pipeline: sign -> recall -> score (ordering only) -> gate (voters) ->
observed median -> card. When the primary pass leaves the cell empty and
the best score is under the floor, the ``synonym_retry`` lane substitutes
content words with vocab synonyms - recall only, the gate still decides.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.modules.cost_match.bidders import bidder_key
from app.modules.cost_match.index import CorpusRow, SignatureIndex, pricing_voters, voters_in
from app.modules.cost_match.matcher import normalize_text
from app.modules.cost_match.price import book_median
from app.modules.cost_match.sign import Signature, sign
from app.modules.cost_match.vocab.synonyms_bg import synonyms_for

_RETRY_SCORE_FLOOR = 0.40
_RETRY_POSITIONS = 5      # first 5 content words are retry-eligible
_RETRY_HARD_CAP = 25      # positions x synonyms, worst case
_NUMBERING_RE = re.compile(r"^\d+(?:\.\d+)*[.)]?$|^[IVXLCDM]+[.)]$")


@dataclass(frozen=True)
class ProposalCard:
    """What the matcher proposes - a card, never a corpus write."""

    query: Signature
    median_rate: object
    voter_refs: tuple
    rung: str  # provenance rung: "cell_median" | "single_voter" | "unresolved" | "diverged"
    score: float
    reasons: tuple[str, ...]
    alternatives: tuple = field(default_factory=tuple)
    provenance: str = "primary"
    pool_diverged: bool = False
    voters: tuple = field(default_factory=tuple)  # CorpusRow pool - the drawer evidence


def _score(q_sig: Signature, row: CorpusRow) -> float:
    """Ordering score - ranks candidates for presentation, admits nobody."""
    q_roots, r_roots = set(q_sig.word_roots), set(row.sig.word_roots)
    if not q_roots:
        return 0.0
    overlap = len(q_roots & r_roots) / len(q_roots | r_roots)
    bonus = 0.0
    if row.sig.object_family and row.sig.object_family == q_sig.object_family:
        bonus += 0.2
    if row.sig.attr_classes == q_sig.attr_classes and q_sig.attr_classes:
        bonus += 0.1
    return min(1.0, overlap + bonus)


def _content_positions(text: str) -> list[tuple[int, str]]:
    """``(token_index, word)`` for the first ``_RETRY_POSITIONS`` content
    words - numbering (``1.``), section markers and spec tokens skipped."""
    out: list[tuple[int, str]] = []
    for i, tok in enumerate(re.findall(r"[^\W_]+", text)):
        if _NUMBERING_RE.match(tok) or len(tok) < 3 or tok.isdigit():
            continue
        out.append((i, tok))
        if len(out) >= _RETRY_POSITIONS:
            break
    return out


def _substitute(text: str, word: str, replacement: str) -> str:
    return re.sub(
        r"(?<!\w)" + re.escape(word) + r"(?!\w)", replacement, text, count=1
    )


def _pinned(voters: list[CorpusRow], bidder: str) -> list[CorpusRow]:
    """The voters one company bid itself (``bidder`` is a ``bidder_key``)."""
    return [r for r in voters if bidder_key((r.meta or {}).get("bidder")) == bidder]


def match_line(
    text: str,
    unit: str | None,
    index: SignatureIndex,
    chapter: str | None = None,
    bidder: str | None = None,
    voter_filter=None,
) -> ProposalCard:
    """``text`` -> proposal card. Unresolved stays unresolved.

    ``bidder`` pins the line to one company: only that company's own tender
    offers may vote. A company that never priced the work leaves the line
    unresolved - the market's price is not the company's price.

    ``voter_filter`` (audit phase 3) narrows WHO may be recalled at all,
    before voting, pinning or alternatives: a row another account confirmed
    into its own catalog must not vote on this account's line nor appear as
    an alternative. Shared market rows always pass. ``None`` = no filter.
    """
    q_sig = sign(text, unit, chapter)
    return _match_sig(q_sig, text, unit, index, "primary", allow_retry=True,
                      bidder=bidder_key(bidder) or None, voter_filter=voter_filter)


def _match_sig(
    q_sig: Signature,
    text: str,
    unit: str | None,
    index: SignatureIndex,
    provenance: str,
    allow_retry: bool,
    bidder: str | None = None,
    voter_filter=None,
) -> ProposalCard:
    rows = index.recall(q_sig)
    if voter_filter is not None:
        rows = [r for r in rows if voter_filter(r)]
    voters = voters_in(q_sig, rows)
    # The pin narrows WHO may vote, never what the work is: the gate has
    # already decided identity, the pin keeps that company's own offers.
    cell_size = len(voters)
    pin_reason: tuple[str, ...] = ()
    if bidder:
        voters = _pinned(voters, bidder)
        pin_reason = ("bidder_pinned",)
    # Scoring is ordering-only - run it over the voter cell when one exists,
    # and over the full recall only on the empty-cell path (retry floor and
    # alternatives need it there). Gate decides admission either way.
    if voters:
        best_score = max((_score(q_sig, r) for r in voters), default=0.0)
    else:
        best_score = max((_score(q_sig, r) for r in rows), default=0.0)

    if not voters and best_score < _RETRY_SCORE_FLOOR and allow_retry:
        tried = 0
        for pos, word in _content_positions(text):
            for k, syn in enumerate(synonyms_for(word)):
                if tried >= _RETRY_HARD_CAP:
                    break
                tried += 1
                retry_text = _substitute(text, word, syn)
                if retry_text == text:
                    continue
                retry_sig = sign(retry_text, unit, q_sig.chapter)
                retry_rows = index.recall(retry_sig)
                if voter_filter is not None:
                    retry_rows = [r for r in retry_rows if voter_filter(r)]
                retry_voters = voters_in(retry_sig, retry_rows)
                if bidder:
                    retry_voters = _pinned(retry_voters, bidder)
                if retry_voters:
                    card = _card(
                        retry_sig, retry_voters,
                        provenance=f"synonym_retry[{pos}][{k}]",
                        reasons=(f"synonym_hit:{word}→{syn}",) + pin_reason,
                        score=_score(retry_sig, retry_voters[0]),
                        q_text=text,
                        q_unit=unit,
                    )
                    return card

    if not voters:
        alts = tuple(
            r for _s, r in sorted(
                ((_score(q_sig, r), r) for r in rows), key=lambda t: (-t[0],) + _tie_key(t[1])
            )[:5]
        )
        return ProposalCard(
            query=q_sig,
            median_rate=None,
            voter_refs=(),
            rung="unresolved",
            score=best_score,
            # Gate-admitted offers exist, none of them the pinned company's:
            # that is a different verdict from "nobody priced this work".
            reasons=("no_bidder_voters",) if bidder and cell_size else ("no_cell_voters",),
            alternatives=alts,
            provenance=provenance,
        )
    q_norm = normalize_text(text)
    return _card(q_sig, voters, provenance=provenance, score=best_score,
                 q_text=text, q_unit=unit,
                 reasons=(("exact_text",) if any(
                     normalize_text(str((r.meta or {}).get("text") or "")) == q_norm
                     for r in voters
                 ) else ()) + pin_reason)


def _tie_key(r: CorpusRow) -> tuple[str, str, str]:
    """Fixed tie-break after the relevance score (BUGHUNT F26, 2026-11-24): equal scores used to
    keep the recall order, which shifts with hash seeds and index build paths - 4 of 600 probe
    lines showed a different alternatives tail between two runs, and equal-price twins flipped the
    shown suggested code. Code, then item id, then rate make the order a pure function of the rows."""
    meta = r.meta or {}
    return (str(r.ref or ""), str(meta.get("item_id") or ""), "" if r.rate is None else str(r.rate))


def _card(
    q_sig: Signature,
    voters: list[CorpusRow],
    provenance: str,
    score: float,
    reasons: tuple[str, ...] = (),
    q_text: str | None = None,
    q_unit: str | None = None,
) -> ProposalCard:
    # Card order is relevance, not recall order: ``voters[:10]`` on the
    # scored card and the median's representative voter must surface the
    # closest same-work evidence first. Ordering only - the gate already
    # admitted every row; ``book_median`` sorts its own pool regardless.
    voters = sorted(voters, key=lambda r: (-_score(q_sig, r),) + _tie_key(r))
    voting = pricing_voters(voters, q_text)
    median, refs, _seed, diverged, disagreeing, arbitrated = book_median(voting, q_sig, q_unit=q_unit)
    reasons = tuple(reasons)
    if diverged:
        reasons += ("corpus_price_disagreement", "pool_diverged")
    elif disagreeing:
        reasons += ("corpus_price_disagreement",)
    if arbitrated == "twin":
        reasons += ("twin_pool_arbitrated",)
    elif arbitrated == "object_location":
        reasons += ("object_location_arbitrated",)
    return ProposalCard(
        query=q_sig,
        median_rate=median,
        voter_refs=refs,
        rung="diverged" if diverged else "cell_median" if len(voting) > 1
        else "single_voter",
        score=score,
        reasons=reasons,
        provenance=provenance,
        pool_diverged=diverged,
        voters=tuple(voters),
    )


__all__ = ["ProposalCard", "match_line"]
