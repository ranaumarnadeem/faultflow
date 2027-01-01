from __future__ import annotations

import argparse
from enum import Enum
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable

from faultflow.config import FaultflowConfig
from faultflow.db import (
    campaign_type_of,
    connect,
    latest_campaign_id,
    summary,
)
from faultflow.external_tools import configured, need_tool, set_tool_paths
from faultflow.netlist.show import look
from faultflow.diagnosis.command import run as run_diagnosis
from faultflow.patterns.command import run as run_patterns
from faultflow.project.profiles import profile_for_config
from faultflow.reporter.unified import write_unified_report
from faultflow.runner import Runner
from faultflow.scan import run_scan_techmap, write_scan_techmap
from faultflow.scan.cell_map import resolve_scan_cell_map
from faultflow.scan.techmap import scan_techmap_config
from faultflow.scan.yosys import _quote
from faultflow.wave.command import run as wave
from faultflow.service.models import (
    AtpgResult,
    CampaignStatusResult,
    CleanResult,
    InitializationResult,
    NetlistWriteResult,
    OperationResult,
    ReportResult,
    RuleCheckResult,
    ScanCheckResult,
    ScanInsertionResult,
    Scalar,
    SynthesisResult,
)
from faultflow.yosys import run_yosys

log = logging.getLogger(__name__)


def _needs_for_netlist(cfg: FaultflowConfig, what: str) -> None:
    """Yosys, if the design is still Verilog: asked for before any work is done."""
    if cfg.netlist.suffix in {".v", ".sv"} and cfg.netlist.exists():
        need_tool("yosys", what)


class ArtifactPolicy(str, Enum):
    LEGACY_CLI = "legacy_cli"
    WORKSPACE_ONLY = "workspace_only"


