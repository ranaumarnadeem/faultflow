"""Broadcast: copies of one compressed block tested together (``soc.dft.broadcast``).

A SoC that holds the same block more than once tests each copy with the same
patterns. The channel network already gives every block the same ``dft_ci`` bits
(faultflow.project.channel_network), so with ``broadcast`` the copies also share a
select value: in it each copy's compacted channels sit side by side on ``dft_co``,
and one load tests them all, each copy's unload still compared on pins of its own.

Copies must be the same block, provably: the same top, the same scanned netlist and
scan manifest, every file the manifest names the same bytes (:func:`block_identity`).
They form groups of as many as ``dft_co`` holds side by side; a copy left over is
tested alone, as every block is without broadcast. Each copy keeps its own select
value too.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from faultflow.project.manifest import BlockSpec

GROUP_PREFIX = "group:"  # a broadcast group's pattern access: + the group's name


@dataclass(frozen=True)
class BroadcastGroup:
    """Copies of one block tested together: their SoC instances, in the project's
    order (the first is the one whose INTEST runs), and the width of each one's
    compacted channels."""

    name: str
    members: tuple[str, ...]
    co_width: int

    @property
    def leader(self) -> str:
        return self.members[0]

    @property
    def access(self) -> str:
        return f"{GROUP_PREFIX}{self.name}"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _content(value: Any) -> Any:
    """`value` with every absolute path of a file replaced by that file's digest,
    so copies of a block written to other directories compare equal."""
    if isinstance(value, dict):
        return {k: _content(v) for k, v in sorted(value.items()) if k != "latest_check"}
    if isinstance(value, list):
        return [_content(v) for v in value]
    if isinstance(value, str) and value.startswith("/"):
        path = Path(value)
        if path.is_file():
            return f"sha256:{_digest(path)}"
    return value


def block_identity(block: BlockSpec, manifest: Mapping[str, Any]) -> tuple[Any, ...]:
    """What two copies of a block must share: its top, its scanned netlist's bytes,
    its scan manifest with the files it names compared by content (its scan-check
    passed, whenever it ran)."""
    check = manifest.get("latest_check")
    status = check.get("status") if isinstance(check, dict) else None
    return (
        block.top,
        _digest(block.generic_json),
        repr(_content(dict(manifest))),
        status,
    )


def _co_width(manifest: Mapping[str, Any]) -> int:
    """The block's compacted channels; 0 without a compactor or compression."""
    compression = manifest.get("compression")
    compaction = manifest.get("compaction")
    if not (isinstance(compression, dict) and compression.get("enabled")):
        return 0
    if not (isinstance(compaction, dict) and compaction.get("enabled")):
        return 0
    return int(compaction["num_outputs"])


@dataclass(frozen=True)
class BroadcastPlan:
    """The groups, and why a block that has a copy is in none."""

    groups: tuple[BroadcastGroup, ...]
    alone: tuple[tuple[str, str], ...]  # (instance, reason)


def plan_groups(
    blocks: Sequence[BlockSpec],
    manifests: Mapping[str, Mapping[str, Any]],
    channels_out: int,
) -> BroadcastPlan:
    """The broadcast groups of `blocks` (`manifests` by SoC instance) under a budget
    of `channels_out` output pins: copies of one block with scan compression and a
    compactor, as many to a group as fit side by side, in the project's order."""
    copies: dict[tuple[Any, ...], list[str]] = {}
    widths: dict[str, int] = {}
    alone: list[tuple[str, str]] = []
    tops: dict[str, list[str]] = {}
    for block in blocks:
        manifest = manifests[block.soc_instance]
        tops.setdefault(block.top, []).append(block.soc_instance)
        width = _co_width(manifest)
        if width == 0:
            continue
        widths[block.soc_instance] = width
        key = block_identity(block, manifest)
        copies.setdefault(key, []).append(block.soc_instance)
    grouped = {i for members in copies.values() if len(members) > 1 for i in members}
    for top, instances in tops.items():
        if len(instances) < 2:
            continue
        for instance in instances:
            if instance in grouped:
                continue
            if instance not in widths:
                reason = "no scan compression with a compactor"
            else:
                reason = f"not the same block as the other {top} copies"
            alone.append((instance, reason))
    groups: list[BroadcastGroup] = []
    for members in copies.values():
        if len(members) < 2:
            continue
        width = widths[members[0]]
        size = channels_out // width
        if size < 2:
            alone += [
                (m, f"soc.dft.channels_out {channels_out} holds one copy's {width}")
                for m in members
            ]
            continue
        for start in range(0, len(members), size):
            chunk = tuple(members[start : start + size])
            if len(chunk) < 2:
                alone.append((chunk[0], "left over: the other groups are full"))
                continue
            groups.append(BroadcastGroup(f"bcast{len(groups)}", chunk, width))
    return BroadcastPlan(tuple(groups), tuple(alone))
