"""The table files: a folder per library and spec, ``index.json`` and one JSON file per
cell. Written whole or not at all, and the same bytes every time.

A row is a string. ``01>0``: with the inputs at 0 and 1 (in the order of ``inputs``)
the output is 0, whatever came before. ``11,01>0``: it is when 11 came before. After
the ``>``, one character per output: the wrong value it takes (``0``, ``1``, or ``X``
for a voltage in between), or ``-`` where it is right. A ``?`` at the end marks a
voltage close to a limit."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.celldefects.errors import CellDefectError

FORMAT = "1-0-0"
INDEX = "index.json"
SCHEMA = Path(__file__).resolve().parents[2] / "schemas/cell_defects.schema.json"
SHOWS = (
    "output",  # a wrong 0 or 1
    "x_only",  # only voltages in between
    "current_only",  # right outputs, extra supply current
    "depends_on_earlier_state",  # nothing certain: a net floats
    "none",
    "failed",  # it didn't simulate: nothing is known
)
_ROW = re.compile(r"(?:([01]+),)?([01]+)>([01X-]+)(\??)")


@dataclass(frozen=True)
class Row:
    when: str
    then: str
    first: str | None = None
    marginal: bool = False

    def __str__(self) -> str:
        before = f"{self.first}," if self.first is not None else ""
        return f"{before}{self.when}>{self.then}{'?' if self.marginal else ''}"

    @classmethod
    def read(cls, text: str) -> "Row":
        m = _ROW.fullmatch(text)
        if m is None:
            raise CellDefectError(f"not a defect table row: {text!r}")
        return cls(m[2], m[3], m[1], bool(m[4]))


def dumps(data: Any) -> str:
    return json.dumps(data, indent=1, sort_keys=True) + "\n"


def write(path: Path, data: Any) -> str:
    """Write a file in one step; its SHA-256."""
    text = dumps(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    making = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        making.write_text(text, encoding="utf-8")
        making.replace(path)
    finally:
        making.unlink(missing_ok=True)
    return hashlib.sha256(text.encode()).hexdigest()


def load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise CellDefectError(f"cannot read {path}: {exc.strerror}") from exc
    except ValueError as exc:
        raise CellDefectError(f"{path} isn't valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise CellDefectError(f"{path} isn't a defect table file")
    return data


def load_index(folder: Path) -> dict[str, Any]:
    if not (folder / INDEX).exists():
        raise CellDefectError(f"no defect tables in {folder} (no {INDEX})")
    index = load(folder / INDEX)
    version = str(index.get("format", ""))
    if version.split("-")[0] != FORMAT.split("-")[0]:
        raise CellDefectError(
            f"{folder} is in table format {version or 'unknown'}; this FaultFlow "
            f"reads {FORMAT}"
        )
    return index


def rows_by_defect(cell: dict[str, Any]) -> dict[str, tuple[dict[str, bool], str]]:
    """Each defect's rows (without the ``?``, with whether they had it) and what it
    shows."""
    found = {}
    for behaviour in cell["behaviours"]:
        rows = {
            text.rstrip("?"): text.endswith("?")
            for text in (*behaviour["one"], *behaviour["two"])
        }
        for defect in behaviour["defects"]:
            found[defect] = (rows, behaviour["shows"])
    return found


@dataclass(frozen=True)
class Difference:
    rows: int  # in either table
    differ: int  # in one only
    clear: int  # of those, not close to a voltage limit
    defects: tuple[str, ...]  # with a differing row, or another ``shows``


def compare(a: dict[str, Any], b: dict[str, Any]) -> Difference:
    left, right = rows_by_defect(a), rows_by_defect(b)
    rows = differ = clear = 0
    defects = []
    for defect in sorted(set(left) | set(right)):
        x, shows_x = left.get(defect, ({}, ""))
        y, shows_y = right.get(defect, ({}, ""))
        only = set(x) ^ set(y)
        rows += len(set(x) | set(y))
        differ += len(only)
        clear += sum(not (x.get(row) or y.get(row)) for row in only)
        if only or shows_x != shows_y:
            defects.append(defect)
    return Difference(rows, differ, clear, tuple(defects))


def problems(folder: Path) -> list[str]:
    """What is wrong with a folder of tables: the schema, the checksums, and any cell
    of the library that is neither built nor listed with a reason."""
    index = load_index(folder)
    found = _against_schema(index, "index", INDEX)
    if found:
        return found
    for name, entry in sorted(index["cells"].items()):
        path = folder / entry["file"]
        if not path.exists():
            found.append(f"{name}: {entry['file']} is missing")
            continue
        if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            found.append(f"{name}: {entry['file']} isn't the file that was built")
            continue
        cell = load(path)
        bad = _against_schema(cell, "cell", entry["file"])
        found += bad or _rows(name, cell)
    listed = set(index["cells"]) | set(index["skipped"]) | set(index["failed"])
    found += [
        f"{n}: neither built nor skipped" for n in index["library"] if n not in listed
    ]
    found += [f"{name}: {why}" for name, why in sorted(index["failed"].items())]
    return found


def _rows(name: str, cell: dict[str, Any]) -> list[str]:
    ins, outs = len(cell["inputs"]), len(cell["outputs"])
    found = []
    for behaviour in cell["behaviours"]:
        for kind, first in (("one", False), ("two", True)):
            for text in behaviour[kind]:
                row = Row.read(text)
                widths = {len(row.when), len(row.first or row.when)}
                if (
                    widths != {ins}
                    or len(row.then) != outs
                    or (row.first is not None) != first
                ):
                    found.append(f"{name}: bad row {text!r}")
    return found


def _against_schema(data: dict[str, Any], kind: str, name: str) -> list[str]:
    try:
        import jsonschema  # type: ignore[import-untyped]
    except ImportError:
        keys = {
            "index": ("cells", "failed", "format", "library", "provenance", "skipped"),
            "cell": ("behaviours", "cell", "inputs", "key", "outputs"),
        }[kind]
        return [f"{name}: no {key!r}" for key in keys if key not in data]
    schema = json.loads(SCHEMA.read_text(encoding="utf-8"))
    schema["$ref"] = f"#/$defs/{kind}"
    errors = jsonschema.Draft202012Validator(schema).iter_errors(data)
    return [
        f"{name}: {'/'.join(map(str, e.absolute_path)) or 'file'}: {e.message[:200]}"
        for e in errors
    ]