class FlowService:
    def __init__(
        self,
        artifact_policy: ArtifactPolicy = ArtifactPolicy.LEGACY_CLI,
        runner_factory: Callable[[FaultflowConfig], Any] = Runner,
    ) -> None:
        self.artifact_policy = artifact_policy
        self._runner_factory = runner_factory

    def _runner(self, cfg: FaultflowConfig) -> Any:
        return self._runner_factory(cfg)

    def scan_generic_json_path(self, cfg: FaultflowConfig) -> Path:
        if self.artifact_policy is ArtifactPolicy.WORKSPACE_ONLY:
            return cfg.intermediate_dir / f"{cfg.top}_scan.json"
        return cfg.scan_json_path

    def clean_campaigns(self, cfg: FaultflowConfig) -> CleanResult:
        removed = 0
        for suffix in ("", "-wal", "-shm", "-journal"):
            path = Path(f"{cfg.db_path}{suffix}")
            if path.exists():
                path.unlink()
                removed += 1
        return CleanResult(
            operation="clean",
            top=cfg.top,
            message=(
                f"removed {removed} campaign database file(s)"
                if removed
                else "nothing to clean"
            ),
            removed=removed,
        )

    def has_campaign(self, cfg: FaultflowConfig, campaign_type: str) -> bool:
        """Return True only when an existing campaign has a DIFFERENT manifest hash.

        A matching manifest hash means the same scan configuration is already in the
        DB and ATPG can resume it — that is NOT stale.  An absent DB or absent
        campaign is also not stale (fresh start).
        """
        if not cfg.db_path.exists():
            return False
        with connect(cfg.db_path) as conn:
            campaign_id = latest_campaign_id(conn, campaign_type)
            if campaign_id is None:
                return False
        # There is an existing campaign — compare its manifest hash against the
        # current scan manifest so we only block on a genuinely different config.
        try:
            manifest_path = cfg.scan_manifest_path
            if not manifest_path.exists():
                return True  # No manifest yet — can't confirm a match; treat as stale
            current_hash = json.loads(manifest_path.read_text()).get(
                "generic_json_hash", ""
            )
        except Exception:
            return True  # Unreadable manifest → err on the side of caution
        with connect(cfg.db_path) as conn:
            row = conn.execute(
                "SELECT manifest_hash FROM campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
        stored_hash = (row[0] or "") if row else ""
        return stored_hash != current_hash

    def initialize(self, cfg: FaultflowConfig) -> InitializationResult:
        message = str(self._runner(cfg).init())
        return InitializationResult("init", cfg.top, message)

    def synthesize(self, cfg: FaultflowConfig) -> SynthesisResult:
        if cfg.netlist.suffix == ".json":
            runner = self._runner(cfg)
            path = runner.find_netlist()
            log.info("synth  already synthesized: %s", path)
            return SynthesisResult(
                "synth",
                cfg.top,
                f"netlist already synthesized: {path}",
                artifacts={"netlist_json": path},
                synthesized=False,
                reason="already_synthesized",
            )
        _needs_for_netlist(cfg, "synthesis")
        path = self._runner(cfg).synth()
        return SynthesisResult(
            "synth",
            cfg.top,
            f"synthesis complete top={cfg.top} json={path}",
            artifacts={"netlist_json": path},
        )

    def insert_scan(
        self, cfg: FaultflowConfig, **options: object
    ) -> ScanInsertionResult:
        log.info("scan   start  top=%s", cfg.top)
        kwargs = dict(options)
        if self.artifact_policy is ArtifactPolicy.WORKSPACE_ONLY:
            kwargs["run_techmap"] = False
            kwargs["generic_json_path"] = self.scan_generic_json_path(cfg)
            kwargs["scan_report_path"] = cfg.intermediate_dir / "scan.rpt"
        techmap = kwargs.get("run_techmap")
        if techmap is None:
            techmap = cfg.scan.run_techmap
        if techmap and not kwargs.get("dry_run"):
            need_tool("yosys", "scan techmap")
        _needs_for_netlist(cfg, "scan insertion")
        message = str(self._runner(cfg).scan(**kwargs))
        return ScanInsertionResult("scan", cfg.top, message)

    def scan_status(self, cfg: FaultflowConfig) -> CampaignStatusResult:
        message = str(self._runner(cfg).scan_status())
        return CampaignStatusResult(
            "scan-status", cfg.top, message, campaign_state="available"
        )

    def check_scan(self, cfg: FaultflowConfig, **options: object) -> ScanCheckResult:
        log.info("check  start  top=%s", cfg.top)
        message = str(self._runner(cfg).scan_check(**options))
        return ScanCheckResult("scan-check", cfg.top, message)

    def rule_check(
        self, cfg: FaultflowConfig, *, strict: bool = False
    ) -> RuleCheckResult:
        log.info("rule_check  start  top=%s", cfg.top)
        from faultflow.rule_check.report import format_text

        report = self._runner(cfg).rule_check(strict=strict)
        txt = cfg.output_dir / "rule_check.rpt"
        message = format_text(report, strict=strict).rstrip("\n") + f"\nreport: {txt}"
        return RuleCheckResult(
            "rule_check",
            cfg.top,
            message,
            artifacts={"rule_check": txt},
            passed=report.passed(strict=strict),
            error_count=len(report.errors),
            warning_count=len(report.warnings),
        )

    def regenerate_scan_techmap(self, cfg: FaultflowConfig) -> OperationResult:
        need_tool("yosys", "scan techmap")
        log.info("techmap  start  top=%s", cfg.top)
        message = str(self._runner(cfg).scan_techmap())
        return OperationResult("scan-techmap", cfg.top, message)

    def scan_compress(self, cfg: FaultflowConfig) -> OperationResult:
        need_tool("yosys", "scan compression")
        log.info("compress start  top=%s", cfg.top)
        message = str(self._runner(cfg).scan_compress())
        return OperationResult("scan-compress", cfg.top, message)

    def scan_compact(self, cfg: FaultflowConfig) -> OperationResult:
        need_tool("yosys", "scan compaction")
        log.info("compact  start  top=%s", cfg.top)
        message = str(self._runner(cfg).scan_compact())
        return OperationResult("scan-compact", cfg.top, message)

    def write_patterns(
        self,
        cfg: FaultflowConfig,
        patterns: Path,
        output: Path,
        *,
        overlap: bool = True,
        split: bool = False,
        chain_test: bool = True,
        overwrite: bool = False,
        append: bool = False,
    ) -> OperationResult:
        log.info("patterns start  top=%s", cfg.top)
        runner = self._runner(cfg)
        message = str(
            runner.write_patterns(
                patterns,
                output,
                overlap=overlap,
                split=split,
                chain_test=chain_test,
                overwrite=overwrite,
                append=append,
            )
        )
        return OperationResult("write-patterns", cfg.top, message)

    def look(
        self, cfg: FaultflowConfig, command: str, args: argparse.Namespace
    ) -> OperationResult:
        """A command that looks around the design (faultflow.netlist.show)."""
        return OperationResult(command, cfg.top, look(cfg, command, args))

    def write_testbench(
        self, cfg: FaultflowConfig, args: argparse.Namespace
    ) -> OperationResult:
        message = self._runner(cfg).write_testbench(
            args.patterns,
            args.output,
            numbers=args.pattern,
            overlap=not args.no_overlap,
            chain_test=not args.no_chain_test,
            overwrite=args.overwrite,
            append=args.append,
        )
        return OperationResult("write-testbench", cfg.top, str(message))

    def patterns(
        self, cfg: FaultflowConfig, command: str, args: argparse.Namespace
    ) -> OperationResult:
        """A command that adds to a finished scan campaign (faultflow.patterns)."""
        return OperationResult(command, cfg.top, run_patterns(cfg, command, args))

    def diagnosis(
        self, cfg: FaultflowConfig, command: str, args: argparse.Namespace
    ) -> OperationResult:
        """diagnose or write-fail-log (faultflow.diagnosis.command)."""
        return OperationResult(command, cfg.top, run_diagnosis(cfg, command, args))

    def wave(
        self, cfg: FaultflowConfig, command: str, args: argparse.Namespace
    ) -> OperationResult:
        """write-vcd or view-wave (faultflow.wave.command)."""
        return OperationResult(command, cfg.top, wave(cfg, command, args))

    def shell_coverage(
        self, cfg: FaultflowConfig, patterns: Path, output: Path | None = None
    ) -> OperationResult:
        log.info("shell   start  top=%s", cfg.top)
        message = str(self._runner(cfg).shell_coverage(patterns, output))
        return OperationResult("shell-coverage", cfg.top, message)

    def write_cnf(
        self, cfg: FaultflowConfig, site: str, fault_type: str, output: Path
    ) -> OperationResult:
        log.info("cnf    start  top=%s", cfg.top)
        message = str(self._runner(cfg).write_cnf(site, fault_type, output))
        return OperationResult("write-cnf", cfg.top, message)

    def wrap(self, cfg: FaultflowConfig, *, dry_run: bool = False) -> OperationResult:
        if not dry_run:
            need_tool("yosys", "wrapper insertion")
        log.info("wrap   start  top=%s", cfg.top)
        message = str(self._runner(cfg).wrap(dry_run=dry_run))
        return OperationResult("wrap", cfg.top, message)

    def run_atpg(self, cfg: FaultflowConfig, **options: object) -> AtpgResult:
        _needs_for_netlist(cfg, "synthesis")
        verify = options.get("verify")
        if verify is None:
            verify = cfg.simulation.verify
        # The gate is combinational and two-valued, and skips blackboxes (Runner.sim).
        if (
            verify
            and not options.get("scan")
            and cfg.simulation.engine != "x"
            and not cfg.blackbox_instances
        ):
            for tool in ("iverilog", "vvp"):
                need_tool(tool, "verification")
        log.info("sim    start  top=%s", cfg.top)
        message = str(self._runner(cfg).sim(**options))
        scan = bool(options.get("scan", False))
        # Metrics look up the campaign the run wrote: EXTEST's is its own
        # (scan_extest), beside the block's scan campaign.
        return AtpgResult(
            "run_atpg",
            cfg.top,
            message,
            metrics=self._campaign_metrics(
                cfg, campaign_type_of(scan, str(cfg.test_mode), cfg.scan_bypass)
            ),
        )

    def add_test_points(
        self,
        cfg: FaultflowConfig,
        source: Path,
        *,
        metric: str | None = None,
        threshold: int | None = None,
        max_points: int | None = None,
    ) -> tuple[dict[str, object], Path]:
        """Put OpenTestability's test points into the current version of the design
        (`source`, a synthesized JSON, before the first iteration; then the last
        iteration's netlist, so iterations build on each other) and run ATPG on the
        result: the comparison with the baseline campaign, and the netlist with the
        points. `cfg` is the design's own workspace, where the baseline campaign is;
        each iteration runs in a workspace of its own (``tp/iter<N>``), since its
        netlist is another design to the campaign fingerprint."""
        from faultflow.shell.errors import precondition

        tp_cfg = cfg.testpoint

        # Ensure baseline campaign exists.
        from faultflow.db import connect, init_schema, latest_campaign_id

        if not cfg.db_path.exists():
            raise precondition(
                "run sim first to establish a baseline campaign",
                "NO_BASELINE_CAMPAIGN",
            )
        with connect(cfg.db_path) as conn:
            baseline_campaign = latest_campaign_id(conn, "comb")
        if baseline_campaign is None:
            raise precondition(
                "no combinational campaign found; run sim first",
                "NO_BASELINE_CAMPAIGN",
            )

        opentest = need_tool("opentest", "add_tp")

        from faultflow.testpoint.versions import TestpointVersionStack, stack_path

        stack = TestpointVersionStack.load_or_create(stack_path(cfg.output_dir))
        if stack.current is None:
            stack.push(source, baseline_campaign, label="baseline")
        current = stack.current
        assert current is not None
        insert_into = Path(current.netlist_path)

        # The iteration's own directory: its netlist and its workspace. A rejected
        # iteration's files stay on disk (reject_tp), so take the next unused name.
        index = len(stack.all())
        while (stack_path(cfg.output_dir).parent / f"iter{index}").exists():
            index += 1
        tp_dir = stack_path(cfg.output_dir).parent / f"iter{index}"
        tp_dir.mkdir(parents=True)
        tp_netlist = tp_dir / f"{cfg.top}_tp.json"

        from faultflow.testpoint.opentest_driver import insert_test_points

        _lib = str(cfg.cell_lib.name).lower()
        _tech = "osu035" if ("osu035" in _lib or "osu" in _lib) else "sky130"

        try:
            result = insert_test_points(
                opentest,
                insert_into,
                tp_netlist,
                metric=metric or tp_cfg.metric,
                threshold=threshold if threshold is not None else tp_cfg.threshold,
                max_points=(
                    max_points if max_points is not None else tp_cfg.max_points
                ),
                tech=_tech,
            )
        except BaseException:
            # No iteration came of it: leave no directory for one.
            import shutil

            shutil.rmtree(tp_dir, ignore_errors=True)
            raise

        # Run ATPG on TPI netlist.
        import dataclasses

        tp_sim_cfg = dataclasses.replace(cfg, netlist=tp_netlist, output_root=tp_dir)
        self.initialize(tp_sim_cfg)
        self.run_atpg(tp_sim_cfg)

        with connect(tp_sim_cfg.db_path) as conn:
            tp_campaign = latest_campaign_id(conn, "comb")
        if tp_campaign is None:
            raise RuntimeError("TPI ATPG produced no campaign")

        stack.push(
            tp_netlist,
            tp_campaign,
            label=f"tp_iter{len(stack.all())}",
            output_root=tp_dir,
        )

        # Build comparison: always against the baseline (iteration 0), in the
        # design's own workspace.
        from faultflow.testpoint.compare import (
            build_comparison,
            compute_rescued,
            load_summary,
        )

        baseline = stack.baseline
        assert baseline is not None
        with connect(cfg.db_path) as conn:
            init_schema(conn)
            baseline_sum = load_summary(conn, baseline.campaign_id)
        with connect(tp_sim_cfg.db_path) as conn:
            init_schema(conn)
            tp_sum = load_summary(conn, tp_campaign)
            conn.execute("ATTACH DATABASE ? AS base", (str(cfg.db_path),))
            try:
                rescued = compute_rescued(
                    conn, baseline.campaign_id, tp_campaign, baseline_schema="base"
                )
            finally:
                conn.execute("DETACH DATABASE base")

        comparison = build_comparison(
            baseline_sum,
            tp_sum,
            rescued,
            tp_report={
                "total": result.total_count,
                "obs": result.obs_count,
                "ctrl": result.ctrl_count,
            },
        )
        return comparison, tp_netlist

    def reject_test_points(self, output_dir: Path) -> tuple[str, Path]:
        """Drop the last add_test_points: what happened, and the netlist before it."""
        from faultflow.shell.errors import ShellError
        from faultflow.testpoint.versions import TestpointVersionStack, stack_path

        stack = TestpointVersionStack.load_or_create(stack_path(output_dir))
        if len(stack.all()) <= 1:
            raise ShellError(
                "no test-point iteration to reject (already at baseline)",
                "TP",
                "NO_TP_TO_REJECT",
            )
        popped = stack.pop()
        previous = stack.all()[-1]
        return (
            f"rejected {popped.label}; restored to {previous.label}",
            Path(previous.netlist_path),
        )

    def serial_reference(
        self, cfg: FaultflowConfig, *, scan: bool = False
    ) -> OperationResult:
        # The campaign the run wrote, as run_atpg and status find it (EXTEST and
        # bypass have their own).
        campaign_type = campaign_type_of(scan, str(cfg.test_mode), cfg.scan_bypass)
        if not cfg.db_path.exists():
            raise RuntimeError("run normal ATPG/sim first")
        metrics = self._campaign_metrics(cfg, campaign_type)
        if metrics.get("campaign_state") != "available":
            raise RuntimeError("run normal ATPG/sim first")
        reports_dir = cfg.workspace_dir / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        path = reports_dir / "serial_ref_compare.json"
        payload = {
            "top": cfg.top,
            "campaign_type": campaign_type,
            "campaign_id": metrics.get("campaign_id"),
            "status": "not_run",
            "note": (
                "Serial reference command is isolated from production coverage. "
                "Detailed serial-vs-packed mismatch enumeration is a reference "
                "diagnostic and does not update campaign state."
            ),
            "production_metrics": dict(metrics),
        }
        path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        return OperationResult(
            "serial_ref",
            cfg.top,
            f"serial reference report written: {path}",
            artifacts={"serial_ref": path},
            metrics=metrics,
        )

    def status(self, cfg: FaultflowConfig, scan: bool = False) -> CampaignStatusResult:
        message = str(self._runner(cfg).status(scan=scan))
        state = "not_run" if "coverage=n/a" in message else "available"
        legacy = cfg.output_dir / "faultflow.sqlite"
        warnings = (
            (f"legacy database ignored: {legacy}",)
            if legacy.exists() and not cfg.db_path.exists()
            else ()
        )
        return CampaignStatusResult(
            "status",
            cfg.top,
            message,
            metrics={
                "scan": scan,
                **self._campaign_metrics(
                    cfg, campaign_type_of(scan, str(cfg.test_mode), cfg.scan_bypass)
                ),
            },
            warnings=warnings,
            campaign_state=state,
        )

    def _campaign_metrics(
        self, cfg: FaultflowConfig, campaign_type: str
    ) -> dict[str, Scalar]:
        if not cfg.db_path.exists():
            return {"campaign_state": "not_run"}
        with connect(cfg.db_path) as conn:
            campaign_id = latest_campaign_id(conn, campaign_type)
            if campaign_id is None:
                return {"campaign_state": "not_run"}
            data = summary(
                conn,
                campaign_id=campaign_id,
                possible_credit=cfg.fault_model.possible_credit,
            )
            row = conn.execute(
                """
                SELECT vector_count, atpg_terminal_reason, atpg_rounds,
                       atpg_sat, atpg_unsat, atpg_timeout, atpg_unknown,
                       atpg_generation_seconds, fault_simulation_seconds
                FROM runs WHERE campaign_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (campaign_id,),
            ).fetchone()
            run = dict(row) if row is not None else {}
        return {
            "campaign_state": "available",
            "campaign_id": campaign_id,
            "campaign_type": campaign_type,
            "terminal_reason": run.get("atpg_terminal_reason") or "n/a",
            "structural_eligible": data["structural_eligible"],
            "effective_denominator": data["denominator"],
            "detected": data["detected"],
            # The X engine's possibly detected faults (credited in both
            # percentages); none two-valued.
            "possible": data.get("possible", 0),
            "redundant": data.get("redundant", 0),
            "protocol_unresolved": data.get("protocol_unresolved", 0),
            "compression_unresolved": data.get("compression_unresolved", 0),
            "compaction_unresolved": data.get("compaction_unresolved", 0),
            "blackbox_unresolved": data.get("blackbox_unresolved", 0),
            "hold_unresolved": data.get("hold_unresolved", 0),
            "fault_coverage_percent": data["fault_coverage_percent"],
            "test_coverage_percent": data["test_coverage_percent"],
            "vectors": run.get("vector_count", 0),
            "rounds": run.get("atpg_rounds", 0),
            "sat": run.get("atpg_sat", 0),
            "unsat": run.get("atpg_unsat", 0),
            "timeout": run.get("atpg_timeout", 0),
            "unknown": run.get("atpg_unknown", 0),
            "atpg_seconds": run.get("atpg_generation_seconds", 0.0),
            "simulation_seconds": run.get("fault_simulation_seconds", 0.0),
        }

    def run_project(
        self,
        project_path: Path,
        *,
        max_rounds: int | None = None,
        target_coverage: float | None = None,
        clean: bool = False,
        export_patterns: Path | None = None,
        bypass: bool = False,
    ) -> OperationResult:
        """Build the SoC of a faultflow_project_v2 project, run each block's INTEST
        and the SoC's EXTEST (its patterns exported to `export_patterns` when
        given; with `bypass`, through the bypass of the SoC's own scan
        compression), then aggregate the chip number; then grade the TAP
        soc.test_access puts into it, and add its faults."""
        from faultflow.config import load_config
        from faultflow.jtag.command import run_jtag
        from faultflow.project.manifest import load_soc_project
        from faultflow.project.soc_flow import (
            project_output,
            run_soc_project,
            soc_chip_coverage,
        )
        from faultflow.reporter.soc import write_soc_report

        project = load_soc_project(project_path)
        base = load_config(project.base_config, project.soc.top)
        set_tool_paths(configured(base))
        need_tool("yosys", "SoC assembly")
        log.info("project start  name=%s blocks=%d", project.name, len(project.blocks))
        out_dir = project_output(project)
        scopes = run_soc_project(
            project,
            base,
            run_atpg=self.run_atpg,
            check_scan=self.check_scan,
            compress=self.scan_compress,
            compact=self.scan_compact,
            out=out_dir,
            max_rounds=max_rounds,
            target_coverage=target_coverage,
            clean=clean,
            soc_patterns=export_patterns,
            bypass=bypass,
        )
        chip = soc_chip_coverage(project, scopes)
        json_path, txt_path = write_soc_report(chip, out_dir)
        tap = ""
        if project.soc.test_access is not None:
            if scopes.soc.fault_model.model == "stuck_at":
                # The report above stands should the TAP's grade fail.
                log.info("tap start  name=%s", project.name)
                graded = run_jtag(scopes.soc)
                log.info("tap done  %s", graded.message(scopes.soc.top))
                chip = soc_chip_coverage(project, scopes)
                json_path, txt_path = write_soc_report(chip, out_dir)
            else:
                tap = " tap=not_graded(its program tests stuck-at faults)"
        if chip.combined is not None:
            denominator, detected = chip.combined
            tap = f" with_tap={100.0 * detected / denominator:.3f}%"
        log.info(
            "project done  name=%s chip_coverage=%s",
            project.name,
            (
                "n/a"
                if chip.chip_coverage_percent is None
                else f"{chip.chip_coverage_percent:.3f}%"
            ),
        )
        cov = (
            "n/a"
            if chip.chip_coverage_percent is None
            else f"{chip.chip_coverage_percent:.3f}%"
        )
        return OperationResult(
            "run_project",
            project.name,
            (
                f"project complete name={project.name} scopes={len(chip.scopes)} "
                f"chip_denominator={chip.chip_denominator} "
                f"chip_detected={chip.chip_detected} chip_coverage={cov}{tap} "
                f"report={txt_path} json={json_path}"
            ),
            artifacts={"soc_report": txt_path, "soc_json": json_path},
        )

    def retarget_project(
        self, project_path: Path, block: str, out: Path
    ) -> OperationResult:
        """Block `block`'s INTEST patterns, from the project's run, as the SoC
        takes them: written to `out` as exported scan patterns."""
        from faultflow.config import load_config
        from faultflow.project.manifest import load_soc_project
        from faultflow.project.soc_flow import project_output, retarget_block

        project = load_soc_project(project_path)
        count = retarget_block(
            project,
            load_config(project.base_config, project.soc.top),
            project_output(project),
            block,
            out,
        )
        return OperationResult(
            "retarget_project",
            project.name,
            f"retargeted {count} INTEST pattern(s) of block {block} onto "
            f"{project.soc.top} -> {out}",
            artifacts={"patterns": out},
        )

    def write_project_patterns(
        self,
        project_path: Path,
        patterns: Path,
        output: Path,
        *,
        overlap: bool = True,
        overwrite: bool = False,
    ) -> OperationResult:
        """The SoC's scan patterns (its EXTEST's, or a block's retargeted onto it)
        as STIL, the cycles a tester applies to the composed SoC
        (write_patterns)."""
        from faultflow.config import load_config
        from faultflow.project.manifest import load_soc_project
        from faultflow.project.soc_flow import project_output, soc_scope

        project = load_soc_project(project_path)
        cfg = soc_scope(
            project,
            load_config(project.base_config, project.soc.top),
            project_output(project),
        )
        return self.write_patterns(
            cfg, patterns, output, overlap=overlap, overwrite=overwrite
        )

    def write_report(self, cfg: FaultflowConfig) -> ReportResult:
        log.info("report  writing  top=%s ...", cfg.top)
        path = write_unified_report(cfg)
        log.info("report  done  %s", path)
        return ReportResult(
            "report",
            cfg.top,
            f"report written: {path}",
            artifacts={"report": path},
        )

    def _write_json_verilog(
        self, cfg: FaultflowConfig, source: Path, output: Path
    ) -> Path:
        yosys = need_tool("yosys", "write_netlist")
        cfg.ensure_workspace()
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(output.suffix + ".tmp")
        script = cfg.generated_scripts_dir / "write_netlist.ys"
        # A Yosys script, not Tcl: double quotes quote a path, braces don't.
        script.write_text(
            f"read_json {_quote(source)}\nwrite_verilog {_quote(temporary)}\n",
            encoding="utf-8",
        )
        proc = run_yosys([yosys, "-Q", "-s", str(script)])
        (cfg.logs_dir / "yosys_write_netlist.log").write_text(
            proc.stdout, encoding="utf-8"
        )
        if proc.returncode != 0:
            temporary.unlink(missing_ok=True)
            raise RuntimeError(
                f"Yosys netlist write failed; see "
                f"{cfg.logs_dir / 'yosys_write_netlist.log'}"
            )
        os.replace(temporary, output)
        return output

    def write_netlist(
        self,
        cfg: FaultflowConfig,
        *,
        scan: bool = False,
        techmap: bool = False,
        verify: bool = False,
        output: Path | None = None,
    ) -> NetlistWriteResult:
        if verify and not (scan and techmap):
            raise RuntimeError("write_netlist -verify requires -scan -techmap")
        need_tool("yosys", "write_netlist")
        if scan:
            if not cfg.scan_manifest_path.exists():
                raise RuntimeError("scan manifest not found")
            import json

            manifest = json.loads(cfg.scan_manifest_path.read_text(encoding="utf-8"))
            source = Path(str(manifest["generic_json"]))
            if techmap:
                profile = profile_for_config(cfg)
                if not profile.supports_physical_scan:
                    raise RuntimeError(
                        f"{profile.name} has no physical scan-cell binding"
                    )
                destination = output or cfg.output_dir / f"{cfg.top}_scan.v"
                techmap_v = cfg.generated_scripts_dir / "faultflow_scanff_map.v"
                write_scan_techmap(
                    techmap_v, scan_techmap_config(resolve_scan_cell_map(cfg))
                )
                temporary = destination.with_suffix(destination.suffix + ".tmp")
                run_scan_techmap(
                    generic_json=source,
                    techmap_verilog=techmap_v,
                    output_verilog=temporary,
                    top=cfg.top,
                    log_path=cfg.logs_dir / "yosys_scan_write.log",
                    script_path=cfg.generated_scripts_dir / "yosys_scan_write.ys",
                )
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(temporary, destination)
            else:
                destination = output or (cfg.output_dir / f"{cfg.top}_scan_generic.v")
                self._write_json_verilog(cfg, source, destination)
        else:
            source = self._runner(cfg).find_netlist()
            destination = output or cfg.output_dir / f"{cfg.top}.v"
            self._write_json_verilog(cfg, source, destination)

        message = f"netlist written: {destination}"
        artifacts = {"netlist": destination}
        if verify:
            summary = self._runner(cfg).verify_techmapped_netlist(destination)
            message += (
                f" (techmap verify PASS, " f"{summary.get('vector_count', 0)} vectors)"
            )
            mapped_json = summary.get("mapped_json")
            if isinstance(mapped_json, str):
                artifacts["mapped_json"] = Path(mapped_json)
        return NetlistWriteResult(
            "write_netlist",
            cfg.top,
            message,
            artifacts=artifacts,
        )
