import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Allow tests in subdirectories to import helpers (campaign_fixtures, soc_v2_fixtures,
# db_v3_helpers) that live at tests/python/ root with bare module names.
TESTS_PYTHON = Path(__file__).resolve().parent
if str(TESTS_PYTHON) not in sys.path:
    sys.path.insert(0, str(TESTS_PYTHON))


@pytest.fixture(scope="session", autouse=True)
def _shell_history_out_of_home(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    """The shell saves its line-editing history at exit to ~/.faultflow_history
    (faultflow.shell.lineedit): a test that runs the shell would write the user's
    real file when pytest exits. The suite's goes to a file of its own."""
    from faultflow.shell import lineedit

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            lineedit,
            "_DEFAULT_HISTORY",
            tmp_path_factory.mktemp("shell") / ".faultflow_history",
        )
        yield


@pytest.fixture(scope="module")
def require_cpp_core() -> None:
    import faultflow.runner.runner as runner_mod

    if runner_mod._load_core() is None:
        pytest.skip("C++ extension _faultflow_core is required")


def check_required_core(core: object) -> None:
    """With FAULTFLOW_REQUIRE_CORE=1 a run without the C++ core ends here: the tests
    that need it would skip one by one, and the run would pass without them."""
    if core is None and os.environ.get("FAULTFLOW_REQUIRE_CORE") == "1":
        raise pytest.UsageError(
            "FAULTFLOW_REQUIRE_CORE=1, but the C++ extension _faultflow_core "
            "doesn't load: build it with this Python (cmake --build build)"
        )


def pytest_configure(config):
    if os.environ.get("FAULTFLOW_REQUIRE_CORE") == "1":
        from faultflow.runner.runner import _load_core

        check_required_core(_load_core())
    # Under pytest-xdist each worker gets its share of the CPUs for auto grading
    # threads (sim_threads = 0), so N workers don't each start cpu_count - 2.
    # Set here, before any test reads it; ff.py subprocesses inherit it.
    workers = os.environ.get("PYTEST_XDIST_WORKER_COUNT")
    if workers and not os.environ.get("FAULTFLOW_MAX_THREADS"):
        cpus = os.cpu_count() or 1
        os.environ["FAULTFLOW_MAX_THREADS"] = str(max(1, cpus // int(workers)))
    config.addinivalue_line("markers", "unit: fast, no external tools")
    config.addinivalue_line(
        "markers", "golden: requires GoldenRefSim, no external tools"
    )
    config.addinivalue_line("markers", "integration: requires external tools")
    config.addinivalue_line("markers", "slow: benchmark circuits, >30s")
    config.addinivalue_line("markers", "verification: vector verification gate")
    config.addinivalue_line("markers", "sequential: sequential feature")
    config.addinivalue_line(
        "markers", "smoke: the pre-PR tier, every unit test but _NOT_SMOKE"
    )


# Unit tests left out of the smoke tier (pytest -m smoke), by node id: add one here
# when it grows past a few seconds. The slowest unit test measured 4.3 s
# (2026-12-24), so the list starts empty.
_NOT_SMOKE: frozenset[str] = frozenset()


def pytest_collection_modifyitems(config, items):
    for item in items:
        if item.get_closest_marker("unit") and item.nodeid not in _NOT_SMOKE:
            item.add_marker(pytest.mark.smoke)
