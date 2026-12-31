"""`ff.py autombist-generate --config mbist.yml` on autoMBIST's spec flow.

autoMBIST's command line no longer has `generate --config ... --emit-manifest` or
`wrap-test-access`: `autombist generate mbist.yml --out OUT` writes OUT/build.json,
the MBIST top and every controller (each with its manifest.json), and
`autombist add_jtag OUT/jtag.yml` inserts the TAP and records the chip in
OUT/jtag/chip.json. FaultFlow runs `generate`, then with --test-access `add_jtag`
and builds the chip from chip.json; without it, it elaborates the MBIST top the
way add_jtag does, without a TAP, records that netlist and its SHA-256 beside
build.json (a FaultFlow build record) and builds from that.

The autoMBIST runs are a stand-in (autombist_fake) that copies the captured
output of one real spec (tests/fixtures/autombist/chip_mbist). Reading or
elaborating a netlist runs Yosys.
"""

from __future__ import annotations

import json
import shutil
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from autombist_fake import calls, fake_autombist

import faultflow.integrations.autombist as autombist
from faultflow.config import ConfigError, load_config
from faultflow.integrations.autombist import (
    AutombistManifestError,
    AutombistRunError,
    access_nonscan_settings,
    invoke_autombist_add_jtag,
    invoke_autombist_spec_generate,
    load_autombist_manifest,
    run_autombist_generate,
    synthesize_from_manifest,
)
from faultflow.integrations.autombist_chip import (
    BUILD_RECORD_FORMAT,
    elaborate_build,
    load_autombist_build,
    load_autombist_chip,
)

ROOT = Path(__file__).resolve().parents[3]
CHIPS = ROOT / "tests/fixtures/autombist/chip_mbist"
GENERATED = CHIPS / "generate"
SKY130_LIBERTY = ROOT / "cells/sky130/sky130_fd_sc_hd__tt_025C_1v80.lib"
SKY130_CELL_MAP = ROOT / "cells/sky130/sky130_fd_sc_hd.json"
MEMORIES = {
    "u_mbist1.u_mem_ram0": "sram_1rw",
    "u_mbist1.u_mem_ram1": "sram_1rw",
    "u_mbist1.u_mem_ram2": "sram_1rw",
    "u_mbist2.u_sram": "sram_2rw_dut",
}

needs_yosys = pytest.mark.skipif(
    shutil.which("yosys") is None, reason="reading a netlist needs yosys"
)


def _fake_run(returncode: int = 0, stderr: str = "", writes: Path | None = None):
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(list(argv))
        if writes is not None:
            writes.parent.mkdir(parents=True, exist_ok=True)
            writes.write_text("{}", encoding="utf-8")
        return SimpleNamespace(returncode=returncode, stdout="", stderr=stderr)

    return run, calls


# The two autoMBIST commands.


def test_generate_runs_autombist_generate_on_the_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "out"
    run, argv = _fake_run(writes=out / "build.json")
    monkeypatch.setattr(autombist, "run_tool", run)

    build = invoke_autombist_spec_generate(
        tmp_path / "mbist.yml", out, cmd=("python3", "-m", "autombist.cli")
    )

    assert build == out / "build.json"
    assert argv == [
        [
            "python3",
            "-m",
            "autombist.cli",
            "generate",
            str(tmp_path / "mbist.yml"),
            "--out",
            str(out),
        ]
    ]


def test_a_failed_generate_raises_with_its_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = _fake_run(returncode=1, stderr="mbist.yml: controllers: ram9 unknown")
    monkeypatch.setattr(autombist, "run_tool", run)

    with pytest.raises(AutombistRunError, match="ram9 unknown"):
        invoke_autombist_spec_generate(tmp_path / "mbist.yml", tmp_path / "out")


def test_a_generate_that_writes_no_build_record_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = _fake_run()
    monkeypatch.setattr(autombist, "run_tool", run)

    with pytest.raises(AutombistRunError, match="build.json"):
        invoke_autombist_spec_generate(tmp_path / "mbist.yml", tmp_path / "out")


