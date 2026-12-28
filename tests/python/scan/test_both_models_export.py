"""What a run for both fault models hands over ([fault_model] model =
stuck_at,transition): one pattern file, each pattern tagged with the models it is for;
its STIL, a pattern block or a file per kind of pattern; and the summary beside the two
coverage reports."""

from __future__ import annotations

import json
import shutil
from itertools import chain
from pathlib import Path
from typing import Any

import pytest

from clock_designs import run_steps
from faultflow.db import connect, latest_campaign_id
from faultflow.scan.pattern_export import scan_pattern_from_dict
from scan_replay import parser_verdict, replay_on_cells
from stil_expand import expand, model
from stuck_at_campaign import DESIGNS, MERGING, Campaign, campaign_in
from stuck_at_campaign import detected_on_protocol, faults, finished_campaign
from stuck_at_campaign import patterns, transitions_shown

BOTH = "model = stuck_at,transition\n"
CAMPAIGNS = {"stuck_at": "scan", "transition": "scan_transition"}


@pytest.fixture
def core() -> Any:
    from faultflow.runner.runner import _load_core

    found = _load_core()
    if found is None or shutil.which("iverilog") is None:
        pytest.skip("needs the C++ core and iverilog")
    return found


def _exported(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    core: Any,
    name: str,
    *options: str,
    lines: str = BOTH,
) -> tuple[Campaign, list[dict[str, Any]]]:
    """A finished run and the patterns it exported to work/patterns.json."""
    path = work / "patterns.json"
    export = ["--export-patterns", str(path), *options]
    c = finished_campaign(work, monkeypatch, core, name, lines, export)
    return c, json.loads(path.read_text("utf-8"))


def _compaction(setting: str) -> tuple[str, str]:
    return "--set", f"atpg.compaction={setting}"


# A design that needs both kinds of pattern whatever the compaction setting.
NEEDS_BOTH = ("one load each", "--set", "atpg.random_vectors=0")


def _detected(core: Any, c: Campaign, fault_model: str) -> set[int]:
    with connect(c.cfg.db_path) as conn:
        rows = conn.execute(
            "SELECT id FROM faults WHERE campaign_id = ? AND status = 'detected' "
            "AND exclusion = 'none' AND collapsed_into IS NULL",
            (latest_campaign_id(conn, CAMPAIGNS[fault_model]),),
        )
        return {int(r["id"]) for r in rows}


@pytest.mark.integration
@pytest.mark.parametrize(
    "name, compaction",
    [
        *((name, "dynamic") for name in [*DESIGNS, *MERGING]),
        ("resets", "none"),
        ("resets", "reverse"),
    ],
)
def test_the_file_is_the_kept_patterns_and_works_on_the_cells(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    compaction: str,
) -> None:
    """Both campaigns' kept patterns, the two-clock ones first, each once and tagged
    with the models whose campaign keeps it. A model's own patterns, read back from the
    file, show every fault its report counts, and all of them, from the file and from
    its STIL, do on the sky130 cells what they expect."""
    c, exported = _exported(tmp_path, monkeypatch, core, name, *_compaction(compaction))
    db = c.cfg.db_path
    kept = {m: set(patterns(db, campaign)) for m, campaign in CAMPAIGNS.items()}
    assert len(exported) == len(kept["stuck_at"] | kept["transition"])
    launches = [p.get("launch", "") for p in exported]
    assert launches == sorted(launches, reverse=True) and set(launches) <= {"loc", ""}
    for fault_model, campaign in CAMPAIGNS.items():
        own = [p for p in exported if fault_model in p["models"]]
        assert len(own) == len(kept[fault_model])
        assert all(p["models"] == sorted(p["models"]) for p in own)
        graded = campaign_in(tmp_path, core, name, c.cfg, c.ctx, campaign)
        detected = _detected(core, c, fault_model)
        left = [r for r in graded.rows if r.fault_id in detected]
        assert left
        shown = transitions_shown if fault_model == "transition" else None
        for pattern in map(scan_pattern_from_dict, own):
            if left:
                found = (shown or detected_on_protocol)(core, graded, pattern, left)
                left = [r for r in left if r.fault_id not in found]
        assert left == []
    assert all(p["models"] for p in exported)
    assert replay_on_cells(c.cfg, tmp_path / "patterns.json", tmp_path / "cells") == []


def _write(work: Path, stil: Path, *flags: str) -> int:
    given = ["--patterns", str(work / "patterns.json"), "-o", str(stil), *flags]
    given += ["--overwrite", "TRUE"]
    return int(run_steps(work / "chip.ofs", ["write-patterns", *given])[0])


@pytest.mark.integration
def test_the_stil_has_a_block_per_kind_in_one_burst_or_a_file_each(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chain_test import chain_test
    from faultflow.scan.tester_program import chip_of, pattern_blocks

    c, exported = _exported(tmp_path, monkeypatch, core, *NEEDS_BOTH)
    kinds = {
        "two_clock": [i for i, p in enumerate(exported) if p.get("launch")],
        "one_clock": [i for i, p in enumerate(exported) if not p.get("launch")],
    }
    assert all(kinds.values())
    chip = chip_of(json.loads(c.cfg.scan_manifest_path.read_text("utf-8")))
    # The chains' own test is each file's first block: either can be run alone.
    chains = chain_test(core, chip, exported[0], resolve_scan_cell_map(c.cfg))
    for flags in ([], ["--no-overlap"]):
        blocks = pattern_blocks(chip, exported, overlap=not flags)
        stil = tmp_path / "both.stil"
        capsys.readouterr()
        assert _write(tmp_path, stil, *flags) == 0
        assert f"patterns={len(exported)} " in capsys.readouterr().out
        text = stil.read_text("utf-8")
        assert 'PatList { "chain_test"; "two_clock"; "one_clock"; }' in text
        every = chain.from_iterable(blocks.values())
        assert expand(text) == model([*chains, *every])
        assert parser_verdict(stil) == ""

        assert _write(tmp_path, stil, "--split", *flags) == 0
        said = capsys.readouterr().out
        for kind, numbers in kinds.items():
            path = tmp_path / f"both_{kind}.stil"
            assert str(path) in said
            text = path.read_text("utf-8")
            assert f'PatList {{ "chain_test"; "{kind}"; }}' in text
            assert expand(text) == model([*chains, *blocks[kind]])
            assert parser_verdict(path) == ""
            # A pattern has the number it has in the file of both kinds.
            own = text[text.index(f'Pattern "{kind}"') :]
            assert [f'"pattern {i}":' in own for i in range(len(exported))] == [
                i in numbers for i in range(len(exported))
            ]
        assert "stuck-at coverage needs" in text.lower()


@pytest.mark.integration
def test_a_split_without_one_clock_patterns_leaves_no_file_of_them(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nor one an earlier write left, which wouldn't belong to these patterns."""
    _, exported = _exported(tmp_path, monkeypatch, core, *NEEDS_BOTH)
    path = tmp_path / "patterns.json"
    assert _write(tmp_path, tmp_path / "chip.stil", "--split") == 0
    one_clock = tmp_path / "chip_one_clock.stil"
    assert one_clock.exists()
    two_clock = [p for p in exported if p.get("launch")]
    path.write_text(json.dumps(two_clock), encoding="utf-8")
    assert _write(tmp_path, tmp_path / "chip.stil", "--split") == 0
    assert not one_clock.exists()
    assert (tmp_path / "chip_two_clock.stil").exists()


@pytest.mark.integration
def test_a_plain_run_exports_and_writes_as_before(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    c, exported = _exported(
        tmp_path, monkeypatch, core, "resets", lines="model = stuck_at\n"
    )
    assert exported and not any("models" in p for p in exported)
    assert not c.cfg.coverage_report_path.with_name("coverage_summary.rpt").exists()
    stil = tmp_path / "chip.stil"
    assert _write(tmp_path, stil) == 0
    assert 'PatList { "chain_test"; "_pattern_"; }' in stil.read_text("utf-8")
    capsys.readouterr()
    assert _write(tmp_path, stil, "--split") != 0
    assert "stuck_at,transition" in capsys.readouterr().err
    assert not list(tmp_path.glob("chip_*_clock.stil"))


@pytest.mark.integration
@pytest.mark.parametrize("compaction", ["none", "reverse", "dynamic"])
def test_the_summary_says_what_each_kind_of_pattern_is_needed_for(
    tmp_path: Path,
    core: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    compaction: str,
) -> None:
    c, exported = _exported(
        tmp_path, monkeypatch, core, *NEEDS_BOTH, *_compaction(compaction)
    )
    text_path = c.cfg.coverage_report_path.with_name("coverage_summary.rpt")
    assert f"summary={text_path}" in capsys.readouterr().out
    summary = json.loads(
        c.cfg.coverage_json_path.with_name("coverage_summary.json").read_text("utf-8")
    )
    two_clock = [p for p in exported if p.get("launch")]
    one_clock = len(exported) - len(two_clock)
    assert summary["patterns"] == {
        "total": len(exported),
        "two_clock": len(two_clock),
        "one_clock": one_clock,
    }
    for fault_model, suffix in (("stuck_at", ""), ("transition", "_transition")):
        report = json.loads(
            c.cfg.coverage_json_path.with_name(
                f"coverage_report{suffix}.json"
            ).read_text("utf-8")
        )["summary"]
        said = summary["models"][fault_model]
        own = [p for p in exported if fault_model in p["models"]]
        assert said["patterns"] == {
            "two_clock": sum(bool(p.get("launch")) for p in own),
            "one_clock": sum(not p.get("launch") for p in own),
        }
        for key in ("coverage_percent", "detected", "denominator"):
            assert said[key] == report[key]
    # The stuck-ats no two-clock pattern of the file shows, by the scan protocol.
    detected = _detected(core, c, "stuck_at")
    left = [r for r in c.rows if r.fault_id in detected]
    for pattern in map(scan_pattern_from_dict, two_clock):
        shown = detected_on_protocol(core, c, pattern, left)
        left = [r for r in left if r.fault_id not in shown]
    assert left and one_clock
    assert summary["models"]["stuck_at"]["only_on_one_clock"] == len(left)
    made = summary["atpg"]
    if compaction == "none":
        # Every pattern made is kept: what the transition ones alone show, and the rest.
        mine = [p for p in two_clock if "transition" in p["models"]]
        left = [r for r in c.rows if r.fault_id in detected]
        for pattern in map(scan_pattern_from_dict, mine):
            shown = detected_on_protocol(core, c, pattern, left)
            left = [r for r in left if r.fault_id not in shown]
        assert made == {
            "for_transitions": len(mine),
            "stuck_ats_on_those": len(detected) - len(left),
            "two_clock": len(two_clock) - len(mine),
            "one_clock": one_clock,
        }
    only = summary["models"]["stuck_at"]["only_on_one_clock"]
    text = text_path.read_text("utf-8")
    assert "Stuck-at coverage needs both kinds of pattern" in text
    assert f"{only} of its detected faults show on no two_clock pattern" in text


@pytest.mark.integration
def test_the_summary_says_so_when_two_clock_patterns_are_enough(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, exported = _exported(tmp_path, monkeypatch, core, "ring")
    assert all(p.get("launch") for p in exported)
    text = c.cfg.coverage_report_path.with_name("coverage_summary.rpt").read_text()
    assert "needs both kinds" not in text
    assert "The two_clock patterns show every detected fault of both models" in text


@pytest.mark.integration
def test_the_unified_report_has_both_models_campaigns(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.reporter.unified import write_unified_report

    c = finished_campaign(tmp_path, monkeypatch, core, "ring", BOTH)
    text = write_unified_report(c.cfg).read_text("utf-8")
    sections = text.split("scan transition campaign")
    assert len(sections) == 2
    for section, campaign in zip(sections, ("scan", "scan_transition")):
        found = faults(c.cfg.db_path, campaign).values()
        detected = sum(f.status == "detected" and not f.collapsed for f in found)
        assert f"detected: {detected}\n" in section


@pytest.mark.integration
def test_an_earlier_runs_file_does_not_outlive_a_failed_run(
    tmp_path: Path, core: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.scan import combined

    _exported(tmp_path, monkeypatch, core, "ring")
    path = tmp_path / "patterns.json"
    before = path.read_bytes()
    sim = ["sim", "--scan", "--export-patterns", str(path)]
    assert run_steps(tmp_path / "chip.ofs", sim) != [0]  # asks for --clean
    assert path.read_bytes() == before

    def failing(*_: Any, **__: Any) -> int:
        raise combined.RunnerError("stopped")

    monkeypatch.setattr(combined, "credit_transitions", failing)
    assert run_steps(tmp_path / "chip.ofs", [*sim, "--clean"]) != [0]
    assert not path.exists()
