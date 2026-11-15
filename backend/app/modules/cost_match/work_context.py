"""Resolve subordinate dimensions from explicit work headings, never from trades."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from app.modules.cost_match.bulgarian import is_structural, parse_work


_DIMENSION_ONLY = re.compile(
    r'^\s*(?:[фФØø∅]\s*)?\d+(?:[.,]\d+)?\s*(?:mm|мм)?\s*$', re.I
)
_SUBORDINATE_SPEC_ROW = re.compile(
    r'^\s*(?:(?:с\s+)?(?:дебелина|деб\.?|ширина|шир\.?|височина|вис\.?|дълбочина|дълб\.?|сечение|размер\w*|d\s*=|h\s*=|b\s*=)\s*'
    r'(?:до|над|от)?\s*\d+(?:[.,]\d+)?(?:\s*[/xх×-]\s*\d+(?:[.,]\d+)?)?\s*(?:mm|cm|m|мм|см|м)?)\s*$',
    re.I,
)
_TRADE_HEADING = re.compile(r'^(?:част\b.*|водопровод|канализация|арматури|овк|електро|'
                            r'сградно водопроводно отклонение)$', re.I)


def is_work_fragment(description: str) -> bool:
    return bool(_DIMENSION_ONLY.fullmatch(description))


def _needs_parent_context(description: str) -> bool:
    return is_work_fragment(description) or bool(_SUBORDINATE_SPEC_ROW.fullmatch(description or ''))


def effective_work(description: str, parents: Sequence[str] = ()) -> str:
    if not _needs_parent_context(description):
        return description
    for parent in reversed(parents):
        text = parent.strip()
        if is_structural(text) or _TRADE_HEADING.fullmatch(text):
            break
        parsed = parse_work(text)
        if parsed.object or parsed.operations:
            frag = description.strip()
            if re.fullmatch(r'\d+(?:[.,]\d+)?', frag):
                frag = f'ф{frag}'
            return f'{text}; {frag}'
        break
    return description


def position_contexts(positions: Sequence[Any]) -> dict[Any, list[str]]:
    """Use a BOQ's explicit parent tree; flat imports use only section rows."""
    by_id = {position.id: position for position in positions}
    contexts = {}
    flat_parent = ''
    for position in positions:
        description = position.description or ''
        if (position.unit or '').strip().lower() in ('', 'section'):
            flat_parent = description
        parents: list[str] = []
        visited = {position.id}
        parent_id = getattr(position, 'parent_id', None)
        while parent_id in by_id and parent_id not in visited and len(parents) < 8:
            visited.add(parent_id)
            parent = by_id[parent_id]
            parents.append(parent.description or '')
            parent_id = getattr(parent, 'parent_id', None)
        if parent_id in visited:
            parents = []
        if parents:
            parents.reverse()
        elif getattr(position, 'parent_id', None) is None and flat_parent:
            parents = [flat_parent]
        contexts[position.id] = parents if _needs_parent_context(description) else []
        if (position.unit or '').strip().lower() not in ('', 'section') and not _needs_parent_context(description):
            flat_parent = ''
    return contexts
