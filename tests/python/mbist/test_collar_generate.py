"""A memory's collar from autoMBIST's spec flow.

autoMBIST's command line has no `generate --config ... --emit-manifest` any more:
a controller is generated from a spec (mbist.yml), and named
`<spec name>_<controller>`. mbist-insert runs `autombist convert` on the memory's
collar config (autoMBIST reads its own old config format), names the spec and its
one controller so the wrapper is the config's wrapper_module_name, runs
`autombist generate` and reads the controller's manifest.json beside the config
build.json records.

autoMBIST is the stand-in of mbist_chip (collar_autombist), which copies collars
the real autoMBIST generated (tests/fixtures/autombist/collar_spec).
"""

from __future__ import annotations

import json
import shlex
import shutil
from pathlib import Path

import pytest
import yaml
from mbist_chip import CHIP, COLLARS, collar_autombist

import faultflow.mbist.autombist_config as autombist_config
from faultflow.integrations.autombist import AutombistRunError, load_autombist_manifest
from faultflow.mbist.autombist_config import (
    AutombistConfigError,
    generate_collar,
    load_collar_config,
    spec_names,
)

SRAM_DEMO = CHIP / "mbist/sram_demo.yml"
SRAM_DEMO_X = CHIP / "mbist/sram_demo_x.yml"


def _cmd(tmp_path: Path) -> tuple[tuple[str, ...], Path]:
    cmd, log = collar_autombist(tmp_path)
    return tuple(shlex.split(cmd)), log


def _calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("wrapper", "names"),
    [
        ("input_demo_8x16_scn4m_mbist", ("input_demo_8x16_scn4m", "mbist")),
        ("input_demo_8x16_scn4m_mbist_x", ("input_demo_8x16_scn4m_mbist", "x")),
        ("ab_c_1", ("ab", "c_1")),
        ("a__b", ("a_", "b")),
        ("collar", None),
        ("a_1", None),
        ("_a", None),
    ],
)
def test_a_wrapper_is_split_into_autombist_s_spec_name_and_controller(
    wrapper: str, names: tuple[str, str] | None
) -> None:
    assert spec_names(wrapper) == names


def test_a_collar_config_names_its_spec_and_controller() -> None:
    config = load_collar_config(SRAM_DEMO)
    assert (config.spec_name, config.controller) == ("input_demo_8x16_scn4m", "mbist")
    config = load_collar_config(SRAM_DEMO_X)
    assert (config.spec_name, config.controller) == (
        "input_demo_8x16_scn4m_mbist",
        "x",
    )


def test_a_wrapper_autombist_can_t_name_is_refused(tmp_path: Path) -> None:
    text = SRAM_DEMO.read_text(encoding="utf-8")
    config = tmp_path / "sram.yml"
    config.write_text(
        text.replace('"input_demo_8x16_scn4m_mbist"', '"collar1"'), encoding="utf-8"
    )
    with pytest.raises(
        AutombistConfigError, match=r"wrapper_module_name 'collar1'.*collar1_mbist"
    ):
        load_collar_config(config)


@pytest.mark.parametrize(
    ("config_path", "algo", "controller"),
    [(SRAM_DEMO, "march-c", "mbist"), (SRAM_DEMO_X, "march-x", "x")],
)
def test_a_collar_is_converted_then_generated(
    tmp_path: Path, config_path: Path, algo: str, controller: str
) -> None:
    cmd, log = _cmd(tmp_path)
    config = load_collar_config(config_path)
    gen = tmp_path / "gen0"

    manifest_path = generate_collar(config, gen, cmd, algo=algo)

    spec = gen / "mbist.yml"
    assert _calls(log) == [
        f"convert {config_path} --out {spec} --force --algo {algo}",
        f"generate {spec} --out {gen / 'autombist'}",
    ]
    written = yaml.safe_load(spec.read_text(encoding="utf-8"))
    assert written["name"] == config.spec_name
    assert list(written["controllers"]) == [controller]
    assert written["controllers"][controller]["test"] == algo
    assert (
        manifest_path
        == (gen / "autombist/controllers" / controller / "input_demo_8x16_scn4m")
        / "manifest.json"
    )
    manifest = load_autombist_manifest(manifest_path)
    assert manifest.top_module == config.wrapper_module_name


def test_without_an_algorithm_convert_picks_the_test(tmp_path: Path) -> None:
    cmd, log = _cmd(tmp_path)
    generate_collar(load_collar_config(SRAM_DEMO), tmp_path / "gen", cmd, algo=None)
    assert "--algo" not in _calls(log)[0]


def test_a_rerun_into_the_same_directory_generates_again(tmp_path: Path) -> None:
    cmd, log = _cmd(tmp_path)
    config = load_collar_config(SRAM_DEMO)
    first = generate_collar(config, tmp_path / "gen", cmd, algo="march-c")
    second = generate_collar(config, tmp_path / "gen", cmd, algo="march-c")
    assert first == second
    assert len(_calls(log)) == 4


def test_a_build_without_the_config_s_wrapper_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # autoMBIST built some other controller: march_c's, for the march-x config.
    def generate(spec: Path, out: Path, cmd: object = None) -> Path:
        shutil.copytree(COLLARS / "march_c", out)
        return out / "build.json"

    monkeypatch.setattr(autombist_config, "invoke_autombist_spec_generate", generate)
    cmd, _ = _cmd(tmp_path)
    with pytest.raises(
        AutombistRunError,
        match=r"built \['input_demo_8x16_scn4m_mbist'\], not "
        r"input_demo_8x16_scn4m_mbist_x",
    ):
        generate_collar(load_collar_config(SRAM_DEMO_X), tmp_path, cmd, algo="march-x")


def test_a_build_without_the_manifest_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def generate(spec: Path, out: Path, cmd: object = None) -> Path:
        shutil.copytree(COLLARS / "march_c", out)
        (out / "controllers/mbist/input_demo_8x16_scn4m/manifest.json").unlink()
        return out / "build.json"

    monkeypatch.setattr(autombist_config, "invoke_autombist_spec_generate", generate)
    cmd, _ = _cmd(tmp_path)
    with pytest.raises(AutombistRunError, match="no manifest.json"):
        generate_collar(load_collar_config(SRAM_DEMO), tmp_path, cmd, algo="march-c")


def test_a_converted_spec_of_two_controllers_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def convert(config: Path, spec: Path, cmd: object = None, **kw: object) -> Path:
        spec.parent.mkdir(parents=True, exist_ok=True)
        spec.write_text(
            json.dumps(
                {"name": "n", "memories": {}, "controllers": {"a": {}, "b": {}}}
            ),
            encoding="utf-8",
        )
        return spec

    monkeypatch.setattr(autombist_config, "invoke_autombist_convert", convert)
    cmd, _ = _cmd(tmp_path)
    with pytest.raises(AutombistRunError, match="2 controllers, not one"):
        generate_collar(load_collar_config(SRAM_DEMO), tmp_path, cmd, algo="march-c")
