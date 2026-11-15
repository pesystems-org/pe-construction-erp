"""Synonym table - GENERATED data for the ``synonym_retry`` lane.

Built from the vocabulary itself, never hand-listed: children of one
``root_dictionary_bg.json`` parent are surface forms of one concept, and
members of one ``attributes_bg`` class are synonyms by definition. The
retry lane substitutes a content word with up to five sibling forms.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from app.modules.cost_match.vocab.attributes_bg import ATTRIBUTE_CLASSES

_MAX_SYNONYMS = 5


def _root_dict_path() -> Path:
    return Path(__file__).resolve().parent.parent / "root_dictionary_bg.json"


@lru_cache(maxsize=1)
def _parent_clusters() -> tuple[tuple[str, ...], ...]:
    """Sibling surface forms under one parent root (the parent included)."""
    data = json.loads(_root_dict_path().read_text(encoding="utf-8"))
    clusters: list[tuple[str, ...]] = []
    for entry in data["entries"]:
        forms = tuple(dict.fromkeys([entry["root"], *entry["children"]]))
        if len(forms) > 1:
            clusters.append(forms)
    return tuple(clusters)


@lru_cache(maxsize=1)
def synonyms() -> dict[str, tuple[str, ...]]:
    """word -> up to ``_MAX_SYNONYMS`` sibling forms, dictionary order.

    A word in several clusters unions the siblings (self excluded); the
    cap keeps the retry lane bounded.
    """
    table: dict[str, list[str]] = {}
    for cluster in _parent_clusters():
        for word in cluster:
            siblings = [w for w in cluster if w != word]
            bucket = table.setdefault(word, [])
            for sib in siblings:
                if sib not in bucket:
                    bucket.append(sib)
    for cls, forms in ATTRIBUTE_CLASSES.items():
        for word in forms:
            bucket = table.setdefault(word, [])
            for sib in forms:
                if sib != word and sib not in bucket:
                    bucket.append(sib)
    return {w: tuple(sibs[:_MAX_SYNONYMS]) for w, sibs in table.items()}


def synonyms_for(word: str) -> tuple[str, ...]:
    """The ≤5 vocab synonyms of one surface word, dictionary order."""
    return synonyms().get(word.lower(), ())


@lru_cache(maxsize=1)
def _cluster_map() -> dict[str, frozenset[str]]:
    """word -> the WHOLE sibling cluster (parent + every form)."""
    table: dict[str, frozenset[str]] = {}
    for cluster in _parent_clusters():
        forms = frozenset(cluster)
        for w in forms:
            table[w] = table.get(w, frozenset()) | forms
    return table


def sibling_forms(word: str) -> frozenset[str]:
    """Every form sharing one parent root - uncapped, for coverage tests.

    ``synonyms_for`` caps at five for the substitution lane's budget; a
    coverage check ("does this row carry the query's concept under a
    different surface form") must see the whole cluster, or the bridge
    dies silently inside big clusters like почв→хумус.
    """
    return _cluster_map().get(word.lower(), frozenset())


@lru_cache(maxsize=None)
def family_entailed_residuals(family: str) -> frozenset[str]:
    """Residual nouns an object-family already entails.

    "earthwork" IS soil-layer work: once two signatures carry the same
    proven family, a residual like "пласт"/"почв" adds no discriminating
    evidence - the family name already contains the concept. The gate
    consults this ONLY when both families match, so the entailment can
    never erase a cross-family distinction.
    """
    if family == "earthwork":
        return sibling_forms("пласт") | sibling_forms("почв") | frozenset(
            {"земя", "земи", "земн", "земна", "земни", "землен", "земно"}
        )
    if family == "door":
        # A door IS its parts: каса (frame), крило (leaf), обков (hardware
        # set), панта (hinge), праг (sill), перваз (jamb), дръжка (handle),
        # ключалка/брава (lock), упор (stopper). Naming a part adds no
        # discriminating evidence once both sides are door-family - the
        # family already contains the concept. Applies ONLY when both
        # families match: window-обков vs door-обков still distinguish.
        return frozenset(
            {"каса", "рамк", "крил", "дръжк", "обков", "пант", "праг",
             "перваз", "упор", "ключалк", "брав", "копче", "засов",
             "прагоспиращ", "ограничител"}
        )
    if family == "partition":
        # A stud-frame partition IS its frame and skin: щендер (the frame),
        # преград (the partition noun), обшивк/облицовк (cladding words),
        # плоскост/платн (boards/sheets), профил (CW/UW rails), конструкц
        # (the frame itself), предстен (front-wall lining context),
        # влагоустоичив (board grade attr), плас/слоев layer words.
        # Op-words (затвар, щранг) stay discriminating - boxing risers is
        # not wall work.
        return frozenset(
            {"щендер", "преград", "обшивк", "облицовк", "cladding",
             "drywall", "board", "плоскост", "платн", "профил", "конструкц",
             "предстен", "влагоустоичив", "влагоустойчив", "плас", "слоев",
             "двуслойн", "неносещ"}
        )
    return frozenset()
