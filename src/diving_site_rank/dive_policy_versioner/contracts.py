"""Public contracts for diving policy versioning, WAL persistence, and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PolicyUpdateRequest:
    """Payload describing an edition transition for tide windows, terrain, and depth quotas."""

    edition_id: str
    tide_windows: tuple[dict[str, Any], ...] = ()
    depth_band_weights: dict[str, float] = field(default_factory=dict)
    mmr_lambda: float | None = None
    terrain_window_size: int | None = None
    max_consecutive_same_terrain: int | None = None
    reason: str = "policy_update"


@dataclass(frozen=True)
class PolicyPublishReport:
    """Outcome of policy validation, WAL commit, downstream cache invalidation, and audit log."""

    edition_id: str
    config_hash: str
    version_seq: int
    evicted_counts: dict[str, int]
    journal_entry_id: int
    active_policy: dict[str, Any]
