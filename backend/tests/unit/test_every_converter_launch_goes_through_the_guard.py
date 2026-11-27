"""Every DDC converter launch goes through ``ddc_guard.exe``.

The free DDC ``*Exporter.exe`` engines open the vendor's "go to the full
version" page in the user's browser (``ShellExecuteW``) while they run. The
signed binaries cannot be patched on disk, so the app starts them through
``ddc_guard.exe``, which removes that ability from the child process
(``boq.cad_import._guarded_converter_argv``).

The guard was opt-in per call site, and five sites never opted in: IFC
processing started ``IfcExporter.exe`` bare twice per model, so every IFC
upload - and every test run that processed one - popped the page (measured
2026-11-27 with a launch recorder: 13 of 15 real-converter launches in the
converter tests were unguarded; the operator counted 11 pop-ups in an hour).

The rule this file enforces, in the app and in the tests: in a module that
looks a converter up, every process launch either wraps its argv in
``_guarded_converter_argv(...)`` or says on the call, in a
``not-a-converter: <reason>`` comment, why it is something else.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
ROOTS = (BACKEND / "app", BACKEND / "tests")

#: A module is converter-aware when it names one of these.
CONVERTER_AWARE = re.compile(r"find_converter|cad2data|_converter_subprocess_env|Exporter\.exe")
LAUNCHERS = {
    ("subprocess", "run"),
    ("subprocess", "Popen"),
    ("subprocess", "call"),
    ("subprocess", "check_call"),
    ("subprocess", "check_output"),
    ("asyncio", "create_subprocess_exec"),
}
GUARD = "_guarded_converter_argv"
EXEMPT = "not-a-converter:"


def _launches() -> list[tuple[str, int, bool, bool]]:
    """``(file, line, guarded, exempt)`` for every launch in a converter-aware module."""
    found = []
    for root in ROOTS:
        for path in sorted(root.rglob("*.py")):
            if path == Path(__file__).resolve():
                continue
            src = path.read_text(encoding="utf-8")
            if not CONVERTER_AWARE.search(src):
                continue
            lines = src.split("\n")
            for node in ast.walk(ast.parse(src)):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and (node.func.value.id, node.func.attr) in LAUNCHERS
                ):
                    continue
                first = node.args[0] if node.args else None
                guarded = isinstance(first, ast.Call) and (
                    getattr(first.func, "id", None) == GUARD or getattr(first.func, "attr", None) == GUARD
                )
                # The reason may sit on the line above the call or anywhere in it.
                span = lines[max(node.lineno - 2, 0) : (node.end_lineno or node.lineno)]
                exempt = any(EXEMPT in line for line in span)
                found.append((path.relative_to(BACKEND).as_posix(), node.lineno, guarded, exempt))
    return found


def test_the_scan_sees_the_launch_sites() -> None:
    launches = _launches()
    files = {f for f, _l, _g, _e in launches}
    # The sites that were already guarded before this rule existed: if the scan
    # cannot see them, every check below would pass on an empty list.
    assert "app/modules/boq/cad_import.py" in files
    assert "app/modules/bim_hub/ifc_processor.py" in files
    assert sum(1 for _f, _l, guarded, _e in launches if guarded) >= 4, launches


def test_every_converter_launch_is_guarded_or_says_why_not() -> None:
    bare = sorted(f"{f}:{line}" for f, line, guarded, exempt in _launches() if not guarded and not exempt)
    assert not bare, (
        "these launches in converter-aware modules bypass ddc_guard, so a DDC converter "
        "started here opens the vendor's page in the user's browser. Wrap the argv in "
        f"_guarded_converter_argv(...), or add a '# {EXEMPT} <reason>' comment on the call: {bare}"
    )


def test_an_exemption_is_not_also_guarded() -> None:
    # A reason on a guarded call is noise that would hide a later edit.
    both = sorted(f"{f}:{line}" for f, line, guarded, exempt in _launches() if guarded and exempt)
    assert not both, both
