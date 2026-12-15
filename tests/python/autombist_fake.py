"""A stand-in for autoMBIST's command line (its spec flow), for tests that drive
`ff.py autombist-generate` without a live autoMBIST.

`generate <spec> --out OUT` copies the captured generate output
(tests/fixtures/autombist/chip_mbist/generate) into OUT; `add_jtag OUT/jtag.yml`
copies the chip add_jtag recorded for it into OUT/jtag: the IJTAG one, or the
plain-JTAG one when jtag.yml says `access: jtag`. Anything else fails, as the
removed `--emit-manifest` and `wrap-test-access` would. Each call is appended to
`calls.txt` beside the stub.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHIPS = ROOT / "tests/fixtures/autombist/chip_mbist"

_STUB = """\
import shutil, sys
from pathlib import Path

chips = Path({chips!r})
args = sys.argv[1:]
with open({log!r}, "a", encoding="utf-8") as log:
    log.write(" ".join(args) + "\\n")
if len(args) == 4 and args[0] == "generate" and args[2] == "--out":
    shutil.copytree(chips / "generate", Path(args[3]), dirs_exist_ok=True)
elif len(args) == 2 and args[0] == "add_jtag":
    jtag_yml = Path(args[1])
    lines = [line.split("#")[0].strip() for line in jtag_yml.read_text().splitlines()]
    mode = "jtag" if "access: jtag" in lines else "ijtag"
    shutil.copytree(chips / mode / "jtag", jtag_yml.parent / "jtag")
else:
    sys.exit("autombist: no such command: " + " ".join(args))
"""


def fake_autombist(tmp_path: Path) -> tuple[str, Path]:
    """(the command prefix to pass as --autombist-cmd, the call log)."""
    stub = tmp_path / "fake_autombist.py"
    log = tmp_path / "calls.txt"
    stub.write_text(_STUB.format(chips=str(CHIPS), log=str(log)), encoding="utf-8")
    return f"python3 {stub}", log


def calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []
