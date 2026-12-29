"""Writing over a file, or adding to it: what ``write-patterns`` and ``write-testbench``
do when theirs is there already.

By default they stop. ``overwrite`` writes the file again. ``append`` adds the patterns
the file doesn't have, as a pattern block of their own, and leaves every block that is
there as it is: only right when the patterns in it are still the export's first ones.
Each file therefore says in its header which patterns its blocks hold, and their digest
(:class:`Record`), and what it holds is made again and compared before anything is
added."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from faultflow.scan.errors import ScanError
from faultflow.scan.tester_program import Chip, Cycle, for_both_models, pattern_blocks

_RECORD = re.compile(r"patterns in blocks of ([\d ]+), sha256 ([0-9a-f]{64})")


def may_write(
    paths: Iterable[Path], source: Path, *, overwrite: bool, append: bool
) -> None:
    """Refuse to touch a file that is there, unless one of the two is asked for, and
    ``source``, the patterns that are read, whatever is."""
    paths = list(paths)
    if overwrite and append:
        raise ScanError("-overwrite and -append: choose one")
    for path in paths:
        if path.exists() and source.exists() and path.samefile(source):
            raise ScanError(
                f"{path} holds the patterns to write: choose a new filename"
            )
    if overwrite or append:
        return
    for path in paths:
        if path.exists():
            raise ScanError(
                f"{path} already exists: choose a new filename or set -overwrite TRUE"
            )


@dataclass(frozen=True)
class Record:
    """How many patterns each block holds, in the export's order, and their digest."""

    counts: tuple[int, ...]
    digest: str

    @classmethod
    def of(cls, patterns: Sequence[Mapping[str, Any]], counts: Sequence[int]) -> Record:
        text = json.dumps(list(patterns), sort_keys=True, separators=(",", ":"))
        return cls(tuple(counts), hashlib.sha256(text.encode("utf-8")).hexdigest())

    def __str__(self) -> str:
        counts = " ".join(str(count) for count in self.counts)
        return f"patterns in blocks of {counts}, sha256 {self.digest}"

    @classmethod
    def read(cls, path: Path) -> Record:
        # In the header, which ends long before this.
        with path.open(encoding="utf-8") as text:
            found = _RECORD.search(text.read(20_000))
        if found is None:
            raise ScanError(
                f"{path} doesn't say which patterns it holds, as files from before "
                "-append don't: write it once with -overwrite TRUE"
            )
        return cls(tuple(int(n) for n in found[1].split()), found[2])


def blocks_of(
    chip: Chip,
    patterns: Sequence[Mapping[str, Any]],
    counts: Sequence[int],
    *,
    overlap: bool,
) -> dict[str, list[Cycle]]:
    """The patterns' blocks: the first `counts` holds as a file has them, then
    ``added_1`` and so on, each a program of its own. A pattern keeps its number."""
    if len(counts) == 1:
        return pattern_blocks(chip, patterns, overlap=overlap)
    blocks: dict[str, list[Cycle]] = {}
    start = 0
    for index, count in enumerate(counts):
        part = pattern_blocks(chip, patterns[start : start + count], overlap=overlap)
        for name, cycles in part.items():
            blocks[name if index == 0 else f"added_{index}"] = [
                replace(
                    cycle,
                    pattern=cycle.pattern + start,
                    unloading=(
                        None if cycle.unloading is None else cycle.unloading + start
                    ),
                )
                for cycle in cycles
            ]
        start += count
    return blocks


def counts_to_append(
    path: Path,
    patterns: Sequence[Mapping[str, Any]],
    written: Callable[[Sequence[Mapping[str, Any]], Record], Mapping[Path, str]],
) -> tuple[int, ...]:
    """The blocks to write `patterns` in so that those in the file stay: the file's, and
    one with the rest. ``written``: what the writer makes of patterns, by file; the
    files must hold that already."""
    if for_both_models(patterns):
        raise ScanError("-append doesn't take a run for both fault models")
    record = Record.read(path)
    held = sum(record.counts)
    first = patterns[:held]
    if held > len(patterns) or Record.of(first, record.counts) != record:
        raise ScanError(
            f"patterns 0 to {held - 1} changed since {path} was written: write it "
            "again with -overwrite TRUE"
        )
    if held == len(patterns):
        raise ScanError(f"{path} has all {held} patterns already: nothing to append")
    for file, text in written(first, record).items():
        if not file.exists() or file.read_text(encoding="utf-8") != text:
            raise ScanError(
                f"{file} isn't as FaultFlow wrote it (edited, or written with other "
                "options, clock speeds or another version): write it again with "
                "-overwrite TRUE"
            )
    return (*record.counts, len(patterns) - held)
