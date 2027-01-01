"""Tables of the toy library, built on real simulators."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultflow.celldefects.spice import Copy, Defect
from faultflow.celldefects.tables import rows_by_defect
from faultflow.cli import main
from toy import CELL_MAP, gate, need, write_library


@pytest.fixture(autouse=True)
def _core(require_cpp_core: Any) -> None:
    """The cells' functions come from the core."""


def build(tmp_path: Path, out: str, *flags: str) -> Path:
    library = write_library(tmp_path / "lib")
    folder = tmp_path / out
    assert main(["build-cell-defects", *library, "--out", str(folder), *flags]) == 0
    (spec,) = folder.iterdir()
    return spec


def rows(spec: Path, cell: str) -> dict[str, tuple[set[str], str]]:
    data = json.loads((spec / f"toy__{cell}.json").read_text(encoding="utf-8"))
    return {d: (set(r), shows) for d, (r, shows) in rows_by_defect(data).items()}


ONLY = ("--cells", "nand2_1,and2_1", "--check-with", "none")


def test_a_nand2_worked_out_by_hand(tmp_path: Path) -> None:
    need("ngspice")
    found = rows(build(tmp_path, "out", *ONLY), "nand2_1")
    # A's NMOS always on: with A=0, B=1 it pulls Y down against A's PMOS.
    assert found["on:M2"] == ({"01>0"}, "output")
    # A's PMOS always off: at A=0, B=1 nothing drives Y, so it keeps what 11 left.
    assert found["off:M0"][0] == {"11,01>0"}
    assert found["off:M1"][0] == {"11,10>0"}
    # Either NMOS always off: Y never falls. 11 keeps the 1 any other pattern left.
    assert found["off:M2"][0] == {"00,11>1", "01,11>1", "10,11>1"}
    # The output on the supply: wrong at once, whatever came before.
    assert found["short:VPWR,Y"][0] == {"11>1"}
    # B's NMOS shorted across: A alone pulls Y down.
    assert found["short:VGND,mid"][0] == {"10>0"}