def test_add_jtag_runs_on_the_jtag_spec_and_returns_its_chip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jtag_yml = tmp_path / "out" / "jtag.yml"
    run, argv = _fake_run(writes=tmp_path / "out" / "jtag" / "chip.json")
    monkeypatch.setattr(autombist, "run_tool", run)

    chip = invoke_autombist_add_jtag(jtag_yml)

    assert chip == tmp_path / "out" / "jtag" / "chip.json"
    assert argv == [["autombist", "add_jtag", str(jtag_yml)]]


def test_an_add_jtag_failure_or_missing_chip_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jtag_yml = tmp_path / "out" / "jtag.yml"
    run, _ = _fake_run(returncode=1, stderr="autombist: warptap is not installed")
    monkeypatch.setattr(autombist, "run_tool", run)
    with pytest.raises(AutombistRunError, match="warptap is not installed"):
        invoke_autombist_add_jtag(jtag_yml)

    run, _ = _fake_run()
    monkeypatch.setattr(autombist, "run_tool", run)
    with pytest.raises(AutombistRunError, match="chip.json"):
        invoke_autombist_add_jtag(jtag_yml)


# run_autombist_generate: generate, then add_jtag or FaultFlow's elaboration.


def _run_captured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> tuple[Any, list[str], Path]:
    """run_autombist_generate against the stand-in, synthesis captured: (the
    manifest synthesis got, the autoMBIST calls, the output directory)."""
    cmd, log = fake_autombist(tmp_path)
    seen: dict[str, Any] = {}

    def synthesize(manifest: Any, **kw: Any) -> str:
        seen["manifest"] = manifest
        seen.update(kw)
        return "result"

    monkeypatch.setattr(autombist, "synthesize_from_manifest", synthesize)
    out = tmp_path / "out"
    result = run_autombist_generate(
        tmp_path / "mbist.yml",
        out,
        autombist_cmd=tuple(cmd.split()),
        liberty=SKY130_LIBERTY,
        cell_lib=SKY130_CELL_MAP,
        **kwargs,
    )
    assert result == "result" and seen["out"] == out
    return seen["manifest"], calls(log), out


@needs_yosys
def test_test_access_runs_add_jtag_and_builds_the_chip_it_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, ran, out = _run_captured(tmp_path, monkeypatch, test_access=True)

    assert ran == [
        f"generate {tmp_path / 'mbist.yml'} --out {out}",
        f"add_jtag {out / 'jtag.yml'}",
    ]
    assert manifest == load_autombist_chip(out / "jtag" / "chip.json")
    assert manifest.test_access.access == "ijtag"


@needs_yosys
def test_without_test_access_the_mbist_top_is_elaborated_without_a_tap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest, ran, out = _run_captured(tmp_path, monkeypatch)

    assert ran == [f"generate {tmp_path / 'mbist.yml'} --out {out}"]
    assert manifest.path is not None and manifest.path.parent.parent == out
    record = json.loads(manifest.path.read_text(encoding="utf-8"))
    assert record["format"] == BUILD_RECORD_FORMAT
    assert (manifest.path.parent / record["build"]).resolve() == (
        out / "build.json"
    ).resolve()
    access = manifest.test_access
    assert access.access == "none" and not access.has_tap
    assert access.instruments == () and access.branch_sibs == ()
    assert {
        i.hierarchical_path: i.module_type
        for i in access.instances
        if i.category == "memory"
    } == MEMORIES


