"""The facts mbist-insert needs from a memory's autoMBIST config: the memory
macro, the collar's module name, and which macro pin plays which role.

Only a dedicated, single-port collar can stand in for a memory: one controller
for one memory, its six roles on six pins, and a spare column's write enable on
one more. A memory with spares is wider than the words its config describes. A
shared-bus config (several memories behind one controller) or a named multi-port
config is refused. autoMBIST itself validates the rest when it generates the
collar.

autoMBIST generates a controller from a spec (mbist.yml) only, and names its
wrapper `<spec name>_<controller>`. generate_collar runs `autombist convert` on
the config (autoMBIST reads its own old config format), names the spec and its
one controller so the wrapper is the config's wrapper_module_name (spec_names),
then `autombist generate`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from faultflow.config import ConfigError
from faultflow.integrations.autombist import (
    AutombistManifestError,
    AutombistRunError,
    invoke_autombist_convert,
    invoke_autombist_spec_generate,
    read_json_object,
)

ROLES = ("clk", "addr", "din", "dout", "we", "csb")
SPEC_BUILD_FORMAT = "autombist-spec-build"
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class AutombistConfigError(ConfigError):
    """An autoMBIST config mbist-insert can't use."""


@dataclass(frozen=True)
class CollarConfig:
    path: Path
    memory_name: str  # the macro module
    wrapper_module_name: str  # the collar module autoMBIST generates
    addr_width: int
    data_width: int
    we_active_low: bool
    pins: dict[str, str]  # role -> macro pin, for every role in ROLES
    # The autoMBIST spec's name and its controller's: the wrapper is
    # f"{spec_name}_{controller}" (spec_names).
    spec_name: str = ""
    controller: str = ""
    # The spares its collar repairs with, and the pin that writes the spare columns.
    spare_rows: int = 0
    spare_cols: int = 0
    words_per_row: int = 1
    spare_wen: str | None = None

    @property
    def role_pins(self) -> frozenset[str]:
        spare = () if self.spare_wen is None else (self.spare_wen,)
        return frozenset((*self.pins.values(), *spare))

    @property
    def macro_addr_width(self) -> int:
        """The address bits that reach every word and every spare row, which follow
        the words."""
        words = (1 << self.addr_width) + self.spare_rows * self.words_per_row
        return (words - 1).bit_length()

    @property
    def macro_data_width(self) -> int:
        """The data bits, the spare columns after the word's."""
        return self.data_width + self.spare_cols


def spec_names(wrapper: str) -> tuple[str, str] | None:
    """The spec name and controller name autoMBIST would name `wrapper` from,
    `<name>_<controller>`, both identifiers: split at the last underscore that
    allows it. None when no underscore does."""
    for at in reversed([i for i, c in enumerate(wrapper) if c == "_"]):
        name, controller = wrapper[:at], wrapper[at + 1 :]
        if _IDENT.match(name) and _IDENT.match(controller):
            return name, controller
    return None


