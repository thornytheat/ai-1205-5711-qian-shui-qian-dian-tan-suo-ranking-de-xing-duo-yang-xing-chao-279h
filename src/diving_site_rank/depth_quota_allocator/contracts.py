"""Public contracts for boat/depth-tier quota allocation and slot conservation."""

from __future__ import annotations

from dataclasses import dataclass


DEPTH_BANDS: tuple[str, ...] = (
    "shallow_0_18m",
    "mid_18_30m",
    "deep_30_40m",
    "tech_40m_plus",
)


@dataclass(frozen=True)
class QuotaRule:
    """Explicit priority quota rule resolving depth-band vs terrain precedence."""

    rule_id: str
    priority: int
    stratum_key: str
    min_slots: int
    max_slots: int


@dataclass(frozen=True)
class QuotaCandidate:
    """Candidate dive site mapped to depth band and terrain stratum."""

    site_id: str
    depth_band: str
    terrain: str
    score: float


@dataclass(frozen=True)
class QuotaAllocationPlan:
    """Conserved integer slot allocation across strata using Hamilton remainder."""

    total_slots: int
    allocated_slots: dict[str, int]
    allocated_sum: int
    conserved: bool
    remainders: dict[str, str]
    edition_id: str
    config_hash: str
    cache_hit: bool


@dataclass(frozen=True)
class QuotaSelectionResult:
    """Selected dive sites obeying allocated boat/depth quotas and rule priorities."""

    plan: QuotaAllocationPlan
    selected_site_ids: tuple[str, ...]
    conflict_notes: tuple[str, ...]