def test_algo_is_gone_with_the_spec_flow(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        run_autombist_generate(  # type: ignore[call-arg]
            tmp_path / "mbist.yml",
            tmp_path / "out",
            liberty=SKY130_LIBERTY,
            cell_lib=SKY130_CELL_MAP,
            algo="march-c",
        )


# The build record: FaultFlow's elaboration of the MBIST top.


@needs_yosys
def test_the_elaborated_build_plans_what_the_chip_plans_without_the_tap(
    tmp_path: Path,
) -> None:
    """Elaborated the way add_jtag elaborates it, the MBIST top gives the same
    controller instances, spelled the same (the same `$paramod` names), and the
    same memories as the chip add_jtag built from it -- and nothing of a TAP."""
    record = elaborate_build(GENERATED / "build.json", tmp_path / "elab")
    manifest = load_autombist_manifest(record)
    assert manifest == load_autombist_build(record)
    access = manifest.test_access
    assert access is not None
    chip = load_autombist_chip(CHIPS / "ijtag/jtag/chip.json").test_access
    assert chip is not None

    def mbist(plan: Any) -> dict[str, tuple[str, str, str]]:
        return {
            i.hierarchical_path: (i.category, i.hierarchy_hint, i.module_type)
            for i in plan.instances
            if i.category in ("memory", "mbist_controller")
        }

    assert mbist(access) == mbist(chip)
    assert Counter(i.category for i in access.instances) == {
        "memory": 4,
        "mbist_controller": 2,
    }
    assert access.top_module == manifest.top_module == "chip_mbist"
    assert access.output_verilog.is_file()
    assert access.boundary_ports == () and access.idcode_value is None


@needs_yosys
def test_a_changed_elaborated_netlist_is_refused(tmp_path: Path) -> None:
    record = elaborate_build(GENERATED / "build.json", tmp_path / "elab")
    netlist = load_autombist_build(record).wrapper
    netlist.write_text(netlist.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    with pytest.raises(AutombistManifestError, match="SHA-256"):
        load_autombist_manifest(record)


def test_a_build_whose_sources_are_missing_is_refused(tmp_path: Path) -> None:
    shutil.copytree(GENERATED, tmp_path / "gen")
    (tmp_path / "gen" / "chip_mbist.v").unlink()

    with pytest.raises(AutombistManifestError, match="chip_mbist.v"):
        elaborate_build(tmp_path / "gen" / "build.json", tmp_path / "elab")


@needs_yosys
def test_a_design_without_a_tap_has_no_tap_settings(tmp_path: Path) -> None:
    """No TAP: nothing to run non-scan, no scan_tap, nothing for ff.py jtag."""
    from faultflow.jtag.command import _test_access

    record = elaborate_build(GENERATED / "build.json", tmp_path / "elab")
    manifest = load_autombist_manifest(record)

    with pytest.raises(AutombistManifestError, match="TAP"):
        access_nonscan_settings(manifest)
    with pytest.raises(ConfigError, match="scan_tap"):
        synthesize_from_manifest(
            manifest,
            out=tmp_path / "synth",
            liberty=SKY130_LIBERTY,
            cell_lib=SKY130_CELL_MAP,
            scan_tap=True,
        )
    cfg = SimpleNamespace(autombist_manifest=record)
    assert _test_access(cfg) is None  # type: ignore[arg-type]


@pytest.mark.integration
@needs_yosys
def test_an_mbist_top_without_a_tap_is_synthesized(
    tmp_path: Path, require_cpp_core: None
) -> None:
    record = elaborate_build(GENERATED / "build.json", tmp_path / "elab")
    manifest = load_autombist_manifest(record)

    result = synthesize_from_manifest(
        manifest,
        out=tmp_path / "synth",
        liberty=SKY130_LIBERTY,
        cell_lib=SKY130_CELL_MAP,
    )

    assert result.top_module == "chip_mbist"
    assert set(result.blackbox_instances) == set(MEMORIES)
    assert result.instance_counts == {"memory": 4, "mbist_controller": 2}
    assert result.nonscan_cells == () and result.scan_holds == ()
    composed = json.loads(result.composed_json_path.read_text(encoding="utf-8"))
    top = composed["modules"]["chip_mbist"]
    for path, module in MEMORIES.items():
        assert top["cells"][path]["type"] == module
    assert not any(name.startswith("warptap_") for name in top["cells"])
    cfg = load_config(result.ofs_path, result.top_module)
    assert cfg.autombist_manifest == record.resolve()
    assert set(cfg.blackbox_instances) == set(MEMORIES)
    assert [c.port for c in cfg.clocks] == ["clk"]
    assert cfg.scan.chains == 1 and cfg.scan.nonscan_cells == ()