def test_both_simulators_give_the_same_rows(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    need("ngspice", "xyce")
    spec = build(tmp_path, "out", "--cells", "nand2_1,and2_1")
    assert "0 of" in capsys.readouterr().out
    index = json.loads((spec / "index.json").read_text(encoding="utf-8"))
    assert {c["check"]["differ"] for c in index["cells"].values()} == {0}
    assert main(["compare-cell-defects", str(spec), str(spec / "check-xyce")]) == 0
    assert "(0.00%)" in capsys.readouterr().out


def test_the_same_bytes_whatever_the_workers(tmp_path: Path) -> None:
    need("ngspice")
    one = build(tmp_path, "a", *ONLY, "--workers", "1")
    four = build(tmp_path, "b", *ONLY, "--workers", "4")
    files = sorted(p.name for p in one.iterdir())
    assert files == sorted(p.name for p in four.iterdir())
    for name in files:
        assert (one / name).read_bytes() == (four / name).read_bytes(), name


def test_the_same_rows_whatever_shares_a_deck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not the same bytes: the simulator's time steps follow every copy in the deck,
    and the recorded current with them."""
    need("ngspice")
    from faultflow.celldefects import build as module

    usual = build(tmp_path, "a", *ONLY)
    monkeypatch.setattr(module, "BATCH", 7)
    other = build(tmp_path, "b", *ONLY)
    for cell in ("nand2_1", "and2_1"):
        assert rows(usual, cell) == rows(other, cell)


def test_every_pattern_pair_says_what_the_table_says(tmp_path: Path) -> None:
    """The table is built from some pattern pairs only; here all are run."""
    need("ngspice")
    from faultflow.celldefects.build import Limits
    from faultflow.celldefects.command import Defaults, SpecBuild, make_spec
    from faultflow.celldefects.defects import list_defects, undriven
    from faultflow.celldefects.library import read_cell
    from faultflow.celldefects.spice import simulate
    from faultflow.command_args import _tcl_parser

    flags = [f.replace("--", "-") for f in write_library(tmp_path / "lib")]
    flags = [f.replace("-cell-map", "-cell_map") for f in flags]
    spec = make_spec(_tcl_parser("build-cell-defects").parse_args(flags), Defaults())
    maker = SpecBuild(spec, "ngspice", tmp_path / "x")
    cell = read_cell(spec.cell_map, spec.netlist, "toy__and2_1", maker.roles.core)
    bench, limits = maker.bench(cell), Limits(spec.low_below, spec.high_above)
    for defect in list_defects(cell.netlist, cell.inputs):
        copies = [
            Copy(defect, a, b, s) for b in range(4) for a in range(4) for s in (0, 1)
        ]
        runs = dict(zip(copies, simulate(bench, copies)))
        state = undriven(cell.netlist, cell.inputs, cell.outputs, defect)
        for when in range(4):
            seen = {
                limits.levels(run)
                for copy, run in runs.items()
                if copy.when == when and run is not None
            }
            if not state[when]:
                assert len(seen) == 1, (str(defect), when, seen)
            elif state[when] == "U" and len(seen) == 1:
                # Called floating though it always gives one wrong answer.
                assert seen == {cell.truth[when]}, (str(defect), when, seen)


def test_a_cell_that_isnt_its_function_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    need("ngspice")
    wrong = {**CELL_MAP, "toy__and2_*": gate("OR2", ["A", "B"], "X")}
    library = write_library(tmp_path / "lib", wrong)
    out = tmp_path / "out"
    main(["build-cell-defects", *library, "--out", str(out), *ONLY])
    said = capsys.readouterr().out
    assert "failed toy__and2_1: the good cell gives" in said
    assert "1 cells built, 0 already there, 0 skipped, 1 failed" in said
    (spec,) = out.iterdir()
    assert not (spec / "toy__and2_1.json").exists()
    with pytest.raises(SystemExit):
        main(["check-cell-defects", str(spec)])


def test_a_stopped_build_goes_on_and_a_changed_model_starts_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    need("ngspice")
    build(tmp_path, "out", "--cells", "inv_1", "--check-with", "none")
    capsys.readouterr()
    more = ("--cells", "inv_1,nand2_1", "--check-with", "none")
    build(tmp_path, "out", *more)
    assert "1 cells built, 1 already there" in capsys.readouterr().out
    flags = write_library(tmp_path / "lib")
    models = tmp_path / "lib/models.spice"
    models.write_text(models.read_text().replace("600u", "500u"), encoding="utf-8")
    from faultflow.celldefects import command

    command._hashes.clear()  # another process
    main(["build-cell-defects", *flags, "--out", str(tmp_path / "out"), *more])
    assert "2 cells built, 0 already there" in capsys.readouterr().out


def test_another_spec_never_lands_on_this_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    need("ngspice")
    small = ("--cells", "inv_1", "--check-with", "none")
    build(tmp_path, "out", *small, "--name", "mine")
    with pytest.raises(SystemExit):
        build(tmp_path, "out", *small, "--name", "mine", "--temp", "100")
    assert "celsius" in capsys.readouterr().err


def test_the_whole_library_is_built_or_skipped_with_a_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    need("ngspice")
    spec = build(tmp_path, "out", "--smallest", "--check-with", "none")
    index = json.loads((spec / "index.json").read_text(encoding="utf-8"))
    assert sorted(index["cells"]) == ["toy__and2_1", "toy__inv_1", "toy__nand2_1"]
    why = index["skipped"]
    assert "flip-flop" in why["toy__dff_1"] and "no inputs" in why["toy__tie_1"]
    assert "R0" in why["toy__res_1"] and "physical" in why["toy__fill_1"]
    assert "smallest" in why["toy__nand2_2"]
    assert main(["check-cell-defects", str(spec)]) == 0
    capsys.readouterr()
    assert main(["list-cell-defects", str(tmp_path / "out")]) == 0
    assert "3 cells, 5 skipped, 0 failed" in capsys.readouterr().out


def test_the_shell_builds_the_same(tmp_path: Path) -> None:
    need("ngspice")
    from faultflow.shell.session import ProjectSession
    from faultflow.shell.tcl_bridge import TclBridge

    by_cli = build(tmp_path, "cli", *ONLY)
    flags = " ".join(write_library(tmp_path / "lib")).replace("--cell-map", "-cell_map")
    flags = flags.replace("--", "-")
    shell = TclBridge(ProjectSession(output_root=tmp_path / "s"))
    shell.interp.eval(
        f"build_cell_defects {flags} -cells nand2_1,and2_1 -check_with none "
        f"-out {tmp_path / 'tcl'}"
    )
    (by_tcl,) = (tmp_path / "tcl").iterdir()
    name = "toy__nand2_1.json"
    assert (by_tcl / name).read_bytes() == (by_cli / name).read_bytes()
    told = shell.interp.eval(f"dict get [check_cell_defects {by_tcl}] message")
    assert "2 cells good" in told


def test_an_adder_has_both_its_functions(tmp_path: Path) -> None:
    import _faultflow_core as core

    from faultflow.celldefects.library import read_cell

    path = tmp_path / "fa.spice"
    path.write_text(
        ".subckt fa CO CI A B S VPWR\nM0 S A CO VPWR toy_pmos W=1u L=1u\n.ends\n",
        encoding="utf-8",
    )
    entry = {
        **gate("ADDF", ["A", "B", "CI"], "S"),
        "outputs": {"S": "S", "CO": "CO"},
    }
    cell = read_cell({"fa": entry}, path, "fa", core)
    assert (cell.inputs, cell.outputs) == (("CI", "A", "B"), ("CO", "S"))
    ones = [bin(pattern).count("1") for pattern in range(8)]
    assert list(cell.truth) == [(int(n >= 2), n % 2) for n in ones]
    # The pins' own names, where they aren't the functions': Sky130's COUT and SUM.
    path.write_text(path.read_text().replace(" S ", " SUM "), encoding="utf-8")
    entry["outputs"] = {"S": "SUM", "CO": "CO"}
    renamed = tmp_path / "renamed.spice"
    renamed.write_text(path.read_text(), encoding="utf-8")
    assert read_cell({"fa": entry}, renamed, "fa", core).truth == cell.truth


def test_a_deck_that_fails_is_split_down_to_the_bad_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from faultflow.celldefects import spice
    from faultflow.external_tools import ToolError

    bad = Copy(Defect("on", "M1"), 1, 1, 0)

    def fake(bench: Any, copies: Any) -> list[spice.Seen]:
        if bad in copies:
            raise ToolError("no convergence")
        return [spice.Seen((0.0,), 0.0) for _ in copies]

    monkeypatch.setattr(spice, "_simulate", fake)

    class Named:
        class cell:
            name = "toy"

    copies = [Copy(None, a, 0, 0) for a in range(5)] + [bad]
    done = spice.simulate(Named(), copies)  # type: ignore[arg-type]
    assert done[:5] == [spice.Seen((0.0,), 0.0)] * 5 and done[5] is None
