"""A SoC with a TAP (``soc.test_access``) and scan compression of its own, and the
bypass of that compression.

- The SoC's channel ports are ``comp_si`` and ``comp_so`` beside a TAP, whose pins
  ``tdi`` and ``tdo`` are the names they have by default; a name that is a TAP pin is
  refused.
- ``ff.py project --bypass`` runs the SoC's EXTEST through the bypass: a campaign of
  its own, graded as on the SoC without compression.
- ``comp_bypass`` among ``soc.test_access``'s controls puts the bypass behind the TAP:
  the chip has no bypass pin, and each mode has a second program that opens it.
- Either way EXTEST grades as with everything on pins but for the controls' own faults,
  which are JTAG's; the patterns replay on the composed chip, after their program, and
  every credit holds there."""

from __future__ import annotations

import dataclasses
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from faultflow.config import load_config
from faultflow.project.manifest import ProjectError, load_soc_project
from faultflow.project.soc_flow import build_soc, project_output, soc_scope
from scan_credit import (
    chip_credit_not_reproduced,
    compressed_credit_not_reproduced,
    credit_not_reproduced,
)
from scan_replay import replay_on_cells
from soc_v2_fixtures import write_soc_v2
from warptap_helpers import skip_unless_warptap
from wrap_flow import manifest_validator

PORT = "comp_bypass"
COMPRESSION = (
    "[compression]\nenabled = true\nchannels = 2\nclock = clk\nbypass = true\n"
)
SECTIONS = f"{COMPRESSION}\n[compaction]\nenabled = true\nchannels = 1\n"
MODE_PINS = ("t_intest", "t_extest")
CAMPAIGNS = {"plain": "scan_extest", "comp": "scan_extest", "byp": "scan_bypass"}

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(shutil.which("yosys") is None, reason="needs Yosys on PATH"),
]


def _access(*controls: str) -> dict[str, Any]:
    return {
        "controls": list(controls),
        "reset": {"port": "rst_a", "active": "high"},
        "jtag": {"tck_max_mhz": 10},
    }


class Soc:
    """The project built under `root` and run once per kind in `kinds`: the SoC's
    scope, each run's EXTEST patterns and its chip report."""

    def __init__(self, root: Path, base: str, *kinds: str, **soc: Any) -> None:
        from faultflow.cli import main

        root.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.patterns = {kind: root / f"{kind}.json" for kind in kinds}
        self.chip: dict[str, dict[str, Any]] = {}
        with pytest.MonkeyPatch.context() as patch:
            patch.chdir(root)
            path = write_soc_v2(root, base=base, compressed=True, **soc)
            project = load_soc_project(path)
            out = project_output(project)
            for kind in kinds:
                flags = ["--bypass"] if kind == "byp" else []
                step = ["project", "-p", str(path), *flags, "--export-patterns"]
                assert main([*step, str(self.patterns[kind])]) == 0, kind
                self.chip[kind] = json.loads(
                    (out / "soc_coverage.json").read_text(encoding="utf-8")
                )
            config = load_config(project.base_config, project.soc.top)
            self.cfg = dataclasses.replace(
                soc_scope(project, config, out), test_mode="extest"
            )

    @property
    def manifest(self) -> dict[str, Any]:
        return dict(json.loads(self.cfg.scan_manifest_path.read_text("utf-8")))

    def core(self) -> dict[str, Any]:
        path = Path(str(self.manifest["generic_json"]))
        return dict(json.loads(path.read_text("utf-8"))["modules"][self.cfg.top])

    def composed(self) -> dict[str, Any]:
        entry = self.manifest["compaction"]
        data = json.loads(Path(str(entry["composed_json"])).read_text("utf-8"))
        return dict(data["modules"][str(entry["composed_top"])])

    def load(self, kind: str) -> list[dict[str, Any]]:
        return list(json.loads(self.patterns[kind].read_text(encoding="utf-8")))

    def verdicts(self, kind: str) -> dict[tuple[str, str], tuple[Any, ...]]:
        """(site key, type) -> every verdict column, in the latest run of `kind`; a
        collapsed fault's status is "collapsed": its representative stands for it."""
        with sqlite3.connect(self.cfg.db_path) as conn:
            rows = conn.execute(
                "SELECT fault_site_key, lower(fault_type), CASE WHEN collapsed_into "
                "IS NULL THEN status ELSE 'collapsed' END, exclusion, "
                "protocol_unresolved, compaction_unresolved, hold_unresolved FROM "
                "faults WHERE campaign_id = (SELECT MAX(id) FROM campaigns WHERE "
                "campaign_type = ?)",
                (CAMPAIGNS[kind],),
            ).fetchall()
        assert rows, kind
        return {(str(r[0]), str(r[1])): tuple(r[2:]) for r in rows}


