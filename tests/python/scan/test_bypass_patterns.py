"""Patterns through the compression bypass: ``ff.py sim --scan --bypass``.

With [compression] bypass (or [compaction] bypass alone) the composed chip has a plain
port at each chain's head and tail: the bypass pin at 1, a tester shifts the core's own
patterns as if there were no decompressor and no compactor. The bypass run grades just
that, a campaign of its own beside the compressed one:

- it is the uncompressed chip's run -- the same patterns, the same verdict for every
  fault;
- its patterns carry ``access: bypass``, and the tester program holds the bypass pin;
  they replay on the composed chip (FaultFlow's simulator and the sky130 cells, alone
  and overlapped, as STIL), and every credit is detected there, on the chip itself;
- with the pin at 0 the same cycles don't replay: the pin is what makes them work;
- the compressed campaign, its patterns and its status are untouched."""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import clock_designs
import setup_designs
import wrap_flow
from clock_designs import TOP, crossing_domains, ring, run_steps, write_design
from faultflow.config import load_config
from scan_credit import chip_credit_not_reproduced, credit_not_reproduced
from scan_replay import replay_on_cells

ROOT = Path(__file__).resolve().parents[3]
COMPRESSION = "[compression]\nenabled = true\nchannels = 8\n"
COMPACTION = "[compaction]\nenabled = true\nchannels = 2\n"
BYPASS = "bypass = true\n"
SCAN = "[scan]\nchains = 3\n\n"
CAMPAIGN = "scan_bypass"
# The wrapped ring's inputs, unknown to its INTEST.
ENVIRONMENT = ("d0", "d1")

# How the chip is composed, its sections, and whether a pin chooses the bypass.
SHAPES: dict[str, tuple[tuple[str, ...], str, bool]] = {
    "compressed": (("scan-compress",), COMPRESSION + BYPASS, True),
    "compacted": (("scan-compact",), COMPACTION + BYPASS, False),
    "both": (
        ("scan-compress", "scan-compact"),
        f"{COMPRESSION}{BYPASS}\n{COMPACTION}",
        True,
    ),
}