def load_collar_config(path: Path) -> CollarConfig:
    try:
        import yaml
    except ImportError as exc:
        raise AutombistConfigError(
            f"{path}: reading an autoMBIST config needs PyYAML (pip install pyyaml)"
        ) from exc
    try:
        data: Any = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AutombistConfigError(f"cannot read autoMBIST config {path}: {exc}")
    if not isinstance(data, dict):
        raise AutombistConfigError(f"{path}: an autoMBIST config is a mapping")
    if data.get("topology", "dedicated") != "dedicated" or "memories" in data:
        raise AutombistConfigError(
            f"{path}: a shared-bus config tests several memories through one "
            "controller; mbist-insert wraps one memory per collar (topology: "
            "dedicated)"
        )
    ports = data.get("ports")
    if not isinstance(ports, dict) or any(isinstance(v, dict) for v in ports.values()):
        raise AutombistConfigError(
            f"{path}: mbist-insert needs the flat single-port form of ports: "
            f"({', '.join(ROLES)}), not named ports"
        )
    missing = [role for role in ROLES if not isinstance(ports.get(role), str)]
    if missing:
        raise AutombistConfigError(f"{path}: ports is missing {missing}")
    pins = {role: str(ports[role]) for role in ROLES}
    spare_wen = ports.get("spare_wen")
    if spare_wen is not None and not isinstance(spare_wen, str):
        raise AutombistConfigError(f"{path}: ports: spare_wen is a pin's name")
    if len({*pins.values(), spare_wen}) != len(pins) + 1:
        raise AutombistConfigError(f"{path}: two roles share a pin: {pins}")
    for key in ("memory_name", "wrapper_module_name"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise AutombistConfigError(f"{path}: {key} is required")
    for key in ("addr_width", "data_width"):
        value = data.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise AutombistConfigError(f"{path}: {key} must be a positive integer")
    if not isinstance(data.get("we_active_low"), bool):
        raise AutombistConfigError(f"{path}: we_active_low must be true or false")
    repair = data.get("redundancy") or {}
    if not isinstance(repair, dict):
        raise AutombistConfigError(f"{path}: redundancy is a mapping")
    spares = {
        key: repair.get(key, least)
        for key, least in (
            ("num_spare_rows", 0),
            ("num_spare_cols", 0),
            ("words_per_row", 1),
        )
    }
    for key, value in spares.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise AutombistConfigError(f"{path}: redundancy.{key} must be a number")
    wrapper = data["wrapper_module_name"]
    names = spec_names(wrapper)
    if names is None:
        raise AutombistConfigError(
            f"{path}: wrapper_module_name {wrapper!r} isn't a name autoMBIST gives a "
            "controller's wrapper, <spec name>_<controller> (an underscore before "
            f"a letter): rename it, say {wrapper}_mbist"
        )
    return CollarConfig(
        path=path,
        memory_name=data["memory_name"],
        wrapper_module_name=wrapper,
        addr_width=data["addr_width"],
        data_width=data["data_width"],
        we_active_low=data["we_active_low"],
        pins=pins,
        spec_name=names[0],
        controller=names[1],
        spare_rows=spares["num_spare_rows"],
        spare_cols=spares["num_spare_cols"],
        words_per_row=spares["words_per_row"],
        spare_wen=spare_wen,
    )


def _write_spec(config: CollarConfig, spec: Path) -> None:
    """Name the spec `autombist convert` wrote, and its one controller, so the
    wrapper autoMBIST generates is the config's wrapper_module_name."""
    import yaml

    try:
        data: Any = yaml.safe_load(spec.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AutombistRunError(f"cannot read the spec autombist convert wrote: {exc}")
    controllers = data.get("controllers") if isinstance(data, dict) else None
    if not isinstance(controllers, dict) or len(controllers) != 1:
        count = len(controllers) if isinstance(controllers, dict) else 0
        raise AutombistRunError(
            f"autombist convert wrote {spec} with {count} controllers, not one"
        )
    data["name"] = config.spec_name
    data["controllers"] = {config.controller: next(iter(controllers.values()))}
    spec.write_text(
        f"# autombist convert of {config.path}, named by FaultFlow mbist-insert so\n"
        f"# the wrapper is {config.wrapper_module_name}\n"
        + yaml.safe_dump(data, sort_keys=False),
        encoding="utf-8",
    )


def generate_collar(
    config: CollarConfig,
    out: Path,
    cmd: Sequence[str] = ("autombist",),
    *,
    algo: str | None = None,
) -> Path:
    """The collar of `config` testing with `algo` (None: the config's own test,
    else march-c), generated by autoMBIST under `out`: `autombist convert` writes
    `out`/mbist.yml, named (_write_spec) so its controller's wrapper is the
    config's wrapper_module_name, and `autombist generate` builds it into
    `out`/autombist. Returns the controller's manifest.json, beside the config
    build.json records for it."""
    out.mkdir(parents=True, exist_ok=True)
    spec = invoke_autombist_convert(config.path, out / "mbist.yml", cmd, algo=algo)
    _write_spec(config, spec)
    build_path = invoke_autombist_spec_generate(spec, out / "autombist", cmd)
    try:
        build = read_json_object(build_path, "autoMBIST's build record")
    except AutombistManifestError as exc:
        raise AutombistRunError(str(exc)) from exc
    if build.get("format") != SPEC_BUILD_FORMAT:
        raise AutombistRunError(
            f"{build_path} is not an autoMBIST spec build ({SPEC_BUILD_FORMAT})"
        )
    controllers = build.get("controllers")
    controllers = controllers if isinstance(controllers, list) else []
    wrappers = [c.get("wrapper") for c in controllers if isinstance(c, dict)]
    if wrappers != [config.wrapper_module_name]:
        raise AutombistRunError(
            f"autombist generate built {wrappers}, not {config.wrapper_module_name} "
            f"(from {config.path}): see {build_path}"
        )
    manifest = build_path.parent / str(controllers[0].get("config", ""))
    manifest = manifest.parent / "manifest.json"
    if not manifest.is_file():
        raise AutombistRunError(
            f"autombist generate wrote no manifest.json for "
            f"{config.wrapper_module_name}: no {manifest}"
        )
    return manifest