def _tools() -> None:
    from faultflow.runner.runner import _load_core

    if _load_core() is None:
        pytest.skip("needs the C++ core")
    if shutil.which("iverilog") is None or shutil.which("vvp") is None:
        pytest.skip("needs iverilog")


@pytest.fixture(scope="module")
def plain(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The SoC without compression of its own, its static inputs pins."""
    _tools()
    return Soc(tmp_path_factory.mktemp("plain"), "", "plain", hold={"rst_a": 0})


@pytest.fixture(scope="module")
def pins(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """Compression, compaction and their bypass, every static input a pin."""
    _tools()
    root = tmp_path_factory.mktemp("pins")
    return Soc(root, SECTIONS, "comp", "byp", hold={"rst_a": 0})


@pytest.fixture(scope="module")
def tap(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The same with the mode pins and the bypass behind the TAP."""
    _tools()
    skip_unless_warptap("warptap.tap_integrity")
    root = tmp_path_factory.mktemp("tap")
    access = _access(*MODE_PINS, PORT)
    return Soc(root, SECTIONS, "comp", "byp", test_access=access)


@pytest.fixture(scope="module")
def mixed(tmp_path_factory: pytest.TempPathFactory) -> Soc:
    """The mode pins behind the TAP, the bypass a pin of the chip."""
    _tools()
    skip_unless_warptap("warptap.tap_integrity")
    root = tmp_path_factory.mktemp("mixed")
    return Soc(root, SECTIONS, "byp", test_access=_access(*MODE_PINS))


def test_the_bypass_run_grades_as_the_soc_without_compression(
    plain: Soc, pins: Soc
) -> None:
    assert pins.verdicts("byp") == plain.verdicts("plain")
    assert pins.chip["byp"]["chip"] == plain.chip["plain"]["chip"]
    # The patterns are the plain SoC's, loaded through the plain ports.
    loads = [p["load_seqs"] for p in plain.load("plain")]
    assert loads and [p["load_seqs"] for p in pins.load("byp")] == loads
    assert all(p["access"] == "bypass" for p in pins.load("byp"))
    assert all(p["channel_seqs"] for p in pins.load("comp"))


def test_the_channels_keep_clear_of_the_tap(pins: Soc, tap: Soc) -> None:
    manifest = tap.manifest
    manifest_validator().validate(manifest)
    assert manifest["compression"]["channel_port"] == "comp_si"
    assert manifest["compaction"]["channel_port"] == "comp_so"
    ports = tap.composed()["ports"]
    assert len(ports["comp_si"]["bits"]) == 2 and len(ports["comp_so"]["bits"]) == 1
    assert {"tck", "tms", "tdi", "trst_n", "tdo"} <= set(ports)
    assert len(ports["tdi"]["bits"]) == 1
    assert not {*MODE_PINS, PORT} & set(ports)
    # Without a TAP the names are the config's.
    assert pins.manifest["compression"]["channel_port"] == "tdi"
    assert pins.composed()["ports"][PORT]["direction"] == "input"


def test_the_bypass_is_a_register_bit_with_a_program_of_its_own(tap: Soc) -> None:
    from faultflow.scan.setup import setup_to_list
    from faultflow.wrap.record import mode_setup

    manifest, core = tap.manifest, tap.core()
    assert core["ports"][PORT]["direction"] == "output"
    driver = manifest["compression"]["core_select"]
    assert core["cells"][driver["cell"]]["connections"][driver["pin"]] == (
        core["ports"][PORT]["bits"]
    )
    for key in ("compression", "compaction"):
        assert manifest[key]["structural_check"]["status"] == "PASS"
    access = manifest["wrapper"]["access"]
    assert access["controls"][PORT]["values"] == dict.fromkeys(access["setups"], 0)
    assert access["controls"][PORT]["nets"] == core["ports"][PORT]["bits"]
    for mode in access["setups"]:
        assert access["bypass_setups"][mode] != access["setups"][mode]
    for kind, bypass in (("comp", False), ("byp", True)):
        program = setup_to_list(mode_setup(manifest, "extest", bypass=bypass))
        patterns = tap.load(kind)
        assert patterns and all(p["setup"] == program for p in patterns), kind


@pytest.mark.parametrize("kind", ["comp", "byp"])
def test_extest_grades_as_with_everything_on_pins(
    pins: Soc, tap: Soc, kind: str
) -> None:
    """Every fault both have is graded alike but the controls' own stems, JTAG's
    now; what the TAP adds is JTAG's, a clock's or a reset's, or proven redundant."""
    reference, graded = pins.verdicts(kind), tap.verdicts(kind)
    controls = tap.manifest["wrapper"]["access"]["controls"]
    stems = {f"net:{bit}:stem" for c in controls.values() for bit in c["nets"]}
    assert set(reference) <= set(graded), sorted(set(reference) - set(graded))[:5]
    moved = {key for key in reference if graded[key] != reference[key]}
    assert moved and {site for site, _ in moved} <= stems, sorted(moved)[:5]
    assert all(graded[key][1] == "jtag" for key in moved), sorted(moved)[:5]
    left = {
        key: verdict
        for key, verdict in graded.items()
        if key not in reference
        and verdict[1] not in ("jtag", "clock", "reset")
        and verdict[0] not in ("redundant", "collapsed")
    }
    assert not left, sorted(left.items())[:5]
    assert any(verdict[0] == "detected" for verdict in graded.values())
    # One chip number over every scope, no fault counted twice or left out.
    guards = tap.chip[kind]["guards"]
    assert guards["handoffs_owned"] and guards["no_fault_counted_twice"]
    assert tap.chip[kind]["chip"]["coverage_percent"] is not None


@pytest.mark.parametrize("kind", ["comp", "byp"])
@pytest.mark.parametrize("which", ["pins", "tap"])
def test_the_chip_takes_the_patterns(
    request: pytest.FixtureRequest, tmp_path: Path, which: str, kind: str
) -> None:
    from faultflow.runner.runner import _load_core
    from faultflow.scan.cell_map import resolve_scan_cell_map
    from faultflow.scan.chip_replay import replay_patterns

    soc: Soc = request.getfixturevalue(which)
    path, campaign = soc.patterns[kind], CAMPAIGNS[kind]
    assert soc.load(kind)
    for overlap in (False, True):
        assert (
            replay_patterns(
                _load_core(),
                soc.manifest,
                soc.load(kind),
                resolve_scan_cell_map(soc.cfg),
                overlap=overlap,
            )
            == []
        ), overlap
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(soc.root)
        assert replay_on_cells(soc.cfg, path, tmp_path / "replay") == []
        assert credit_not_reproduced(soc.cfg, path, campaign_type=campaign) == []
        if kind == "byp":
            assert chip_credit_not_reproduced(soc.cfg, path, campaign) == []
        else:
            assert compressed_credit_not_reproduced(
                soc.cfg, path, campaign_type=campaign
            ) == {"not_reproduced": [], "golden": []}


def test_the_bypass_may_stay_a_pin_beside_the_tap(
    pins: Soc, mixed: Soc, tmp_path: Path
) -> None:
    manifest = mixed.manifest
    assert mixed.composed()["ports"][PORT]["direction"] == "input"
    assert "bypass_setups" not in manifest["wrapper"]["access"]
    graded = mixed.verdicts("byp")
    reference = {
        k: v for k, v in pins.verdicts("byp").items() if graded[k][1] != "jtag"
    }
    assert reference and {k: graded[k] for k in reference} == reference
    path = mixed.patterns["byp"]
    assert replay_on_cells(mixed.cfg, path, tmp_path / "replay") == []
    assert chip_credit_not_reproduced(mixed.cfg, path, "scan_bypass") == []


def test_the_bypass_patterns_are_written_as_stil(tap: Soc, tmp_path: Path) -> None:
    from faultflow.cli import main

    stil = tmp_path / "bypass.stil"
    command = ["project", "write-patterns", "-p", str(tap.root / "project.json")]
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(tap.root)
        patterns = ["--patterns", str(tap.patterns["byp"]), "--out", str(stil)]
        assert main([*command, *patterns]) == 0
    text = stil.read_text(encoding="utf-8")
    heads = tap.manifest["compression"]["bypass"]["heads"]
    assert all(f'"{head}"' in text for head in heads.values())
    assert "tms" in text and PORT not in text


def test_the_program_is_what_opens_the_bypass(tap: Soc, tmp_path: Path) -> None:
    closed = tap.load("comp")[0]["setup"]
    wrong = tmp_path / "wrong.json"
    wrong.write_text(
        json.dumps([{**p, "setup": closed} for p in tap.load("byp")]), encoding="utf-8"
    )
    assert replay_on_cells(tap.cfg, wrong, tmp_path / "replay") != []


@pytest.mark.parametrize(
    ("base", "access", "said"),
    [
        # A channel port the user names like a TAP pin.
        (f"{COMPRESSION}channel_port = tck\n", MODE_PINS, "channel_port is tck"),
        # The bypass among the controls, and no bypass to set.
        (COMPRESSION.replace("bypass = true\n", ""), (*MODE_PINS, PORT), "bypass"),
        ("", (*MODE_PINS, PORT), "bypass"),
    ],
    ids=["channel-on-a-tap-pin", "compression-without-bypass", "no-compression"],
)
def test_what_the_tap_cannot_take_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base: str,
    access: tuple[str, ...],
    said: str,
) -> None:
    _tools()
    skip_unless_warptap("warptap.tap_integrity")
    monkeypatch.chdir(tmp_path)
    path = write_soc_v2(
        tmp_path, base=base, compressed=True, test_access=_access(*access)
    )
    project = load_soc_project(path)
    config = load_config(project.base_config, project.soc.top)
    with pytest.raises(ProjectError, match=said):
        build_soc(project, config, tmp_path / "out")