@pytest.fixture
def flow_tools() -> None:
    from faultflow.runner.runner import _load_core

    if shutil.which("yosys") is None or _load_core() is None:
        pytest.skip("needs Yosys on PATH and the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


def _flow(
    work: Path,
    design: dict[str, Any],
    sections: str,
    compose: tuple[str, ...],
    *runs: list[str],
    patch: pytest.MonkeyPatch,
) -> Any:
    """init, scan, scan-check, `compose`, then each of `runs`, in `work`."""
    work.mkdir(parents=True, exist_ok=True)
    patch.chdir(work)
    ofs = write_design(work, design, sections)
    steps = [["init"], ["scan"], ["scan-check"], *[[s] for s in compose], *runs]
    assert run_steps(ofs, *steps) == [0] * len(steps)
    return load_config(ofs, TOP)


def _sim(path: Path, *flags: str) -> list[str]:
    return ["sim", "--scan", *flags, "--export-patterns", str(path)]


def _load(path: Path) -> list[dict[str, Any]]:
    return list(json.loads(path.read_text(encoding="utf-8")))


def _verdicts(cfg: Any, campaign_type: str) -> dict[tuple[str, str], tuple[Any, ...]]:
    """(site key, type) -> every verdict column, of the latest such campaign."""
    with sqlite3.connect(cfg.db_path) as conn:
        rows = conn.execute(
            "SELECT fault_site_key, fault_type, status, exclusion, "
            "protocol_unresolved, compression_unresolved, compaction_unresolved, "
            "blackbox_unresolved, hold_unresolved FROM faults WHERE campaign_id = "
            "(SELECT MAX(id) FROM campaigns WHERE campaign_type = ?)",
            (campaign_type,),
        ).fetchall()
    assert rows, campaign_type
    return {(str(r[0]), str(r[1])): tuple(r[2:]) for r in rows}


def _replay(cfg: Any, patterns: list[dict[str, Any]]) -> list[str]:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    problems: list[str] = []
    for overlap in (False, True):
        problems += replay_patterns(
            _load_core(),
            manifest,
            patterns,
            resolve_scan_cell_map(cfg),
            unsupported=cfg.simulation.unsupported_cells,
            overlap=overlap,
        )
    return problems


def _assert_the_chip_takes_them(
    cfg: Any,
    patterns: Path,
    work: Path,
    *,
    unknown_inputs: tuple[str, ...] = (),
    launch: str = "",
) -> None:
    """Every pattern replays on the composed chip, and every credit holds in the
    full protocol, on the core and on the chip."""
    exported = _load(patterns)
    assert exported and all(p["access"] == "bypass" for p in exported)
    assert all(not p.get("channel_seqs") for p in exported)
    assert _replay(cfg, exported) == []
    assert (
        replay_on_cells(cfg, patterns, work / "replay", unknown_inputs=unknown_inputs)
        == []
    )
    assert (
        credit_not_reproduced(
            cfg, patterns, loc=launch == "loc", campaign_type=CAMPAIGN
        )
        == []
    )
    if not launch:
        assert chip_credit_not_reproduced(cfg, patterns, CAMPAIGN, unknown_inputs) == []


@pytest.mark.integration
@pytest.mark.parametrize("shape", list(SHAPES))
def test_the_bypass_run_is_the_uncompressed_chips_run(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.bypass import bypass_manifest
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_program
    from faultflow.scan.tester_program import chip_of, cycles

    compose, sections, has_pin = SHAPES[shape]
    plain_patterns, patterns = tmp_path / "plain.json", tmp_path / "bypass.json"
    plain = _flow(
        tmp_path / "plain",
        ring(),
        SCAN,
        (),
        _sim(plain_patterns),
        patch=monkeypatch,
    )
    expected = _verdicts(plain, "scan")
    cfg = _flow(
        tmp_path / shape,
        ring(),
        SCAN + sections,
        compose,
        _sim(patterns, "--bypass"),
        patch=monkeypatch,
    )
    assert _verdicts(cfg, CAMPAIGN) == expected
    assert any(v[0] == "detected" for v in expected.values())
    exported = _load(patterns)
    assert [{k: v for k, v in p.items() if k != "access"} for p in exported] == _load(
        plain_patterns
    )
    _assert_the_chip_takes_them(cfg, patterns, tmp_path / shape)

    # The pin is what makes them work: the same cycles with it at 0 don't replay.
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    chip = chip_of(bypass_manifest(manifest))
    assert dict(chip.held) == ({"comp_bypass": 1} if has_pin else {})
    assert not chip.channel_ins and not chip.channel_bits
    if has_pin:
        idle = dataclasses.replace(chip, held={"comp_bypass": 0})
        assert replay_program(
            _load_core(), idle, cycles(idle, exported), resolve_scan_cell_map(cfg)
        )


@pytest.mark.integration
def test_the_compressed_campaign_is_untouched_by_a_bypass_run(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Both runs live in one workspace: the bypass between two compressed runs
    changes neither their verdicts nor their patterns, and each has its status."""
    compose, sections, _ = SHAPES["both"]
    first, bypass = tmp_path / "first.json", tmp_path / "bypass.json"
    cfg = _flow(
        tmp_path / "chip",
        ring(),
        SCAN + sections,
        compose,
        _sim(first),
        patch=monkeypatch,
    )
    before = _verdicts(cfg, "scan")
    ofs = tmp_path / "chip/chip.ofs"
    capsys.readouterr()
    assert run_steps(ofs, ["status", "--scan"]) == [0]
    status = capsys.readouterr().out
    assert run_steps(ofs, _sim(bypass, "--bypass")) == [0]
    assert _verdicts(cfg, "scan") == before
    assert all(p["channel_seqs"] for p in _load(first))
    capsys.readouterr()
    assert run_steps(ofs, ["status", "--scan"], ["status", "--scan", "--bypass"]) == [
        0,
        0,
    ]
    lines = capsys.readouterr().out.strip().splitlines()
    assert lines[0] == status.strip()
    detected = sum(v[0] == "detected" for v in _verdicts(cfg, CAMPAIGN).values())
    assert f"detected={detected} " in lines[1] and "scan_access=bypass" in lines[1]
    # Resumed, each campaign is still its own (the fingerprint names the bypass).
    again = tmp_path / "again.json"
    assert run_steps(ofs, _sim(again), _sim(again, "--bypass")) == [0, 0]
    assert _verdicts(cfg, "scan") == before


@pytest.mark.integration
@pytest.mark.parametrize("launch", ["loc", "los"])
def test_transition_patterns_go_through_the_bypass(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch, launch: str
) -> None:
    compose, sections, _ = SHAPES["both"]
    model = f"[fault_model]\nmodel = transition\nlaunch = {launch}\n"
    model += "collapsing = false\n\n"
    plain_patterns, patterns = tmp_path / "plain.json", tmp_path / "bypass.json"
    plain = _flow(
        tmp_path / "plain",
        ring(),
        model + SCAN,
        (),
        _sim(plain_patterns),
        patch=monkeypatch,
    )
    expected = _verdicts(plain, "scan")
    cfg = _flow(
        tmp_path / "chip",
        ring(),
        model + SCAN + sections,
        compose,
        _sim(patterns, "--bypass"),
        patch=monkeypatch,
    )
    assert _verdicts(cfg, CAMPAIGN) == expected
    assert all(p["launch"] == launch for p in _load(patterns))
    _assert_the_chip_takes_them(cfg, patterns, tmp_path / "chip", launch=launch)


@pytest.mark.integration
def test_capture_sets_overlap_without_rearming_the_decompressor(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two clock domains, one captured per pattern: in bypass a load doesn't use the
    ring, so no cycle is spent arming its reseed, and the loads all overlap."""
    from faultflow.scan.bypass import bypass_manifest
    from faultflow.scan.tester_program import chip_of, cycles

    compose, _, _ = SHAPES["both"]
    sections = f"{COMPRESSION}clock = clk_a\n{BYPASS}\n{COMPACTION}"
    patterns = tmp_path / "bypass.json"
    cfg = _flow(
        tmp_path / "chip",
        crossing_domains(),
        "[clocks]\nports = clk_a, clk_b\n\n" + SCAN + sections,
        compose,
        _sim(patterns, "--bypass"),
        patch=monkeypatch,
    )
    _assert_the_chip_takes_them(cfg, patterns, tmp_path / "chip")
    exported = _load(patterns)
    assert {tuple(p["capture_clocks"]) for p in exported} == {("clk_a",), ("clk_b",)}
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    chip = chip_of(bypass_manifest(manifest))
    phases = [c.phase for c in cycles(chip, exported, overlap=True)]
    longest = int(manifest["max_chain_length"])
    assert phases.count("unload") == longest
    assert phases.count("load") == longest * len(exported)


@pytest.mark.integration
def test_a_wrapped_blocks_intest_goes_through_the_bypass(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INTEST of a pin-wrapped block: the wrapper chains load through the plain ports
    they share with EXTEST, the core's through their own. EXTEST itself is refused
    with --bypass: it never uses the decompressor."""
    from faultflow.cli import main

    scan = "chains = 2\n"

    def intest(work: Path, sections: str, steps: list[list[str]]) -> Any:
        work.mkdir()
        monkeypatch.chdir(work)
        ofs = wrap_flow.scanned(work, sections, scan=scan)
        for step in steps:
            assert main([*step, "--top", wrap_flow.TOP, "-c", str(ofs)]) == 0, step
        return load_config(ofs, wrap_flow.TOP)

    plain_patterns, patterns = tmp_path / "plain.json", tmp_path / "bypass.json"
    plain = intest(
        tmp_path / "plain", "", [["intest", "--export-patterns", str(plain_patterns)]]
    )
    expected = _verdicts(plain, "scan")
    compose, sections, _ = SHAPES["both"]
    cfg = intest(
        tmp_path / "chip",
        sections,
        [
            *[[s] for s in compose],
            ["intest", "--bypass", "--export-patterns", str(patterns)],
        ],
    )
    assert _verdicts(cfg, CAMPAIGN) == expected
    _assert_the_chip_takes_them(
        cfg, patterns, tmp_path / "chip", unknown_inputs=ENVIRONMENT
    )
    with pytest.raises(SystemExit):
        main(["extest", "--bypass", "--top", wrap_flow.TOP, "-c", "chip.ofs"])


def _shared_chip(
    work: Path, patch: pytest.MonkeyPatch, scan: str, sections: str, *compose: str
) -> tuple[Any, Path]:
    """tests/fixtures/share_chip with scan on its functional pins, composed and run
    through the bypass: the config and the patterns' path."""
    from faultflow.cli import main

    top = "share_top"
    shutil.copy(ROOT / f"tests/fixtures/share_chip/rtl/{top}.v", work / f"{top}.v")
    ofs, patterns = work / "share.ofs", work / "bypass.json"
    ofs.write_text(
        f"[design]\nnetlist = {work / top}.v\n"
        f"cell_lib = {clock_designs.CELL_MAP_PATH}\n"
        f"liberty = {clock_designs.LIBERTY}\n\n"
        f"[scan]\nchains = 2\nhold = rst_n:1\nshare_scan_in = ctl[0], ctl[1]\n"
        f"share_scan_enable = ctl[2]\n{scan}\n{sections}",
        encoding="utf-8",
    )
    patch.chdir(work)
    steps = [["init"], ["scan"], ["scan-check"], *[[s] for s in compose]]
    for step in (*steps, _sim(patterns, "--bypass")):
        assert main([*step, "--top", top, "-c", str(ofs)]) == 0, step
    return load_config(ofs, top), patterns


@pytest.mark.integration
def test_the_bypass_on_shared_pins(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scan on functional pins: chain i loads from the i-th shared input and ends on
    the i-th shared output, and the bypass pin is a functional input too -- 1 while
    the chains shift, the pattern's own value in the capture."""
    from faultflow.scan.bypass import bypass_manifest
    from faultflow.scan.tester_program import chip_of, cycles

    cfg, patterns = _shared_chip(
        tmp_path,
        monkeypatch,
        "share_scan_out = q[0], q[1]\n",
        "[compression]\nenabled = true\nchannels = 1\nbypass = true\n"
        "bypass_port = d[3]\n\n[compaction]\nenabled = true\nchannels = 1\n",
        "scan-compress",
        "scan-compact",
    )
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    chip = chip_of(bypass_manifest(manifest))
    assert chip.scan_ins == ("ctl[0]", "ctl[1]")
    assert chip.scan_outs == ("q[0]", "q[1]")
    assert dict(chip.held) == {} and dict(chip.shift_held) == {"d[3]": 1}
    exported = _load(patterns)
    captured: set[int] = set()
    for cycle in cycles(chip, exported):
        if cycle.phase in ("load", "unload"):
            assert cycle.inputs["d[3]"] == 1
        elif cycle.phase == "capture":
            wanted = int(exported[cycle.pattern]["capture_pi_values"]["d[3]"])
            assert cycle.inputs["d[3]"] == wanted
            captured.add(wanted)
    assert captured == {0, 1}
    _assert_the_chip_takes_them(cfg, patterns, tmp_path)


@pytest.mark.integration
def test_the_compactors_bypass_alone_with_shared_scan_inputs(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No decompressor: the chains load through the shared pins themselves, which the
    capture drives with the pattern's values, not 0."""
    from faultflow.scan.bypass import bypass_manifest
    from faultflow.scan.tester_program import chip_of, cycles

    cfg, patterns = _shared_chip(
        tmp_path,
        monkeypatch,
        "",
        "[compaction]\nenabled = true\nchannels = 1\nbypass = true\n",
        "scan-compact",
    )
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    chip = chip_of(bypass_manifest(manifest))
    assert chip.scan_ins == chip.functional_ins == ("ctl[0]", "ctl[1]")
    exported = _load(patterns)
    for cycle in cycles(chip, exported):
        if cycle.phase == "capture":
            values = exported[cycle.pattern]["capture_pi_values"]
            assert all(cycle.inputs[p] == int(values[p]) for p in chip.scan_ins)
    _assert_the_chip_takes_them(cfg, patterns, tmp_path)


@pytest.mark.integration
def test_the_setup_program_runs_with_the_bypass_pin_held(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test setup program before the patterns: the pin of its own is 1 in its cycles
    too, so nothing of the bypass changes between the setup and the load."""
    from faultflow.cli import main
    from faultflow.scan.bypass import bypass_manifest
    from faultflow.scan.tester_program import chip_of, cycles

    monkeypatch.chdir(tmp_path)
    compose, _, _ = SHAPES["both"]
    cfg, _ = setup_designs.run_flow(
        tmp_path,
        "clk",
        setup_designs.SCAN_CLOCK,
        "cfg_en:0",
        scan="chains = 3\n",
        sections=f"{COMPRESSION}clock = clk\n{BYPASS}\n{COMPACTION}",
        compose=compose,
    )
    patterns = tmp_path / "bypass.json"
    ofs = next(tmp_path.glob("*.ofs"))
    step = [*_sim(patterns, "--bypass"), "--top", setup_designs.TOP, "-c", str(ofs)]
    assert main(step) == 0
    _assert_the_chip_takes_them(cfg, patterns, tmp_path)
    manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
    program = cycles(chip_of(bypass_manifest(manifest)), _load(patterns))
    assert any(cycle.phase == "setup" for cycle in program)
    assert {cycle.inputs["comp_bypass"] for cycle in program} == {1}


@pytest.mark.integration
def test_the_stil_and_the_shell_coverage_follow_the_bypass(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """write-patterns writes the bypass patterns as a STIL of their own, the pin at 1
    in every vector; they test shell faults the compressed ones can't."""
    compose, sections, _ = SHAPES["both"]
    compressed, bypass = tmp_path / "compressed.json", tmp_path / "bypass.json"
    _flow(
        tmp_path / "chip",
        ring(),
        SCAN + sections,
        compose,
        _sim(compressed),
        _sim(bypass, "--bypass"),
        ["write-patterns", "--patterns", str(bypass), "-o", "bypass.stil"],
        ["shell-coverage", "--patterns", str(compressed), "-o", "c.json"],
        ["shell-coverage", "--patterns", str(bypass), "-o", "b.json"],
        patch=monkeypatch,
    )
    stil = (tmp_path / "chip/bypass.stil").read_text(encoding="utf-8")
    for name in ("comp_bypass", "scan_in_0_byp", "scan_out_0_byp"):
        assert f'"{name}"' in stil, name
    reports = [
        json.loads((tmp_path / f"chip/{name}.json").read_text(encoding="utf-8"))
        for name in ("c", "b")
    ]
    assert reports[0]["faults"] == reports[1]["faults"]
    assert set(reports[0]["undetected"]) - set(reports[1]["undetected"])
    # Mixed, a tester couldn't apply them: each STIL is one access.
    mixed = tmp_path / "mixed.json"
    mixed.write_text(json.dumps(_load(compressed) + _load(bypass)), encoding="utf-8")
    assert run_steps(
        tmp_path / "chip/chip.ofs",
        ["write-patterns", "--patterns", str(mixed), "-o", "m.stil"],
    ) != [0]


@pytest.mark.integration
def test_a_chip_without_a_bypass_is_refused(
    tmp_path: Path,
    flow_tools: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Nothing composed, a decompressor or a compactor without its plain ports: each
    refusal says what to set; --bypass means nothing without --scan."""
    cases: list[tuple[str, tuple[str, ...], str]] = [
        ("", (), "no scan compression or compaction"),
        (COMPRESSION, ("scan-compress",), r"[compression] bypass = true"),
        (COMPACTION, ("scan-compact",), r"[compaction] bypass = true"),
    ]
    for number, (sections, compose, message) in enumerate(cases):
        work = tmp_path / str(number)
        _flow(work, ring(), SCAN + sections, compose, patch=monkeypatch)
        capsys.readouterr()
        codes = run_steps(work / "chip.ofs", ["sim", "--scan", "--bypass"])
        assert codes != [0]
        assert message in capsys.readouterr().err, message
    assert run_steps(tmp_path / "0/chip.ofs", ["sim", "--bypass"]) != [0]
    assert "--scan" in capsys.readouterr().err


@pytest.mark.integration
def test_the_tcl_shell_runs_the_bypass(
    tmp_path: Path, flow_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.shell.session import ProjectSession
    from faultflow.shell.tcl_bridge import TclBridge

    monkeypatch.chdir(ROOT)
    netlist = tmp_path / "chip.json"
    netlist.write_text(json.dumps(ring()), encoding="utf-8")
    session = ProjectSession(output_root=tmp_path / "output")
    bridge = TclBridge(session)
    patterns = tmp_path / "bypass.json"
    for command in (
        f"read_netlist {netlist} -top {TOP}",
        "use_lib_cells sky130",
        "synth",
        "add_scan -chains 3",
        "check_scan",
        "scan_compress -channels 8 -bypass on",
        f"run_atpg -scan -bypass -export-patterns {patterns}",
    ):
        bridge.eval(command)
    assert all(p["access"] == "bypass" for p in _load(patterns))
    assert "scan_access=bypass" in str(bridge.eval("status -scan -bypass"))


def test_an_older_database_takes_the_bypass_campaign(tmp_path: Path) -> None:
    """A workspace made before the bypass runs: its campaigns table is rebuilt with
    the new campaign type, its rows kept."""
    from faultflow.db.sqlite import SCHEMA_INDICES, SCHEMA_V3, connect, init_schema

    path = tmp_path / "old.sqlite"
    old = SCHEMA_V3.replace(", 'scan_bypass', 'scan_transition'", "")
    assert old != SCHEMA_V3
    insert = (
        "INSERT INTO campaigns (campaign_type, top, netlist_hash, cell_lib_hash, "
        "config_hash, template_hash, yosys_version, faultflow_version, collapsing, "
        "unsupported_cells, include_clock_faults, include_reset_faults) "
        "VALUES (?, 't', '', '', '', '', '', '', 0, 'fail', 0, 0)"
    )
    with sqlite3.connect(path) as conn:
        conn.executescript(old)
        conn.executescript(SCHEMA_INDICES)
        conn.execute(insert, ("scan_extest",))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("scan_bypass",))
        from faultflow.db.campaign import EXPECTED_USER_VERSION

        conn.execute(f"PRAGMA user_version = {EXPECTED_USER_VERSION}")
    with connect(path) as conn:
        init_schema(conn)
        conn.execute(insert, ("scan_bypass",))
        kinds = [r[0] for r in conn.execute("SELECT campaign_type FROM campaigns")]
    assert kinds == ["scan_extest", "scan_bypass"]
