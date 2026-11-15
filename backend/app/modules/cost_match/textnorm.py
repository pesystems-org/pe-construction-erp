"""Text-normalisation mechanics - a leaf module with no app imports.

Houses the accent/special-letter fold every vocabulary consumer needs so
``matcher.py`` is not the owner of text mechanics (the fold moves out of the
retiring matcher now; callers keep importing it through the re-export).
"""

from __future__ import annotations

import re
import unicodedata
from functools import lru_cache

_FOLD_MAP = {
    "ß": "ss",
    "ẞ": "ss",
    "ø": "o",
    "Ø": "o",
    "đ": "d",
    "Đ": "d",
    "ł": "l",
    "Ł": "l",
    "æ": "ae",
    "Æ": "ae",
    "œ": "oe",
    "Œ": "oe",
    "þ": "th",
    "ð": "d",
}

_FOLD_TRANS = str.maketrans(_FOLD_MAP)
_COMBINING_RE = re.compile(r"[\u0300-\u036f]")

@lru_cache(maxsize=131072)
def fold_accents(text: str) -> str:
    """Strip diacritics and fold special letters to a plain-Latin base.

    ``"béton"`` becomes ``"beton"``, ``"Dämmung"`` becomes ``"dammung"`` and
    ``"straße"`` becomes ``"strasse"``. Non-Latin scripts (for example
    Cyrillic) are left intact so their own synonym forms still match.
    """
    if not text:
        return ""
    translated = text.translate(_FOLD_TRANS)
    decomposed = unicodedata.normalize("NFKD", translated)
    if decomposed == translated:
        return translated
    return _COMBINING_RE.sub("", decomposed)

