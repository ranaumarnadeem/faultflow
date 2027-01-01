from __future__ import annotations


class CellDefectError(RuntimeError):
    """A table that can't be built or read."""


class Skipped(CellDefectError):
    """A cell no table is built for, with the reason."""
