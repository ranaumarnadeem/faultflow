"""A change to what decides a fault's verdict blocks resuming older campaigns.

``FAULTFLOW_PIPELINE_VERSION`` is part of the resume fingerprint (Policy 2), but only a
person knows when a change alters verdicts. This test makes that a decision: it fails
when one of the files below changed since ``pipeline_sources.json`` was written. Bump
the version if a stored verdict could now differ, then, either way, write it again::

    python3 tests/python/test_pipeline_version.py
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RECORD = Path(__file__).with_name("pipeline_sources.json")
SOURCES = (
    "src/core/atpg/**/*.[ch]pp",
    "src/core/fault/**/*.[ch]pp",
    "src/core/ir/**/*.[ch]pp",
    "src/core/scan/**/*.[ch]pp",
    "src/core/sim/**/*.[ch]pp",
    "faultflow/runner/progressive_atpg.py",
    "faultflow/scan/detection_pipeline.py",
    "faultflow/scan/protocol.py",
    "faultflow/scan/x_mask.py",
)


def _current() -> dict[str, object]:
    text = (ROOT / "faultflow/runner/runner.py").read_text(encoding="utf-8")
    version = text.split('FAULTFLOW_PIPELINE_VERSION = "', 1)[1].split('"', 1)[0]
    files = sorted({path for glob in SOURCES for path in ROOT.glob(glob)})
    return {
        "version": version,
        "sources": {
            path.relative_to(ROOT)
            .as_posix(): hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n"))
            .hexdigest()[:16]
            for path in files
        },
    }


def test_every_named_source_exists() -> None:
    for glob in SOURCES:
        assert list(ROOT.glob(glob)), glob


def test_a_verdict_changing_source_was_weighed_for_a_version_bump() -> None:
    record, current = json.loads(RECORD.read_text(encoding="utf-8")), _current()
    old, new = record["sources"], current["sources"]
    assert isinstance(new, dict)
    changed = sorted(k for k in {*old, *new} if old.get(k) != new.get(k))
    assert record == current, (
        f"changed since {RECORD.name} was written: {changed}. If a verdict stored by "
        "an older campaign could now differ, bump FAULTFLOW_PIPELINE_VERSION "
        "(faultflow/runner/runner.py). Then run: python3 "
        "tests/python/test_pipeline_version.py"
    )


if __name__ == "__main__":
    RECORD.write_text(json.dumps(_current(), indent=1) + "\n", encoding="utf-8")
