from __future__ import annotations

import argparse
import hashlib
import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping

from faultflow.command_args import describe_options
from faultflow.config import (
    BOTH_MODELS,
    CLOCK_SPEED_KEYS,
    OPTION_SECTIONS,
    SKY130_CELL_LIB,
    WALL_CLOCK_SAT_KEYS,
    AtpgConfig,
    ClockSpec,
    ConfigError,
    FaultflowConfig,
    FaultModelConfig,
    ReportConfig,
    ScanConfig,
    SimulationConfig,
    parse_bool_value,
    parse_conflict_schedule,
    parse_timeout_schedule,
    resolve_conflict_schedule,
    with_clock_speed,
    with_options,
)
from faultflow.external_tools import check_tools, configured, set_tool_paths
from faultflow.project.profiles import TechnologyProfile, get_profile
from faultflow.netlist.graph import NetlistLookupError
from faultflow.patterns.campaign import PatternError
from faultflow.wave.command import WaveError
from faultflow.diagnosis.command import DiagnosisError
from faultflow.service import ArtifactPolicy, FlowService, OperationResult
from faultflow.shell.errors import ShellError, precondition, unsupported


def _sat_conflict_schedule(current: str, options: Mapping[str, str]) -> str:
    """The run's sat_conflict_schedule under the session's options (see
    config.resolve_conflict_schedule): an explicit one wins, a wall-clock key
    alone selects the wall clock, neither keeps `current`."""
    try:
        return resolve_conflict_schedule(
            current,
            options.get("atpg.sat_conflict_schedule"),
            [key for key in WALL_CLOCK_SAT_KEYS if f"atpg.{key}" in options],
        )
    except ConfigError as exc:
        raise ShellError(str(exc), "CONFIG", "INVALID_VALUE")


@dataclass(frozen=True)
class SessionSnapshot:
    top: str | None
    source: str | None
    source_kind: str | None
    profile: str | None
    synthesized: bool
    scan_inserted: bool
    scan_checked: bool
    scan_campaign_stale: bool
    options: tuple[tuple[str, str], ...]


