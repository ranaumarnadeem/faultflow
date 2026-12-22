"""The worker pools an ATPG run starts, shut down when the run fails.

A run that raises (a core error, a golden-gate failure, Ctrl-C) used to leave its
forked SAT workers alive, each holding a copy of the design's graph, until the
process exited: in the Tcl shell, for the rest of the session.
"""

from __future__ import annotations

import contextvars
import functools
from concurrent.futures import Executor
from typing import Any, Callable, TypeVar, cast

F = TypeVar("F", bound=Callable[..., Any])
E = TypeVar("E", bound=Executor)

_POOLS: contextvars.ContextVar[list[Executor] | None] = contextvars.ContextVar(
    "faultflow_run_pools", default=None
)


def tracked(pool: E) -> E:
    """`pool`, shut down if the run that started it (see :func:`shuts_down_pools`)
    raises."""
    pools = _POOLS.get()
    if pools is not None:
        pools.append(pool)
    return pool


def shuts_down_pools(fn: F) -> F:
    """Run `fn`; if it raises, shut down every pool it started through
    :func:`tracked`, cancelling their pending work."""

    @functools.wraps(fn)
    def run(*args: Any, **kwargs: Any) -> Any:
        token = _POOLS.set([])
        try:
            return fn(*args, **kwargs)
        except BaseException:
            for pool in _POOLS.get() or []:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        finally:
            _POOLS.reset(token)

    return cast(F, run)
