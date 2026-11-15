"""Vocabulary data layer — the enumerated Bulgarian knowledge, one source.

Every module here is DATA: pattern tables, class mappings, synonym clusters.
No matching logic lives in this package. ``dict_hash`` versions the whole
layer so a vocabulary bump marks exactly which signatures need re-signing.
"""

from __future__ import annotations

from functools import lru_cache
from hashlib import sha256
from pathlib import Path

# The vocabulary's raw corpus: the two JSON catalogues (object families,
# notation rules, root→parent mappings, compounds) plus every data module in
# this package. Bump any file and every stored signature becomes stale in a
# single, nameable way - ``WHERE sig_v2.dict_hash != dict_hash()``.
_DATA_FILES = (
    "work_definitions_bg.json",
    "root_dictionary_bg.json",
)


@lru_cache(maxsize=1)
def dict_hash() -> str:
    """sha256 over the vocabulary data, in fixed file order.

    Stored inside every signature; the re-sign trigger is inequality, not a
    version counter a human must remember to bump.
    """
    digest = sha256()
    parent = Path(__file__).resolve().parent
    for name in _DATA_FILES:
        digest.update(name.encode())
        digest.update((parent.parent / name).read_bytes())
    for path in sorted(parent.glob("*.py")):
        digest.update(path.name.encode())
        digest.update(path.read_bytes())
    # Signature-producing code versions too: a parse change under an
    # unchanged dictionary still changes what a signature means.
    for name in (
        "bulgarian.py", "work_catalog.py", "sign.py",
        "matcher.py", "hash_lane.py",
    ):
        path = parent.parent / name
        if path.exists():
            digest.update(name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()
