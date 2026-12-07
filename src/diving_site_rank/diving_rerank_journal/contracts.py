"""Public contracts for diving rerank audit journal and reconciliation manifests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RerankJournalEntry:
    """Structured audit entry recorded for reranking or policy update events."""

    run_id: str
    edition_id: str
    config_hash: str
    event_type: str  # "RERANK_RUN" | "POLICY_UPDATE" | "OOD_ONLY_REJECT"
    ndcg_at_k: float
    ild_score: float
    ood_rejected: int
    slot_conserved: bool
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class JournalAggregateMetrics:
    """Aggregated reconciliation statistics across recorded rerank runs."""

    total_entries: int
    rerank_runs: int
    policy_updates: int
    mean_ndcg_at_k: float
    mean_ild_score: float
    total_ood_rejected: int
    slot_conservation_rate: float