@pytest.mark.parametrize(
    ("action", "said"),
    [
        (["--bypass"], "no scan compression or compaction to bypass"),
        (
            ["retarget", "--block", "blkA", "--out", "x.json", "--bypass"],
            "--bypass is project run's",
        ),
    ],
    ids=["no-compression", "retarget"],
)
def test_a_bypass_run_needs_a_bypass(
    plain: Soc,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    action: list[str],
    said: str,
) -> None:
    from faultflow.cli import main

    monkeypatch.chdir(plain.root)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exit_:
        main(["project", *action, "-p", str(plain.root / "project.json")])
    assert exit_.value.code != 0
    assert said in capsys.readouterr().err


def test_a_project_takes_no_bypass_program_of_the_users(
    plain: Soc, tmp_path: Path
) -> None:
    """The SoC's TAP comes with its own; a chip's isn't a SoC's."""
    from faultflow.project.soc_flow import run_soc_project

    project = load_soc_project(plain.root / "project.json")
    config = load_config(project.base_config, project.soc.top)
    given = dataclasses.replace(
        config,
        compression=dataclasses.replace(
            config.compression, bypass_setup=tmp_path / "setup.json"
        ),
    )

    def never(*_: Any, **__: Any) -> None:
        raise AssertionError("refused before anything runs")

    with pytest.raises(ProjectError, match="bypass_setup"):
        run_soc_project(
            project, given, run_atpg=never, check_scan=never, out=tmp_path / "out"
        )
