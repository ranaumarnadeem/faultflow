from __future__ import annotations

import tkinter
from pathlib import Path
from typing import Any, Callable

from faultflow.external_tools import ToolMissing
from faultflow.command_args import (
    LOOK,
    PATTERNS,
    CELL_DEFECTS,
    DIAGNOSIS,
    WAVES,
    option_values,
    parse_tcl,
    tcl_name,
    true_or_false,
)
from faultflow.shell.errors import ShellError
from faultflow.shell.help_text import (
    COMMAND_HELP,
    render_command_help,
    render_command_matches,
    render_help_overview,
)
from faultflow.shell.logging_setup import log_exception
from faultflow.shell.session import ProjectSession


class TclBridge:
    def __init__(self, session: ProjectSession) -> None:
        self.session = session
        self.interp = tkinter.Tcl()
        self._handlers: dict[str, Callable[[list[str]], Any]] = {
            "read_netlist": self._read_netlist,
            "load_json": self._load_json,
            "use_lib_cells": self._use_lib_cells,
            "synth": self._synth,
            "add_scan": self._add_scan,
            "check_scan": self._check_scan,
            "run_atpg": self._run_atpg,
            "run_jtag": self._run_jtag,
            "run_wsp": self._run_wsp,
            "status": self._status,
            "report": self._report,
            "write_netlist": self._write_netlist,
            "write_patterns": self._write_patterns,
            "write_testbench": self._write_testbench,
            "write_cnf": self._write_cnf,
            "set_option": self._set_option,
            "unset_option": self._unset_option,
            "show_config": self._show_config,
            "save_session": self._save_session,
            "load_session": self._load_session,
            "resume": self._resume,
            "clean": self._clean,
            "reset": self._reset,
            "add_clock": self._add_clock,
            "report_clocks": self._report_clocks,
            "add_blackbox": self._add_blackbox,
            "report_blackbox": self._report_blackbox,
            "add_tp": self._add_tp,
            "reject_tp": self._reject_tp,
            "wrap": self._wrap,
            "autombist_generate": self._autombist_generate,
            "list_memories": self._list_memories,
            "mbist_insert": self._mbist_insert,
            "WORKERS": self._workers,
            "set_testmode": self._set_testmode,
            "report_testmode": self._report_testmode,
            "check_cells": self._check_cells,
            "check_tools": self._check_tools,
            "scan_compress": self._scan_compress,
            "scan_compact": self._scan_compact,
            "shell_coverage": self._shell_coverage,
            "rule_check": self._rule_check,
            **{name.replace("-", "_"): self._look(name) for name in LOOK},
            **{name.replace("-", "_"): self._wave(name) for name in WAVES},
            **{name.replace("-", "_"): self._patterns(name) for name in PATTERNS},
            **{name.replace("-", "_"): self._diagnosis(name) for name in DIAGNOSIS},
            **{tcl_name(name): self._cell_defects(name) for name in CELL_DEFECTS},
            "cell_map": self._cell_map,
            "insert_tap": self._insert_tap,
            "project": self._project,
            "project_create": self._project_editor("project-create"),
            "project_add_block": self._project_editor("project-add-block"),
            "project_channels": self._project_editor("project-channels"),
            "project_test_access": self._project_editor("project-test-access"),
            "help": self._help,
            "quit": self._quit,
            "exit": self._quit,
        }
        for name in self._handlers:
            hidden = f"__faultflow_{name}"
            self.interp.createcommand(hidden, self._callback(name))
            self.interp.eval(f"""
proc {name} {{args}} {{
    set envelope [{hidden} {{*}}$args]
    if {{[dict get $envelope status] eq "error"}} {{
        return -code error \
            -errorcode [dict get $envelope errorcode] \
            [dict get $envelope message]
    }}
    return [dict get $envelope result]
}}
""")
        # Seed the $WORKERS Tcl global so scripts can read it with $WORKERS.
        self.interp.globalsetvar("WORKERS", "1")

    @property
    def command_names(self) -> tuple[str, ...]:
        """Registered command names, for shell tab-completion and help globs."""
        return tuple(sorted(self._handlers))

    def _dict(self, values: dict[str, Any]) -> Any:
        args: list[Any] = []
        for key, value in values.items():
            args.extend((key, self._value(value)))
        return self.interp.call("dict", "create", *args)

    def _value(self, value: Any) -> Any:
        if isinstance(value, dict):
            return self._dict(value)
        if isinstance(value, (list, tuple)):
            return tuple(self._value(item) for item in value)
        if isinstance(value, Path):
            return str(value)
        if value is None:
            return ""
        if isinstance(value, bool):
            return int(value)
        return value

    def _callback(self, name: str) -> Callable[..., Any]:
        def invoke(*args: str) -> Any:
            try:
                result = self._handlers[name](list(args))
                if hasattr(result, "operation"):
                    payload = {
                        "status": "ok",
                        "command": result.operation,
                        "top": result.top,
                        "message": result.message,
                        "artifacts": dict(result.artifacts),
                        "metrics": dict(result.metrics),
                        "warnings": list(result.warnings),
                    }
                    payload.update(dict(result.metrics))
                else:
                    payload = {"status": "ok", "command": name, "message": result}
                return self._dict({"status": "ok", "result": self._dict(payload)})
            except ShellError as exc:
                log_exception(self.session.output_root, self.session.top)
                return self._dict(
                    {
                        "status": "error",
                        "message": str(exc),
                        "errorcode": exc.code,
                    }
                )
            except ToolMissing as exc:
                log_exception(self.session.output_root, self.session.top)
                return self._dict(
                    {
                        "status": "error",
                        "message": str(exc),
                        "errorcode": ("FAULTFLOW", "TOOL", "MISSING", exc.tool),
                    }
                )
            except (ValueError, TypeError) as exc:
                log_exception(self.session.output_root, self.session.top)
                return self._dict(
                    {
                        "status": "error",
                        "message": str(exc),
                        "errorcode": (
                            "FAULTFLOW",
                            "CONFIG",
                            "INVALID_VALUE",
                        ),
                    }
                )
            except Exception as exc:
                log_exception(self.session.output_root, self.session.top)
                return self._dict(
                    {
                        "status": "error",
                        "message": str(exc),
                        "errorcode": ("FAULTFLOW", "INTERNAL", "UNEXPECTED"),
                    }
                )
            except KeyboardInterrupt:
                log_exception(self.session.output_root, self.session.top)
                return self._dict(
                    {
                        "status": "error",
                        "message": "KeyboardInterrupt",
                        "errorcode": ("FAULTFLOW", "INTERNAL", "INTERRUPTED"),
                    }
                )

        return invoke

    def eval(self, script: str) -> Any:
        return self.interp.eval(script)

    def decode_result(self, value: Any) -> dict[str, object] | None:
        try:
            keys = self.interp.splitlist(self.interp.call("dict", "keys", value))
        except tkinter.TclError:
            return None
        if not {"status", "command", "message"}.issubset(keys):
            return None
        decoded: dict[str, object] = {}
        for key in keys:
            raw = self.interp.call("dict", "get", value, key)
            if key in {"artifacts", "metrics"}:
                decoded[key] = self._decode_nested_dict(raw)
            elif key == "warnings":
                decoded[key] = tuple(self.interp.splitlist(raw))
            else:
                decoded[key] = raw
        return decoded

    def last_error_code(self) -> tuple[str, ...]:
        try:
            value = self.interp.getvar("errorCode")
            return tuple(str(item) for item in self.interp.splitlist(value))
        except tkinter.TclError:
            return ()

    def _decode_nested_dict(self, value: Any) -> dict[str, object]:
        try:
            keys = self.interp.splitlist(self.interp.call("dict", "keys", value))
        except tkinter.TclError:
            return {}
        return {str(key): self.interp.call("dict", "get", value, key) for key in keys}

    def call(self, command: str, *args: str) -> Any:
        if command not in self._handlers:
            raise ShellError(f"unknown command: {command}", "INPUT", "INVALID_OPTION")
        return self._handlers[command](list(args))

    def _read_netlist(self, args: list[str]) -> Any:
        if len(args) != 3 or args[1] != "-top":
            raise ShellError(
                "usage: read_netlist PATH -top MODULE",
                "CONFIG",
                "INVALID_OPTION",
            )
        return self.session.read_netlist(Path(args[0]), args[2])

    def _load_json(self, args: list[str]) -> Any:
        if len(args) != 3 or args[1] != "-top":
            raise ShellError(
                "usage: load_json PATH -top MODULE",
                "CONFIG",
                "INVALID_OPTION",
            )
        return self.session.load_json(Path(args[0]), args[2])

    def _use_lib_cells(self, args: list[str]) -> Any:
        if len(args) != 1:
            raise ShellError("usage: use_lib_cells PROFILE", "CONFIG", "INVALID_OPTION")
        return self.session.use_lib_cells(args[0])

    def _synth(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: synth", "CONFIG", "INVALID_OPTION")
        return self.session.synthesize()

    def _add_scan(self, args: list[str]) -> Any:
        options: dict[str, object] = {}
        index = 0
        while index < len(args):
            key = args[index]
            if key == "-dry_run":
                options["dry_run"] = True
                index += 1
                continue
            mapping = {
                "-chains": "scan_chains",
                "-max_length": "max_chain_length",
                "-SI": "scan_in",
                "-SO": "scan_out",
                "-SE": "scan_enable",
            }
            if key not in mapping or index + 1 >= len(args):
                raise ShellError(
                    f"invalid add_scan option: {key}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
            value: object = args[index + 1]
            if key in {"-chains", "-max_length"}:
                value = int(str(value))
            options[mapping[key]] = value
            index += 2
        if "scan_chains" not in options:
            raise ShellError("add_scan requires -chains N", "CONFIG", "INVALID_OPTION")
        return self.session.add_scan(**options)

    def _run_atpg(self, args: list[str]) -> Any:
        scan = False
        transition_model: str | None = None
        stuck_at = False
        options: dict[str, object] = {}
        index = 0
        while index < len(args):
            key = args[index]
            if key == "-scan":
                scan = True
                index += 1
            elif key == "-serial_ref":
                options["serial_ref"] = True
                index += 1
            elif key == "-bypass":
                options["bypass"] = True
                index += 1
            elif key == "-sa":
                # Stuck-at, whatever fault_model.model the config gives.
                stuck_at = True
                index += 1
            elif key == "-tf":
                if index + 1 >= len(args):
                    raise ShellError(
                        "run_atpg -tf requires a launch style: broadside|los",
                        "CONFIG",
                        "INVALID_OPTION",
                    )
                mode = str(args[index + 1]).lower()
                if mode not in {"broadside", "los"}:
                    raise ShellError(
                        f"invalid transition launch: {mode} (expected broadside|los)",
                        "CONFIG",
                        "INVALID_VALUE",
                    )
                transition_model = mode
                index += 2
            elif key in {"-max", "-target"} and index + 1 < len(args):
                target = "max_rounds" if key == "-max" else "target_coverage"
                raw = args[index + 1]
                options[target] = int(raw) if key == "-max" else float(raw)
                index += 2
            elif key == "-export-patterns" and index + 1 < len(args):
                from pathlib import Path as _Path

                options["export_patterns"] = _Path(args[index + 1])
                index += 2
            else:
                raise ShellError(
                    f"invalid run_atpg option: {key}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
        if options.get("bypass") and not scan:
            raise ShellError("run_atpg -bypass needs -scan", "CONFIG", "INVALID_OPTION")
        if stuck_at and transition_model is not None:
            # One pattern set for both fault models (faultflow.scan.combined).
            if not scan or transition_model != "broadside":
                raise ShellError(
                    "run_atpg takes -sa or -tf, not both, but for one scan pattern "
                    "set for both fault models: -scan -sa -tf broadside",
                    "CONFIG",
                    "INVALID_OPTION",
                )
        if stuck_at:
            options["stuck_at"] = True
        return self.session.run_atpg(
            scan=scan, transition_model=transition_model, **options
        )

    def _run_jtag(self, args: list[str]) -> Any:
        usage = (
            "usage: run_jtag [-program PATH] [-verify] [-force] [-threads N] "
            "[-export PATH]"
        )
        options: dict[str, Any] = {}
        index = 0
        while index < len(args):
            key = args[index]
            if key in ("-verify", "-force"):
                options[key[1:]] = True
                index += 1
            elif key in ("-program", "-export") and index + 1 < len(args):
                name = "program_path" if key == "-program" else "export"
                options[name] = Path(args[index + 1])
                index += 2
            elif key == "-threads" and index + 1 < len(args):
                try:
                    options["sim_threads"] = int(args[index + 1])
                except ValueError:
                    raise ShellError(usage, "CONFIG", "INVALID_OPTION")
                index += 2
            else:
                raise ShellError(usage, "CONFIG", "INVALID_OPTION")
        return self.session.run_jtag(**options)

    def _run_wsp(self, args: list[str]) -> Any:
        usage = "usage: run_wsp [-program PATH] [-force] [-threads N] [-export PATH]"
        options: dict[str, Any] = {}
        index = 0
        while index < len(args):
            key = args[index]
            if key == "-force":
                options["force"] = True
                index += 1
            elif key in ("-program", "-export") and index + 1 < len(args):
                options[key[1:]] = Path(args[index + 1])
                index += 2
            elif key == "-threads" and index + 1 < len(args):
                try:
                    options["sim_threads"] = int(args[index + 1])
                except ValueError:
                    raise ShellError(usage, "CONFIG", "INVALID_OPTION")
                index += 2
            else:
                raise ShellError(usage, "CONFIG", "INVALID_OPTION")
        return self.session.run_wsp(**options)

    def _check_scan(self, args: list[str]) -> Any:
        structural_only = False
        remaining = list(args)
        if "-structural" in remaining:
            structural_only = True
            remaining.remove("-structural")
        if remaining:
            raise ShellError(
                "usage: check_scan [-structural]", "CONFIG", "INVALID_OPTION"
            )
        return self.session.check_scan(structural_only=structural_only)

    def _status(self, args: list[str]) -> Any:
        if args not in ([], ["-scan"], ["-scan", "-bypass"]):
            raise ShellError(
                "usage: status ?-scan ?-bypass??", "CONFIG", "INVALID_OPTION"
            )
        return self.session.status(scan="-scan" in args, bypass="-bypass" in args)

    def _report(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: report", "CONFIG", "INVALID_OPTION")
        return self.session.report()

    def _write_netlist(self, args: list[str]) -> Any:
        scan = False
        techmap = False
        verify = False
        output: Path | None = None
        index = 0
        while index < len(args):
            key = args[index]
            if key == "-scan":
                scan = True
                index += 1
            elif key == "-techmap":
                techmap = True
                index += 1
            elif key == "-notech":
                techmap = False
                index += 1
            elif key == "-verify":
                verify = True
                index += 1
            elif key == "-o" and index + 1 < len(args):
                output = Path(args[index + 1])
                index += 2
            else:
                raise ShellError(
                    f"invalid write_netlist option: {key}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
        return self.session.write_netlist(
            scan=scan, techmap=techmap, verify=verify, output=output
        )

    def _workers(self, args: list[str]) -> Any:
        if not args:
            current = self.session.options.get("atpg.workers", "1")
            return f"WORKERS = {current}"
        if len(args) != 1:
            raise ShellError("usage: WORKERS ?N?", "CONFIG", "INVALID_OPTION")
        n = args[0]
        try:
            if int(n) < 1:
                raise ValueError
        except ValueError:
            raise ShellError(
                "WORKERS must be a positive integer", "CONFIG", "INVALID_VALUE"
            )
        self.session.set_option("atpg.workers", n)
        # _workers runs as a Tcl command callback, invoked from inside the `proc
        # WORKERS` frame -- so setvar would write that proc-LOCAL variable, leaving
        # the global $WORKERS (seeded in __init__) stale. globalsetvar targets the
        # global (::WORKERS) so scripts reading $WORKERS see the update.
        self.interp.globalsetvar("WORKERS", n)
        return f"WORKERS = {n}"

    def _set_option(self, args: list[str]) -> Any:
        if len(args) != 2:
            raise ShellError("usage: set_option KEY VALUE", "CONFIG", "INVALID_OPTION")
        return self.session.set_option(args[0], args[1])

    def _unset_option(self, args: list[str]) -> Any:
        if len(args) != 1:
            raise ShellError("usage: unset_option KEY", "CONFIG", "INVALID_OPTION")
        return self.session.unset_option(args[0])

    def _show_config(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: show_config", "CONFIG", "INVALID_OPTION")
        return {"options": dict(self.session.options)}

    def _save_session(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: save_session", "CONFIG", "INVALID_OPTION")
        return self.session.save_session()

    def _load_session(self, args: list[str]) -> Any:
        if len(args) != 1:
            raise ShellError("usage: load_session TOP", "CONFIG", "INVALID_OPTION")
        return self.session.load_session(args[0])

    def _resume(self, args: list[str]) -> Any:
        if len(args) != 1:
            raise ShellError("usage: resume TOP", "CONFIG", "INVALID_OPTION")
        return self.session.load_session(args[0], resume=True)

    def _clean(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: clean", "CONFIG", "INVALID_OPTION")
        return self.session.clean()

    def _reset(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: reset", "CONFIG", "INVALID_OPTION")
        self.session.reset()
        return "session reset"

    def _add_clock(self, args: list[str]) -> Any:
        if not args:
            raise ShellError(
                "usage: add_clock PORT [-off 0|1] [-mhz N]",
                "CONFIG",
                "INVALID_OPTION",
            )
        port = args[0]
        off_state = 0
        mhz: float | None = None
        idx = 1
        while idx < len(args):
            flag = args[idx]
            if flag == "-off":
                if idx + 1 >= len(args):
                    raise ShellError(
                        "add_clock: -off requires a value", "CONFIG", "INVALID_OPTION"
                    )
                val = args[idx + 1]
                if val not in ("0", "1"):
                    raise ShellError(
                        f"add_clock: -off must be 0 or 1, got {val!r}",
                        "CONFIG",
                        "INVALID_VALUE",
                    )
                off_state = int(val)
                idx += 2
            elif flag == "-mhz" and idx + 1 < len(args):
                mhz = float(args[idx + 1])
                idx += 2
            else:
                raise ShellError(
                    f"add_clock: unknown option {flag!r}", "CONFIG", "INVALID_OPTION"
                )
        self.session.add_clock(port, off_state=off_state, mhz=mhz)
        speed = "" if mhz is None else f" mhz={mhz:g}"
        return f"clock domain: {port} off_state={off_state}{speed}"

    def _report_clocks(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: report_clocks", "CONFIG", "INVALID_OPTION")
        return {"clocks": self.session.report_clocks()}

    def _add_blackbox(self, args: list[str]) -> Any:
        if len(args) != 1:
            raise ShellError("usage: add_blackbox INSTANCE", "CONFIG", "INVALID_OPTION")
        self.session.add_blackbox(args[0])
        return f"blackbox instance: {args[0]}"

    def _report_blackbox(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: report_blackbox", "CONFIG", "INVALID_OPTION")
        return {"blackbox": self.session.report_blackbox()}

    def _add_tp(self, args: list[str]) -> Any:
        kwargs: dict[str, object] = {}
        idx = 0
        while idx < len(args):
            flag = args[idx]
            if flag in ("-m", "--metric"):
                if idx + 1 >= len(args):
                    raise ShellError(
                        f"add_tp: {flag} requires a value",
                        "CONFIG",
                        "INVALID_OPTION",
                    )
                kwargs["metric"] = args[idx + 1]
                idx += 2
            elif flag in ("-t", "--threshold"):
                if idx + 1 >= len(args):
                    raise ShellError(
                        f"add_tp: {flag} requires a value",
                        "CONFIG",
                        "INVALID_OPTION",
                    )
                try:
                    kwargs["threshold"] = int(args[idx + 1])
                except ValueError:
                    raise ShellError(
                        f"add_tp: threshold must be integer, got {args[idx+1]!r}",
                        "CONFIG",
                        "INVALID_VALUE",
                    )
                idx += 2
            elif flag in ("-n", "--max-points"):
                if idx + 1 >= len(args):
                    raise ShellError(
                        f"add_tp: {flag} requires a value",
                        "CONFIG",
                        "INVALID_OPTION",
                    )
                try:
                    kwargs["max_points"] = int(args[idx + 1])
                except ValueError:
                    raise ShellError(
                        f"add_tp: max_points must be integer, got {args[idx+1]!r}",
                        "CONFIG",
                        "INVALID_VALUE",
                    )
                idx += 2
            else:
                raise ShellError(
                    f"add_tp: unknown option {flag!r}", "CONFIG", "INVALID_OPTION"
                )
        comparison = self.session.add_tp(**kwargs)  # type: ignore[arg-type]
        return comparison

    def _reject_tp(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: reject_tp", "CONFIG", "INVALID_OPTION")
        return self.session.reject_tp()

    def _wrap(self, args: list[str]) -> Any:
        """wrap [-clock PORT] [-exclude GLOBS] [-intest PIN] [-extest PIN]
        [-control pins|wsp] [-o PATH]: the IEEE 1500 wrapper."""
        from pathlib import Path as _Path

        names = {
            "-clock": "clock",
            "-intest": "intest_pin",
            "-extest": "extest_pin",
            "-control": "control",
        }
        kwargs: dict[str, object] = {}
        idx = 0
        while idx < len(args):
            flag = args[idx]
            if flag not in names and flag not in ("-o", "-exclude"):
                raise ShellError(
                    f"wrap: unknown option {flag!r}", "CONFIG", "INVALID_OPTION"
                )
            if idx + 1 >= len(args):
                raise ShellError(
                    f"wrap: {flag} needs a value", "CONFIG", "INVALID_OPTION"
                )
            value = args[idx + 1]
            if flag == "-o":
                kwargs["output"] = _Path(value)
            elif flag == "-exclude":
                kwargs["exclude"] = tuple(value.replace(",", " ").split())
            else:
                kwargs[names[flag]] = value
            idx += 2
        return self.session.wrap(**kwargs)  # type: ignore[arg-type]

    def _autombist_generate(self, args: list[str]) -> Any:
        import shlex

        from faultflow.config import ConfigError
        from faultflow.integrations.autombist import (
            generate_libraries,
            run_autombist_generate,
        )

        flag_to_key = {
            "-config": "config",
            "-out": "out",
            "-autombist_cmd": "autombist_cmd",
            "-algo": "algo",
            "-liberty": "liberty",
            "-cell_lib": "cell_lib",
            "-pdk": "pdk",
            "-std_cell_library": "std_cell_library",
            "-extra_libraries": "extra_libraries",
            "-pdk_root": "pdk_root",
        }
        kwargs: dict[str, str] = {}
        test_access = False
        tap_nonscan = False
        scan_tap = False
        idx = 0
        while idx < len(args):
            flag = args[idx]
            if flag == "-test_access":
                test_access = True
                idx += 1
                continue
            if flag == "-tap_nonscan":
                tap_nonscan = True
                idx += 1
                continue
            if flag == "-scan_tap":
                scan_tap = True
                idx += 1
                continue
            if flag not in flag_to_key:
                raise ShellError(
                    f"autombist_generate: unknown option {flag!r}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
            if idx + 1 >= len(args):
                raise ShellError(
                    f"autombist_generate: {flag} requires a value",
                    "CONFIG",
                    "MISSING_ARG",
                )
            kwargs[flag_to_key[flag]] = args[idx + 1]
            idx += 2
        if "algo" in kwargs:
            raise ShellError(
                "autombist_generate: -algo is gone: autoMBIST's spec flow takes each "
                "controller's test from mbist.yml (controllers.<name>.test)",
                "CONFIG",
                "INVALID_OPTION",
            )
        if "std_cell_library" not in kwargs and not (
            "liberty" in kwargs and "cell_lib" in kwargs
        ):
            raise ShellError(
                "autombist_generate: -liberty and -cell_lib are required, or -pdk "
                "and -std_cell_library",
                "CONFIG",
                "MISSING_ARG",
            )
        for required in ("config", "out"):
            if required not in kwargs:
                raise ShellError(
                    f"autombist_generate: -{required} is required",
                    "CONFIG",
                    "MISSING_ARG",
                )
        if tap_nonscan and scan_tap:
            raise ShellError(
                "autombist_generate: -tap_nonscan and -scan_tap contradict: the TAP "
                "and the IJTAG network are non-scan by default",
                "CONFIG",
                "INVALID_OPTION",
            )
        if scan_tap and not test_access:
            raise ShellError(
                "autombist_generate: -scan_tap needs -test_access",
                "CONFIG",
                "INVALID_OPTION",
            )

        cmd = tuple(shlex.split(kwargs.pop("autombist_cmd", "autombist")))
        try:
            libraries = generate_libraries(
                liberty=Path(kwargs["liberty"]) if "liberty" in kwargs else None,
                cell_lib=Path(kwargs["cell_lib"]) if "cell_lib" in kwargs else None,
                pdk=kwargs.get("pdk", ""),
                std_cell_library=kwargs.get("std_cell_library", ""),
                extra_libraries=[
                    n.strip()
                    for n in kwargs.get("extra_libraries", "").split(",")
                    if n.strip()
                ],
                pdk_root=Path(kwargs["pdk_root"]) if "pdk_root" in kwargs else None,
            )
        except ConfigError as exc:
            raise ShellError(
                f"autombist_generate: {exc}", "CONFIG", "MISSING_ARG"
            ) from exc
        result = run_autombist_generate(
            Path(kwargs["config"]),
            Path(kwargs["out"]),
            autombist_cmd=cmd,
            liberty=libraries.synth,
            cell_lib=libraries.cell_lib,
            design=libraries.design,
            test_access=test_access,
            scan_tap=scan_tap,
        )
        self.session.load_json(result.composed_json_path, result.top_module)
        for inst in result.blackbox_instances:
            self.session.add_blackbox(inst)
        for port in result.clock_ports:
            self.session.add_clock(port)
        if result.manifest_path is not None:
            self.session.set_autombist_manifest(result.manifest_path)
        if result.nonscan_cells or result.scan_test_access:
            self.session.set_scan_nonscan(
                result.nonscan_cells,
                result.scan_holds,
                scan_test_access=result.scan_test_access,
            )
        message = (
            f"autombist synthesis: {result.ofs_path} "
            f"(top={result.top_module}, blocks={result.block_count})"
        )
        if result.scan_chains is not None:
            message += (
                f"; clocks {', '.join(result.clock_ports)}: "
                f"add_scan -chains {result.scan_chains}"
            )
        if result.nonscan_cells:
            message += (
                f"; TAP and IJTAG network non-scan "
                f"({len(result.nonscan_cells)} instances), graded by ff.py jtag"
            )
        if result.scan_test_access:
            message += (
                "; warning: -scan_tap makes the TAP and the IJTAG network scan "
                "flops, graded by scan ATPG, though they are test instruments "
                "tested through TCK by ff.py jtag"
            )
        if tap_nonscan:
            message += (
                "; -tap_nonscan is deprecated and does nothing: the TAP and the "
                "IJTAG network are non-scan by default"
            )
        return message

    def _list_memories(self, args: list[str]) -> Any:
        from faultflow.mbist.memories import list_memories

        values: dict[str, str] = {}
        patterns: list[str] = []
        idx = 0
        while idx < len(args):
            flag = args[idx]
            if flag not in ("-top", "-spec", "-pattern"):
                raise ShellError(
                    f"list_memories: unknown option {flag!r}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
            if idx + 1 >= len(args):
                raise ShellError(
                    f"list_memories: {flag} requires a value", "CONFIG", "MISSING_ARG"
                )
            if flag == "-pattern":
                patterns.append(args[idx + 1])
            else:
                values[flag[1:]] = args[idx + 1]
            idx += 2
        for required in ("top", "spec"):
            if required not in values:
                raise ShellError(
                    f"list_memories: -{required} is required", "CONFIG", "MISSING_ARG"
                )
        return list_memories(Path(values["spec"]), values["top"], patterns or None)

    def _mbist_insert(self, args: list[str]) -> Any:
        from faultflow.mbist.insert import insert_command

        flags = {"-top": "top", "-spec": "spec", "-out": "out", "-config": "config"}
        values: dict[str, str] = {}
        tap_nonscan = "-tap_nonscan" in args
        scan_tap = "-scan_tap" in args
        args = [a for a in args if a not in ("-tap_nonscan", "-scan_tap")]
        if tap_nonscan and scan_tap:
            raise ShellError(
                "mbist_insert: -tap_nonscan and -scan_tap contradict: the TAP and "
                "the IJTAG network are non-scan by default",
                "CONFIG",
                "INVALID_OPTION",
            )
        for idx in range(0, len(args), 2):
            flag = args[idx]
            if flag not in flags:
                raise ShellError(
                    f"mbist_insert: unknown option {flag!r}", "CONFIG", "INVALID_OPTION"
                )
            if idx + 1 >= len(args):
                raise ShellError(
                    f"mbist_insert: {flag} requires a value", "CONFIG", "MISSING_ARG"
                )
            values[flags[flag]] = args[idx + 1]
        for required in ("top", "spec"):
            if required not in values:
                raise ShellError(
                    f"mbist_insert: -{required} is required", "CONFIG", "MISSING_ARG"
                )
        message = insert_command(
            Path(values["spec"]),
            values["top"],
            Path(values["out"]) if "out" in values else None,
            Path(values["config"]) if "config" in values else None,
            scan_tap=scan_tap,
        )
        if tap_nonscan:
            message += (
                "\n-tap_nonscan is deprecated and does nothing: the TAP and the "
                "IJTAG network are non-scan by default"
            )
        return message

    def _set_testmode(self, args: list[str]) -> Any:
        if len(args) != 1:
            raise ShellError(
                "usage: set_testmode functional|intest|extest",
                "CONFIG",
                "INVALID_OPTION",
            )
        self.session.set_testmode(args[0])
        return f"test mode: {self.session.report_testmode()}"

    def _report_testmode(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: report_testmode", "CONFIG", "INVALID_OPTION")
        return {"test_mode": self.session.report_testmode()}

    def _check_tools(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: check_tools", "CONFIG", "INVALID_OPTION")
        return self.session.check_tools()

    def _check_cells(self, args: list[str]) -> Any:
        allow: list[str] = []
        idx = 0
        while idx < len(args):
            flag = args[idx]
            if flag == "-allow":
                if idx + 1 >= len(args):
                    raise ShellError(
                        "check_cells: -allow requires a PATTERN",
                        "CONFIG",
                        "INVALID_OPTION",
                    )
                allow.append(args[idx + 1])
                idx += 2
            else:
                raise ShellError(
                    f"check_cells: unknown option {flag!r}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
        return self.session.check_cells(allow=allow)

    def _scan_compress(self, args: list[str]) -> Any:
        options = option_values("scan-compress", parse_tcl("scan-compress", args))
        return self.session.scan_compress(options)

    def _scan_compact(self, args: list[str]) -> Any:
        options = option_values("scan-compact", parse_tcl("scan-compact", args))
        return self.session.scan_compact(options)

    def _shell_coverage(self, args: list[str]) -> Any:
        flags = parse_tcl("shell-coverage", args)
        return self.session.shell_coverage(flags.patterns, flags.output)

    def _rule_check(self, args: list[str]) -> Any:
        flags = parse_tcl("rule-check", args)
        return self.session.rule_check(strict=flags.strict, advisory=flags.advisory)

    def _cell_map(self, args: list[str]) -> Any:
        from faultflow.pdk.command import cell_map_command

        flags = parse_tcl("cell-map", args)
        return cell_map_command(flags.liberty, flags.out, report=flags.report)

    def _insert_tap(self, args: list[str]) -> Any:
        from faultflow.mbist.tap import insert_tap

        return insert_tap(parse_tcl("insert-tap", args))

    def _project(self, args: list[str]) -> Any:
        action = args[0] if args and not args[0].startswith("-") else "run"
        flags = parse_tcl("project", args[1:] if args[:1] == [action] else args)
        service = self.session.service
        if action == "run":
            return service.run_project(
                flags.project,
                max_rounds=flags.max,
                target_coverage=flags.target,
                clean=flags.clean,
                export_patterns=flags.export_patterns,
            )
        if action == "retarget" and flags.block and flags.out:
            return service.retarget_project(flags.project, flags.block, flags.out)
        if action == "write_patterns" and flags.patterns and flags.out:
            return service.write_project_patterns(
                flags.project,
                flags.patterns,
                flags.out,
                overlap=not flags.no_overlap,
                overwrite=flags.overwrite,
            )
        raise ShellError(
            "usage: project ?run? | project retarget -block NAME -out PATH | "
            "project write_patterns -patterns PATH -out PATH, each with -project PATH",
            "CONFIG",
            "INVALID_OPTION",
        )

    def _look(self, command: str) -> Callable[[list[str]], Any]:
        def run(args: list[str]) -> Any:
            return self.session.look(command, parse_tcl(command, args))

        return run

    def _patterns(self, command: str) -> Callable[[list[str]], Any]:
        def run(args: list[str]) -> Any:
            return self.session.patterns(command, parse_tcl(command, args))

        return run

    def _diagnosis(self, command: str) -> Callable[[list[str]], Any]:
        def run(args: list[str]) -> Any:
            return self.session.diagnosis(command, parse_tcl(command, args))

        return run

    def _cell_defects(self, command: str) -> Callable[[list[str]], Any]:
        def run(args: list[str]) -> Any:
            return self.session.cell_defects(command, parse_tcl(command, args))

        return run

    def _write_testbench(self, args: list[str]) -> Any:
        return self.session.write_testbench(parse_tcl("write-testbench", args))

    def _wave(self, command: str) -> Callable[[list[str]], Any]:
        def run(args: list[str]) -> Any:
            return self.session.wave(command, parse_tcl(command, args))

        return run

    def _project_editor(self, command: str) -> Callable[[list[str]], Any]:
        def edit(args: list[str]) -> str:
            from faultflow.project.edit import edit_project

            return edit_project(command, parse_tcl(command, args))

        return edit

    def _help(self, args: list[str]) -> Any:
        if len(args) > 1:
            raise ShellError("usage: help ?COMMAND?", "CONFIG", "INVALID_OPTION")
        if args:
            token = args[0]
            if token in COMMAND_HELP:
                return render_command_help(token)
            if any(ch in token for ch in "*?["):
                rendered = render_command_matches(token)
                if rendered is None:
                    raise ShellError(
                        f"no commands match: {token}", "CONFIG", "INVALID_OPTION"
                    )
                return rendered
            raise ShellError(f"unknown command: {token}", "CONFIG", "INVALID_OPTION")
        return render_help_overview()

    def _quit(self, args: list[str]) -> Any:
        if args:
            raise ShellError("usage: quit", "CONFIG", "INVALID_OPTION")
        return "quit"

    def _write_patterns(self, args: list[str]) -> Any:
        patterns: Path | None = None
        output: Path | None = None
        overlap = True
        split = False
        chain_test = True
        overwrite = append = False
        index = 0
        while index < len(args):
            key = args[index]
            if key == "-no_overlap":
                overlap = False
                index += 1
            elif key == "-split":
                split = True
                index += 1
            elif key == "-no_chain_test":
                chain_test = False
                index += 1
            elif key == "-append":
                append = True
                index += 1
            elif key == "-overwrite" and index + 1 < len(args):
                overwrite = true_or_false(args[index + 1])
                index += 2
            elif key == "-patterns" and index + 1 < len(args):
                patterns = Path(args[index + 1])
                index += 2
            elif key == "-o" and index + 1 < len(args):
                output = Path(args[index + 1])
                index += 2
            else:
                raise ShellError(
                    f"invalid write_patterns option: {key}",
                    "CONFIG",
                    "INVALID_OPTION",
                )
        if patterns is None or output is None:
            raise ShellError(
                "usage: write_patterns -patterns <file.json> -o <file.stil> "
                "[-no_overlap] [-split] [-no_chain_test] "
                "[-overwrite TRUE|FALSE] [-append]",
                "CONFIG",
                "INVALID_OPTION",
            )
        return self.session.write_patterns(
            patterns=patterns,
            output=output,
            overlap=overlap,
            split=split,
            chain_test=chain_test,
            overwrite=overwrite,
            append=append,
        )

    def _write_cnf(self, args: list[str]) -> Any:
        values: dict[str, str] = {}
        index = 0
        while index < len(args):
            key = args[index]
            if key in ("-site", "-type", "-o") and index + 1 < len(args):
                values[key] = args[index + 1]
                index += 2
            else:
                raise ShellError(
                    f"invalid write_cnf option: {key}", "CONFIG", "INVALID_OPTION"
                )
        if set(values) != {"-site", "-type", "-o"} or values["-type"] not in (
            "sa0",
            "sa1",
        ):
            raise ShellError(
                "usage: write_cnf -site <site key or net> -type sa0|sa1 "
                "-o <file.cnf>",
                "CONFIG",
                "INVALID_OPTION",
            )
        return self.session.write_cnf(
            site=values["-site"], fault_type=values["-type"], output=Path(values["-o"])
        )