class ProjectSession:
    def __init__(
        self,
        *,
        output_root: Path = Path("output"),
        service: Any | None = None,
        baseline_config: FaultflowConfig | None = None,
    ) -> None:
        self.output_root = output_root
        self.service = service or FlowService(
            artifact_policy=ArtifactPolicy.WORKSPACE_ONLY
        )
        self.baseline_config = baseline_config
        self.top: str | None = None
        self.source: Path | None = None
        self.source_kind: str | None = None
        self.profile: TechnologyProfile | None = None
        self.synthesized = False
        self.scan_inserted = False
        self.scan_checked = False
        self.scan_campaign_stale = False
        self.options: dict[str, str] = {}
        self.declared_clocks: list[ClockSpec] = []
        self.declared_blackbox: list[str] = []
        self.test_mode: str = "functional"
        # The autoMBIST manifest the loaded design was built from: its
        # coverage report breaks coverage down by instance category.
        self.autombist_manifest: Path | None = None
        # [scan] nonscan_cells and [scan] hold: the TAP and IJTAG network an
        # autoMBIST design runs non-scan (autombist_generate, by default), and
        # [scan] scan_test_access when they are scan flops instead (-scan_tap).
        self.scan_nonscan_cells: tuple[str, ...] = ()
        self.scan_holds: tuple[tuple[str, int], ...] = ()
        self.scan_test_access: bool = False
        self._use_tools()

    def _use_tools(self) -> None:
        """Run the programs the config and the session's tools.* options name."""
        set_tool_paths(
            configured(with_options(self._options_base(), self._flow_options()))
        )

    def cell_defects(self, command: str, args: argparse.Namespace) -> OperationResult:
        """A faultflow.celldefects command, on the library in use if none is named."""
        from faultflow.celldefects.command import Defaults, run

        cfg = self._options_base()
        pdk, library = cfg.pdk, cfg.std_cell_library
        if self.profile is not None:
            name = self.profile.name
            if name == "sky130":
                name = "sky130A/sky130_fd_sc_hd"
            if "/" in name:
                pdk, library = name.split("+")[0].split("/", 1)
        message = run(command, args, Defaults(pdk, library, cfg.pdk_root))
        return OperationResult(command, self.top or "", message)

    def check_tools(self) -> OperationResult:
        return OperationResult("check_tools", self.top or "", check_tools()[0])

    @property
    def checkpoint_path(self) -> Path:
        if self.top is None:
            raise precondition("no design loaded", "NO_DESIGN")
        return self.output_root / self.top / ".faultflow" / "session.json"

    def snapshot(self) -> SessionSnapshot:
        return SessionSnapshot(
            top=self.top,
            source=str(self.source) if self.source is not None else None,
            source_kind=self.source_kind,
            profile=self.profile.name if self.profile is not None else None,
            synthesized=self.synthesized,
            scan_inserted=self.scan_inserted,
            scan_checked=self.scan_checked,
            scan_campaign_stale=self.scan_campaign_stale,
            options=tuple(sorted(self.options.items())),
        )

    def _checkpoint_payload(self) -> dict[str, object]:
        snap = asdict(self.snapshot())
        snap["output_root"] = str(self.output_root)
        snap["declared_clocks"] = [
            [cs.port, cs.off_state] for cs in self.declared_clocks
        ]
        snap["declared_blackbox"] = list(self.declared_blackbox)
        snap["test_mode"] = self.test_mode
        if self.autombist_manifest is not None:
            snap["autombist_manifest"] = str(self.autombist_manifest)
        if self.scan_nonscan_cells or self.scan_holds:
            snap["scan_nonscan_cells"] = list(self.scan_nonscan_cells)
            snap["scan_holds"] = [[port, value] for port, value in self.scan_holds]
        if self.scan_test_access:
            snap["scan_test_access"] = True
        return snap

    def checkpoint(self) -> tuple[Path, str]:
        path = self.checkpoint_path
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self._checkpoint_payload(), indent=2, sort_keys=True) + "\n"
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)
        return path, hashlib.sha256(text.encode("utf-8")).hexdigest()

    def read_netlist(self, path: Path, top: str) -> OperationResult:
        if self.top is not None:
            raise precondition(
                f"design '{self.top}' already loaded; use reset first",
                "NO_DESIGN",
            )
        if not path.exists():
            raise ShellError(f"netlist not found: {path}", "INPUT", "FILE_NOT_FOUND")
        suffix = path.suffix.lower()
        if suffix not in {".v", ".sv", ".json"}:
            raise ShellError(
                f"unsupported netlist extension: {suffix}",
                "INPUT",
                "UNSUPPORTED_EXTENSION",
            )
        if suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            modules = data.get("modules", {})
            if not isinstance(modules, dict) or top not in modules:
                raise ShellError(
                    f"top module '{top}' not found in {path}",
                    "INPUT",
                    "TOP_NOT_FOUND",
                )
        self.top = top
        self.source = path
        self.source_kind = "yosys_json" if suffix == ".json" else "verilog"
        self.synthesized = suffix == ".json"
        self.checkpoint()
        return OperationResult("read_netlist", top, f"loaded {path}")

    def _pdk_root(self) -> Path | None:
        """The PDK root a ``<pdk>/<library>`` profile resolves from: the session's
        config's [design] pdk_root, else $PDK_ROOT or ~/.ciel."""
        baseline = self.baseline_config
        return baseline.pdk_root if baseline is not None else None

    def use_lib_cells(self, name: str) -> OperationResult:
        profile = get_profile(name, pdk_root=self._pdk_root())
        self.profile = profile
        if self.top is not None:
            self.scan_checked = False
            self.checkpoint()
        return OperationResult(
            "use_lib_cells",
            self.top or "",
            f"using technology profile {profile.name}",
        )

    def add_clock(
        self, port: str, *, off_state: int = 0, mhz: float | None = None
    ) -> None:
        if off_state not in (0, 1):
            raise ShellError(
                f"add_clock: off_state must be 0 or 1, got {off_state}",
                "CONFIG",
                "INVALID_VALUE",
            )
        self.declared_clocks = [cs for cs in self.declared_clocks if cs.port != port]
        self.declared_clocks.append(ClockSpec(port=port, off_state=off_state))
        if mhz is not None:
            key = "clocks.functional_mhz"
            given = with_clock_speed(self.options.get(key, ""), port, mhz)
            self.set_options({key: given})
        if self.top is not None:
            self.checkpoint()

    def set_autombist_manifest(self, path: Path) -> None:
        self.autombist_manifest = path
        if self.top is not None:
            self.checkpoint()

    def set_scan_nonscan(
        self,
        cells: tuple[str, ...],
        holds: tuple[tuple[str, int], ...],
        *,
        scan_test_access: bool = False,
    ) -> None:
        """Keep the flops `cells` names out of scan, held by `holds`; or, with
        `scan_test_access`, record that the test instruments' flops are scan flops
        on purpose."""
        self.scan_nonscan_cells = cells
        self.scan_holds = holds
        self.scan_test_access = scan_test_access
        if self.top is not None:
            self.checkpoint()

    def report_clocks(self) -> list[dict[str, object]]:
        return [
            {"port": cs.port, "off_state": cs.off_state} for cs in self.declared_clocks
        ]

    def add_blackbox(self, instance: str) -> None:
        instance = instance.strip()
        if not instance:
            raise ShellError(
                "add_blackbox: instance name must not be empty",
                "CONFIG",
                "INVALID_VALUE",
            )
        if instance not in self.declared_blackbox:
            self.declared_blackbox.append(instance)
        if self.top is not None:
            self.checkpoint()

    def report_blackbox(self) -> list[str]:
        return list(self.declared_blackbox)

    def set_testmode(self, mode: str) -> None:
        normalized = mode.strip().lower()
        if normalized not in {"functional", "intest", "extest"}:
            raise ShellError(
                "set_testmode: mode must be functional, intest, or extest, "
                f"got {mode!r}",
                "CONFIG",
                "INVALID_VALUE",
            )
        self.test_mode = normalized
        if self.top is not None:
            self.checkpoint()

    def report_testmode(self) -> str:
        return self.test_mode

    def check_cells(self, *, allow: list[str] | None = None) -> dict[str, object]:
        """Audit the configured netlist against the selected PDK cell map.

        Report-only (like report_clocks): never aborts the session. Returns a
        dict with the total cell count, uncovered (would-be-blackboxed) cell
        types, memory/macro-like types, and an ``ok`` flag.
        """
        if self.top is None or self.source is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if self.source_kind != "yosys_json":
            raise precondition(
                "check_cells needs a synthesized Yosys JSON netlist; run synth first",
                "SYNTH_REQUIRED",
            )
        if self.profile is None:
            raise precondition("run use_lib_cells first", "PROFILE_REQUIRED")

        from faultflow.reporter.cell_audit import cell_report

        return cell_report(
            self.source, self.profile.cell_map, self.top, list(allow or [])
        )

    # ---------------------------------------------------------------------- #
    # Test-point insertion (Path A — add_tp / reject_tp)
    # ---------------------------------------------------------------------- #

    def _design_output(self) -> Path:
        if self.top is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        return self.output_root / self.top

    def add_tp(
        self,
        *,
        metric: str | None = None,
        threshold: int | None = None,
        max_points: int | None = None,
    ) -> dict[str, object]:
        """Insert test points via OT, run new campaign, return comparison dict."""
        if self.top is None or self.source is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if not self.synthesized:
            raise precondition("run synth first", "SYNTH_REQUIRED")

        comparison, tp_netlist = self.service.add_test_points(
            self.materialize_config(active_version=False),
            self.source,
            metric=metric,
            threshold=threshold,
            max_points=max_points,
        )
        # The netlist with the points becomes the active version: the next add_tp
        # builds on it, reject_tp goes back to the one before.
        self.source = tp_netlist
        self.checkpoint()
        return comparison

    def reject_tp(self) -> str:
        """Revert to the previous TP iteration (or baseline)."""
        message, netlist = self.service.reject_test_points(self._design_output())
        self.source = netlist
        self.checkpoint()
        return message

    @staticmethod
    def _default_config(top: str, netlist: Path, cell_lib: Path) -> FaultflowConfig:
        return FaultflowConfig(
            path=Path("<shell>"),
            top=top,
            netlist=netlist,
            cell_lib=cell_lib,
            liberty=None,
            verilog_models=None,
            yosys_ver="",
            fault_model=FaultModelConfig(),
            simulation=SimulationConfig(),
            atpg=AtpgConfig(),
            report=ReportConfig(output=Path("coverage.rpt")),
            scan=ScanConfig(run_techmap=False),
        )

    def materialize_config(self, *, active_version: bool = True) -> FaultflowConfig:
        """The design's config. With `active_version` (the default) a test-point
        iteration's workspace when its netlist is the active one; else the design's
        own workspace, where the baseline campaign and the version stack are."""
        if self.top is None or self.source is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if self.profile is None:
            raise precondition("run use_lib_cells first", "PROFILE_REQUIRED")
        if self.baseline_config is not None:
            cfg = replace(
                self.baseline_config,
                top=self.top,
                netlist=self.source,
                cell_lib=self.profile.cell_map,
                liberty=self.profile.liberty,
                verilog_models=self.profile.verilog_models,
                liberty_files=self.profile.liberty_files,
                extra_libraries=self.profile.extra_libraries,
                output_root=self.output_root,
                clocks=tuple(self.declared_clocks),
                blackbox_instances=tuple(self.declared_blackbox),
                test_mode=self.test_mode,
                autombist_manifest=self.autombist_manifest,
            )
        else:
            cfg = replace(
                self._default_config(self.top, self.source, self.profile.cell_map),
                liberty=self.profile.liberty,
                verilog_models=self.profile.verilog_models,
                liberty_files=self.profile.liberty_files,
                extra_libraries=self.profile.extra_libraries,
                output_root=self.output_root,
                clocks=tuple(self.declared_clocks),
                blackbox_instances=tuple(self.declared_blackbox),
                test_mode=self.test_mode,
                autombist_manifest=self.autombist_manifest,
            )
        for key, value in self.options.items():
            if key == "atpg.max_rounds":
                cfg = replace(cfg, atpg=replace(cfg.atpg, max_rounds=int(value)))
            elif key == "atpg.sat_timeout_seconds":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, sat_timeout_seconds=int(value)),
                )
            elif key == "atpg.workers":
                cfg = replace(cfg, atpg=replace(cfg.atpg, workers=int(value)))
            elif key == "atpg.random_vectors":
                cfg = replace(cfg, atpg=replace(cfg.atpg, random_vectors=int(value)))
            elif key == "atpg.random_stop_coverage":
                cfg = replace(
                    cfg, atpg=replace(cfg.atpg, random_stop_coverage=float(value))
                )
            elif key == "atpg.sat_conflict_limit":
                cfg = replace(
                    cfg, atpg=replace(cfg.atpg, sat_conflict_limit=int(value))
                )
            elif key == "simulation.sim_threads":
                cfg = replace(
                    cfg,
                    simulation=replace(cfg.simulation, sim_threads=int(value)),
                )
            elif key == "atpg.easy_fault_reserve":
                cfg = replace(
                    cfg, atpg=replace(cfg.atpg, easy_fault_reserve=int(value))
                )
            elif key == "atpg.sat_timeout_schedule":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, sat_timeout_schedule=value),
                )
            elif key == "atpg.sat_conflict_schedule":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, sat_conflict_schedule=value),
                )
            elif key == "atpg.sat_ceiling_seconds":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, sat_ceiling_seconds=int(value)),
                )
            elif key == "atpg.preflight":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, preflight=parse_bool_value(value, key)),
                )
            elif key == "atpg.incremental_sat":
                cfg = replace(
                    cfg,
                    atpg=replace(
                        cfg.atpg, incremental_sat=parse_bool_value(value, key)
                    ),
                )
            elif key == "fault_model.collapsing":
                cfg = replace(
                    cfg,
                    fault_model=replace(
                        cfg.fault_model, collapsing=parse_bool_value(value, key)
                    ),
                )
            elif key == "fault_model.include_reset_faults":
                cfg = replace(
                    cfg,
                    fault_model=replace(
                        cfg.fault_model,
                        include_reset_faults=parse_bool_value(value, key),
                    ),
                )
            elif key == "fault_model.include_clock_faults":
                cfg = replace(
                    cfg,
                    fault_model=replace(
                        cfg.fault_model,
                        include_clock_faults=parse_bool_value(value, key),
                    ),
                )
            elif key == "report.threshold":
                cfg = replace(cfg, report=replace(cfg.report, threshold=float(value)))
            elif key == "simulation.engine":
                if value not in {"two_valued", "x"}:
                    raise ShellError(
                        "engine must be two_valued or x", "CONFIG", "INVALID_VALUE"
                    )
                cfg = replace(cfg, simulation=replace(cfg.simulation, engine=value))
            elif key == "fault_model.possible_credit":
                credit = float(value)
                if not 0.0 <= credit <= 100.0:
                    raise ShellError(
                        "possible_credit must be a percent, 0 to 100",
                        "CONFIG",
                        "INVALID_VALUE",
                    )
                cfg = replace(
                    cfg, fault_model=replace(cfg.fault_model, possible_credit=credit)
                )
            elif key == "simulation.unsupported_cells":
                if value not in {"fail", "blackbox"}:
                    raise ShellError(
                        "unsupported_cells must be fail or blackbox",
                        "CONFIG",
                        "INVALID_VALUE",
                    )
                cfg = replace(
                    cfg,
                    simulation=replace(cfg.simulation, unsupported_cells=value),
                )
            elif key == "atpg.compaction":
                cfg = replace(cfg, atpg=replace(cfg.atpg, compaction=value))
            elif key == "atpg.pack_orders":
                cfg = replace(cfg, atpg=replace(cfg.atpg, pack_orders=int(value)))
            elif key == "atpg.order_by_cone_size":
                cfg = replace(
                    cfg,
                    atpg=replace(
                        cfg.atpg, order_by_cone_size=parse_bool_value(value, key)
                    ),
                )
            elif key == "atpg.cone_restrict":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, cone_restrict=parse_bool_value(value, key)),
                )
            elif key == "atpg.fault_drop_sat":
                cfg = replace(
                    cfg,
                    atpg=replace(cfg.atpg, fault_drop_sat=parse_bool_value(value, key)),
                )
            elif key == "atpg.preflight_tech":
                cfg = replace(cfg, atpg=replace(cfg.atpg, preflight_tech=value))
            elif key == "report.output":
                cfg = replace(cfg, report=replace(cfg.report, output=Path(value)))
            elif key == "simulation.verify":
                cfg = replace(
                    cfg,
                    simulation=replace(
                        cfg.simulation, verify=parse_bool_value(value, key)
                    ),
                )
            elif key == "simulation.verify_use_power_pins":
                cfg = replace(
                    cfg,
                    simulation=replace(
                        cfg.simulation,
                        verify_use_power_pins=parse_bool_value(value, key),
                    ),
                )
        cfg = replace(
            cfg,
            atpg=replace(
                cfg.atpg,
                sat_conflict_schedule=_sat_conflict_schedule(
                    cfg.atpg.sat_conflict_schedule, self.options
                ),
            ),
        )
        if self.scan_nonscan_cells or self.scan_holds or self.scan_test_access:
            cfg = replace(
                cfg,
                scan=replace(
                    cfg.scan,
                    nonscan_cells=self.scan_nonscan_cells,
                    hold=self.scan_holds,
                    scan_test_access=self.scan_test_access,
                ),
            )
        cfg = with_options(cfg, self._flow_options())
        if active_version:
            from faultflow.testpoint.versions import active_version as tp_version

            # A test-point iteration's netlist is the active one (add_tp): its
            # campaign is in its own workspace, which every command then uses.
            version = tp_version(self._design_output(), self.source)
            if version is not None:
                cfg = replace(cfg, output_root=Path(version.output_root))
        return cfg

    def synthesize(self) -> OperationResult:
        cfg = self.materialize_config()
        result = self.service.synthesize(cfg)
        self.synthesized = True
        self.scan_inserted = False
        self.scan_checked = False
        # Switch the active design to the synthesized Yosys JSON so subsequent
        # commands (check_cells, add_scan, run_atpg, write_netlist, ...) operate
        # on it directly -- the user does not have to locate the output path.
        netlist_json = result.artifacts.get("netlist_json")
        if netlist_json is not None:
            self.source = Path(netlist_json)
            self.source_kind = "yosys_json"
        self.checkpoint()
        self._refresh_report()
        return result

    def load_json(self, path: Path, top: str) -> OperationResult:
        """Load an already-synthesized Yosys JSON netlist directly (no synth).

        Thin JSON-only wrapper over read_netlist: rejects Verilog with a clear
        message so the two entry points stay distinct. Mainly for resuming from a
        previously synthesized netlist -- after ``synth`` the synthesized JSON is
        loaded automatically.
        """
        if path.suffix.lower() != ".json":
            raise ShellError(
                "load_json expects a Yosys JSON netlist; "
                "use read_netlist for Verilog",
                "INPUT",
                "UNSUPPORTED_EXTENSION",
            )
        return self.read_netlist(path, top)

    def wrap(
        self,
        *,
        clock: str | None = None,
        exclude: tuple[str, ...] = (),
        intest_pin: str = "wbr_intest",
        extest_pin: str = "wbr_extest",
        output: Path | None = None,
        control: str = "pins",
    ) -> OperationResult:
        """Put the IEEE 1500 wrapper on the boundary ports of the current netlist
        (faultflow.wrap.block): three sky130 cells per port bit, two mode pins --
        or with ``control`` "wsp", an IEEE 1500 WSP (faultflow.wrap.wsp).

        Saves the wrapped JSON next to the source (or to ``output`` if given),
        then updates the session to point at the wrapped file so subsequent
        add_scan / run_atpg commands operate on the wrapped netlist.
        """
        if self.top is None or self.source is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if self.source_kind != "yosys_json":
            raise precondition(
                "wrap needs a synthesized Yosys JSON; run synth first",
                "SYNTH_REQUIRED",
            )
        import json as _json

        from faultflow.wrap.block import WrapOptions, wrap_block
        from faultflow.wrap.errors import WrapError

        src = _json.loads(self.source.read_text(encoding="utf-8"))
        cell_map = _json.loads(
            self.materialize_config().cell_lib.read_text(encoding="utf-8")
        )
        options = WrapOptions(
            clock or "", intest_pin, extest_pin, exclude, control=control
        )
        try:
            result = wrap_block(src, self.top, cell_map, options)
        except WrapError as exc:
            raise ShellError(str(exc), "CONFIG", "WRAP_FAILED") from exc
        inputs = sum(cell.side == "input" for cell in result.cells)
        mode = (
            "an IEEE 1500 WSP"
            if control == "wsp"
            else f"mode pins {intest_pin}/{extest_pin}"
        )
        summary = (
            f"wrapped {len(result.cells)} port bits ({inputs} inputs, "
            f"{len(result.cells) - inputs} outputs) in IEEE 1500 boundary cells, "
            f"{mode}, clock {result.clock}"
        )
        return self._adopt_wrapped(result.netlist, output, summary)

    def _adopt_wrapped(
        self, netlist: dict[str, Any], output: Path | None, summary: str
    ) -> OperationResult:
        """Save a wrapped netlist (beside the source unless ``output``) and make it
        the session's design, scan insertion to do again."""
        assert self.top is not None and self.source is not None
        if output is None:
            output = self.source.parent / f"{self.top}_wrapped.json"
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(netlist, indent=2) + "\n", encoding="utf-8")
        self.source = output
        self.source_kind = "yosys_json"
        self.scan_inserted = False
        self.scan_checked = False
        self.scan_campaign_stale = False
        self.checkpoint()
        return OperationResult(
            "wrap",
            self.top,
            f"{summary} -> {output}",
            artifacts={"wrapped_netlist": output},
        )

    def add_scan(self, **options: object) -> OperationResult:
        if not self.synthesized:
            raise precondition("run synth first", "SYNTH_REQUIRED")
        cfg = self.materialize_config()
        result = self.service.insert_scan(cfg, **options)
        if bool(options.get("dry_run", False)):
            return result
        self.scan_inserted = True
        self.scan_checked = False
        if hasattr(self.service, "has_campaign"):
            self.scan_campaign_stale = bool(self.service.has_campaign(cfg, "scan"))
        self.checkpoint()
        self._refresh_report()
        return result

    def check_scan(self, **options: object) -> OperationResult:
        if not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        try:
            result = self.service.check_scan(self.materialize_config(), **options)
        except Exception as exc:
            self._refresh_report()
            raise ShellError(str(exc), "RUNNER", "SCAN_CHECK_FAILED") from exc
        self.scan_checked = True
        self.checkpoint()
        self._refresh_report()
        return result

    def run_atpg(
        self,
        *,
        scan: bool = False,
        transition_model: str | None = None,
        **options: object,
    ) -> OperationResult:
        if self.top is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if not self.synthesized:
            raise precondition("run synth first", "SYNTH_REQUIRED")
        if scan and not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        if scan and not self.scan_checked:
            raise precondition("run check_scan first", "SCAN_CHECK_REQUIRED")
        if scan and self.scan_campaign_stale:
            raise precondition(
                "scan campaign belongs to a previous scan configuration; "
                "run clean before ATPG. This also clears any combinational "
                "campaign; rerun run_atpg -sa if comparison is needed.",
                "CAMPAIGN_STALE",
            )
        if scan and not self._scan_check_is_fresh():
            self.scan_checked = False
            raise precondition(
                "scan check does not match the current scanned netlist",
                "SCAN_CHECK_STALE",
            )
        cfg = self.materialize_config()
        if bool(options.pop("bypass", False)):
            cfg = replace(cfg, scan_bypass=True)
        stuck_at = bool(options.pop("stuck_at", False))
        if stuck_at and transition_model is not None:
            # -sa -tf broadside: one pattern set for both, launched on capture.
            cfg = replace(
                cfg,
                fault_model=replace(cfg.fault_model, model=BOTH_MODELS, launch="loc"),
            )
        elif stuck_at:
            # -sa: stuck-at even when the config's fault_model.model is transition.
            cfg = replace(cfg, fault_model=replace(cfg.fault_model, model="stuck_at"))
        elif transition_model is not None:
            if cfg.fault_model.collapsing:
                raise unsupported(
                    "fault collapsing is not supported for transition ATPG; "
                    "set fault_model.collapsing false",
                    "TRANSITION_COLLAPSING",
                )
            # broadside == launch-on-capture (combinational two-pattern); los ==
            # launch-on-shift (scan-only, enforced by the runner).
            launch = "los" if transition_model == "los" else "loc"
            cfg = replace(
                cfg,
                fault_model=replace(cfg.fault_model, model="transition", launch=launch),
            )
        if bool(options.pop("serial_ref", False)):
            return self.service.serial_reference(cfg, scan=scan)
        result = self.service.run_atpg(cfg, scan=scan, **options)
        self._refresh_report()
        return result

    def run_jtag(self, **options: Any) -> OperationResult:
        """ff.py jtag: grade the scan campaign's faults with a JTAG
        network-integrity program (faultflow.jtag.command)."""
        if self.top is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        from faultflow.jtag.command import run_jtag

        cfg = self.materialize_config()
        try:
            outcome = run_jtag(cfg, **options)
        except RuntimeError as exc:
            raise ShellError(str(exc), "RUNNER", "JTAG_FAILED") from exc
        self._refresh_report()
        return OperationResult(
            operation="jtag",
            top=cfg.top,
            message=outcome.message(cfg.top),
            metrics={
                "graded": outcome.graded,
                "detected": outcome.detected,
                "reset_path_ungraded": outcome.reset_path,
                "periods": outcome.periods,
            },
        )

    def run_wsp(self, **options: Any) -> OperationResult:
        """ff.py wsp: grade the faults the scan test left to the IEEE 1500 WSP
        with its integrity program (faultflow.wrap.wsp_grade)."""
        if self.top is None:
            raise precondition("run read_netlist first", "NO_DESIGN")
        if not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        from faultflow.wrap.wsp_grade import run_wsp

        cfg = self.materialize_config()
        try:
            outcome = run_wsp(cfg, **options)
        except RuntimeError as exc:
            raise ShellError(str(exc), "RUNNER", "WSP_FAILED") from exc
        self._refresh_report()
        return OperationResult(
            operation="wsp",
            top=cfg.top,
            message=outcome.message(cfg.top),
            metrics={
                "graded": outcome.graded,
                "detected": outcome.detected,
                "init_dependent": outcome.init_dependent,
                "cycles": outcome.cycles,
            },
        )

    def status(self, *, scan: bool = False, bypass: bool = False) -> OperationResult:
        cfg = replace(self.materialize_config(), scan_bypass=bypass)
        return self.service.status(cfg, scan=scan)

    def report(self) -> OperationResult:
        return self.service.write_report(self.materialize_config())

    def clean(self) -> OperationResult:
        result = self.service.clean_campaigns(self.materialize_config())
        self.scan_campaign_stale = False
        self.checkpoint()
        self._refresh_report()
        return result

    def write_netlist(
        self,
        *,
        scan: bool = False,
        techmap: bool = False,
        verify: bool = False,
        output: Path | None = None,
    ) -> OperationResult:
        if verify and not (scan and techmap):
            raise precondition(
                "write_netlist -verify requires -scan -techmap",
                "VERIFY_REQUIRES_TECHMAP",
            )
        if scan and not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        if (
            scan
            and techmap
            and (self.profile is None or not self.profile.supports_physical_scan)
        ):
            raise unsupported(
                "selected PDK has no physical scan-cell binding",
                "PHYSICAL_SCAN_BINDING",
            )
        return self.service.write_netlist(
            self.materialize_config(),
            scan=scan,
            techmap=techmap,
            verify=verify,
            output=output,
        )

    def write_patterns(
        self,
        *,
        patterns: Path,
        output: Path,
        overlap: bool = True,
        split: bool = False,
        chain_test: bool = True,
        overwrite: bool = False,
        append: bool = False,
    ) -> OperationResult:
        if not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        return self.service.write_patterns(
            self.materialize_config(),
            patterns,
            output,
            overlap=overlap,
            split=split,
            chain_test=chain_test,
            overwrite=overwrite,
            append=append,
        )

    def scan_compress(self, options: Mapping[str, str]) -> OperationResult:
        """Put the decompressor around the checked scan design, with `options`
        ([compression]'s) and the ones set before."""
        return self._compose(self.service.scan_compress, "compression", options)

    def scan_compact(self, options: Mapping[str, str]) -> OperationResult:
        """Put the compactor behind the checked scan design ([compaction])."""
        return self._compose(self.service.scan_compact, "compaction", options)

    def _compose(
        self,
        insert: Callable[[FaultflowConfig], OperationResult],
        section: str,
        options: Mapping[str, str],
    ) -> OperationResult:
        if not self.scan_checked:
            raise precondition("run check_scan first", "SCAN_CHECK_REQUIRED")
        before = dict(self.options)
        self.set_options({f"{section}.enabled": "true", **options})
        try:
            return insert(self.materialize_config())
        except Exception:
            self.options = before
            self.checkpoint()
            raise

    def look(self, command: str, args: argparse.Namespace) -> OperationResult:
        try:
            return self.service.look(self.materialize_config(), command, args)
        except NetlistLookupError as exc:
            raise ShellError(str(exc), "INPUT", "NOT_FOUND") from exc

    def write_testbench(self, args: argparse.Namespace) -> OperationResult:
        if not self.scan_inserted:
            raise precondition("run add_scan first", "SCAN_REQUIRED")
        return self.service.write_testbench(self.materialize_config(), args)

    def patterns(self, command: str, args: argparse.Namespace) -> OperationResult:
        if self.scan_campaign_stale:
            raise precondition(
                "the campaign belongs to an older scan configuration", "CAMPAIGN_STALE"
            )
        try:
            result = self.service.patterns(self.materialize_config(), command, args)
        except (NetlistLookupError, WaveError, PatternError) as exc:
            raise ShellError(str(exc), "INPUT", "NOT_FOUND") from exc
        if command == "commit-patterns":
            self._refresh_report()
        return result

    def diagnosis(self, command: str, args: argparse.Namespace) -> OperationResult:
        try:
            return self.service.diagnosis(self.materialize_config(), command, args)
        except (NetlistLookupError, WaveError, DiagnosisError) as exc:
            raise ShellError(str(exc), "INPUT", "NOT_FOUND") from exc

    def wave(self, command: str, args: argparse.Namespace) -> OperationResult:
        try:
            return self.service.wave(self.materialize_config(), command, args)
        except (NetlistLookupError, WaveError) as exc:
            raise ShellError(str(exc), "INPUT", "NOT_FOUND") from exc

    def shell_coverage(self, patterns: Path, output: Path | None) -> OperationResult:
        return self.service.shell_coverage(self.materialize_config(), patterns, output)

    def rule_check(self, *, strict: bool, advisory: bool) -> OperationResult:
        result = self.service.rule_check(self.materialize_config(), strict=strict)
        if not result.passed and not advisory:
            raise ShellError(result.message, "RULE_CHECK", "VIOLATIONS")
        return result

    def write_cnf(self, *, site: str, fault_type: str, output: Path) -> OperationResult:
        return self.service.write_cnf(
            self.materialize_config(), site, fault_type, output
        )

    def set_option(self, key: str, value: str) -> OperationResult:
        allowed = {
            "atpg.easy_fault_reserve",
            "atpg.incremental_sat",
            "atpg.max_rounds",
            "atpg.preflight",
            "atpg.random_stop_coverage",
            "atpg.random_vectors",
            "atpg.sat_ceiling_seconds",
            "atpg.sat_conflict_limit",
            "atpg.sat_conflict_schedule",
            "atpg.sat_timeout_seconds",
            "atpg.sat_timeout_schedule",
            "atpg.workers",
            "fault_model.collapsing",
            "fault_model.include_reset_faults",
            "fault_model.include_clock_faults",
            "fault_model.possible_credit",
            "report.threshold",
            "simulation.engine",
            "simulation.sim_threads",
            "simulation.unsupported_cells",
            # Deliberately NOT here, even though config.ofs has them:
            #   fault_model.model / fault_model.launch -- controlled by
            #     `run_atpg -tf broadside|los` instead; a second path via
            #     set_option would duplicate/conflict with that mechanism.
            #   atpg.tool -- validated but inert (nothing branches on it besides
            #     fingerprint recording); exposing it here would imply a control
            #     that does not exist.
            #   atpg.mode, simulation.verify_tool -- each has exactly one
            #     currently-valid value, so there is no real choice to make.
            #   atpg.output -- a rarely-produced internal fallback path, not a
            #     normal ATPG deliverable; minimal practical effect if set.
            "atpg.compaction",
            "atpg.pack_orders",
            "atpg.order_by_cone_size",
            "atpg.cone_restrict",
            "atpg.fault_drop_sat",
            "atpg.preflight_tech",
            "report.output",
            "simulation.verify",
            "simulation.verify_use_power_pins",
        }
        section = key.partition(".")[0]
        if section in OPTION_SECTIONS and (
            section != "clocks" or key in CLOCK_SPEED_KEYS
        ):
            return self.set_options({key: value})
        if key not in allowed:
            raise ShellError(f"unsupported option: {key}", "CONFIG", "INVALID_OPTION")
        if key == "simulation.sim_threads":
            try:
                if int(value) < 0:
                    raise ValueError
            except ValueError:
                raise ShellError(
                    "simulation.sim_threads must be a non-negative integer (0 = auto)",
                    "CONFIG",
                    "INVALID_VALUE",
                )
        if key in {
            "atpg.max_rounds",
            "atpg.sat_ceiling_seconds",
            "atpg.sat_conflict_limit",
            "atpg.sat_timeout_seconds",
            "atpg.workers",
            "atpg.pack_orders",
        }:
            try:
                if int(value) < 1:
                    raise ValueError
            except ValueError:
                raise ShellError(
                    f"{key} must be a positive integer", "CONFIG", "INVALID_VALUE"
                )
        if key == "atpg.easy_fault_reserve":
            try:
                if int(value) < 0:
                    raise ValueError
            except ValueError:
                raise ShellError(
                    "atpg.easy_fault_reserve must be a non-negative integer",
                    "CONFIG",
                    "INVALID_VALUE",
                )
        if key == "atpg.random_vectors":
            try:
                if int(value) < 0:
                    raise ValueError
            except ValueError:
                raise ShellError(
                    "atpg.random_vectors must be a non-negative integer "
                    "(0 = no random phase)",
                    "CONFIG",
                    "INVALID_VALUE",
                )
        if key == "atpg.random_stop_coverage":
            try:
                if not 0.0 <= float(value) <= 100.0:
                    raise ValueError
            except ValueError:
                raise ShellError(
                    "atpg.random_stop_coverage must be a percent in [0, 100] "
                    "(0 = grade the full random budget)",
                    "CONFIG",
                    "INVALID_VALUE",
                )
        if key == "atpg.sat_timeout_schedule":
            try:
                parse_timeout_schedule(value, 1)
            except ConfigError as exc:
                raise ShellError(str(exc), "CONFIG", "INVALID_VALUE")
        if key == "atpg.sat_conflict_schedule":
            try:
                parse_conflict_schedule(value)
            except ConfigError as exc:
                raise ShellError(str(exc), "CONFIG", "INVALID_VALUE")
        if key == "atpg.sat_conflict_schedule" or key in {
            f"atpg.{wall_key}" for wall_key in WALL_CLOCK_SAT_KEYS
        }:
            # A wall-clock key beside a conflict schedule fails here, not at run.
            _sat_conflict_schedule("", {**self.options, key: value})
        if key in {
            "atpg.incremental_sat",
            "atpg.preflight",
            "fault_model.collapsing",
            "fault_model.include_reset_faults",
            "fault_model.include_clock_faults",
            "atpg.order_by_cone_size",
            "atpg.cone_restrict",
            "atpg.fault_drop_sat",
            "simulation.verify",
            "simulation.verify_use_power_pins",
        }:
            try:
                parse_bool_value(value, key)
            except ConfigError as exc:
                raise ShellError(str(exc), "CONFIG", "INVALID_VALUE")
        if key == "atpg.compaction":
            if value not in {"none", "reverse", "dynamic"}:
                raise ShellError(
                    "atpg.compaction must be 'none', 'reverse', or 'dynamic'",
                    "CONFIG",
                    "INVALID_VALUE",
                )
        self.options[key] = value
        if self.top is not None:
            self.checkpoint()
        return OperationResult("set_option", self.top or "", f"{key}={value}")

    def set_options(self, options: Mapping[str, str]) -> OperationResult:
        """Set options of the sections config.with_options reads, checked together."""
        try:
            with_options(self._options_base(), {**self._flow_options(), **options})
        except ConfigError as exc:
            raise ShellError(str(exc), "CONFIG", "INVALID_VALUE") from exc
        self.options.update(options)
        self._use_tools()
        if self.top is not None:
            self.checkpoint()
        return OperationResult("set_option", self.top or "", describe_options(options))

    def _flow_options(self) -> dict[str, str]:
        return {
            key: value
            for key, value in self.options.items()
            if key.partition(".")[0] in OPTION_SECTIONS
        }

    def _options_base(self) -> FaultflowConfig:
        """A config to check options on before a design is loaded."""
        if self.baseline_config is not None:
            return self.baseline_config
        return self._default_config("", Path(), SKY130_CELL_LIB)

    def unset_option(self, key: str) -> OperationResult:
        self.options.pop(key, None)
        self._use_tools()
        if self.top is not None:
            self.checkpoint()
        return OperationResult("unset_option", self.top or "", key)

    def save_session(self) -> OperationResult:
        path, digest = self.checkpoint()
        return OperationResult(
            "save_session",
            self.top or "",
            f"session saved: {path}",
            artifacts={"session": path},
            metrics={"sha256": digest},
        )

    def load_session(self, top: str, *, resume: bool = False) -> OperationResult:
        if self.top is not None:
            raise precondition("reset the current design first", "NO_DESIGN")
        path = self.output_root / top / ".faultflow" / "session.json"
        if not path.exists():
            raise ShellError(
                f"session not found: {path}",
                "PRECONDITION",
                "CAMPAIGN_MISSING",
            )
        data = json.loads(path.read_text(encoding="utf-8"))
        source = Path(str(data["source"]))
        if not source.exists():
            raise ShellError(f"netlist not found: {source}", "INPUT", "FILE_NOT_FOUND")
        profile = get_profile(str(data["profile"]), pdk_root=self._pdk_root())
        self.top = top
        self.source = source
        self.source_kind = str(data["source_kind"])
        self.profile = profile
        self.synthesized = (
            bool(data["synthesized"]) if resume else self.source_kind == "yosys_json"
        )
        self.scan_inserted = bool(data["scan_inserted"]) if resume else False
        self.scan_checked = bool(data["scan_checked"]) if resume else False
        self.scan_campaign_stale = (
            bool(data.get("scan_campaign_stale", False)) if resume else False
        )
        self.options = dict(data.get("options", ()))
        self._use_tools()
        self.declared_clocks = [
            ClockSpec(port=str(row[0]), off_state=int(row[1]))
            for row in data.get("declared_clocks", [])
        ]
        self.declared_blackbox = [
            str(name) for name in data.get("declared_blackbox", [])
        ]
        self.test_mode = str(data.get("test_mode", "functional"))
        manifest = data.get("autombist_manifest")
        self.autombist_manifest = Path(str(manifest)) if manifest else None
        self.scan_nonscan_cells = tuple(
            str(glob) for glob in data.get("scan_nonscan_cells", [])
        )
        self.scan_holds = tuple(
            (str(row[0]), int(row[1])) for row in data.get("scan_holds", [])
        )
        self.scan_test_access = bool(data.get("scan_test_access", False))
        if resume and self.scan_inserted:
            cfg = self.materialize_config()
            if not cfg.scan_manifest_path.exists():
                self.scan_inserted = False
                self.scan_checked = False
            elif self.scan_checked and not self._scan_check_is_fresh():
                self.scan_checked = False
        return OperationResult(
            "resume" if resume else "load_session",
            top,
            f"session {'resumed' if resume else 'loaded'}: {top}",
        )

    def _refresh_report(self) -> None:
        if (
            self.top is not None
            and self.profile is not None
            and hasattr(self.service, "write_report")
        ):
            self.service.write_report(self.materialize_config())

    def _scan_check_is_fresh(self) -> bool:
        try:
            cfg = self.materialize_config()
            manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
            latest = manifest.get("latest_check")
            generic = Path(str(manifest["generic_json"]))
            if not isinstance(latest, dict) or latest.get("status") != "PASS":
                return False
            digest = hashlib.sha256(generic.read_bytes()).hexdigest()
            return latest.get("generic_json_hash") == digest
        except (OSError, KeyError, TypeError, json.JSONDecodeError):
            return False

    def reset(self) -> None:
        self.top = None
        self.source = None
        self.source_kind = None
        self.profile = None
        self.synthesized = False
        self.scan_inserted = False
        self.scan_checked = False
        self.scan_campaign_stale = False
        self.options.clear()
        self._use_tools()
        self.declared_clocks.clear()
        self.declared_blackbox.clear()
        self.test_mode = "functional"
        self.autombist_manifest = None
        self.scan_nonscan_cells = ()
        self.scan_holds = ()
        self.scan_test_access = False
