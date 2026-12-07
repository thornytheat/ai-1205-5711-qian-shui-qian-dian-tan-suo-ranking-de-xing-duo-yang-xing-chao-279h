"""Public service facade for diving rerank audit logging and reconciliation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.marine_store import MarineSQLiteStore
from .contracts import JournalAggregateMetrics, RerankJournalEntry
from .dive_journal import DiveJournalRepository, compute_journal_aggregates, summarize_by_edition


class DivingRerankJournalService:
    """Records rerank runs, policy transitions, and summary reconciliation metrics."""

    def __init__(self, store: MarineSQLiteStore | None = None, state_dir: str | Path | None = None) -> None:
        self._store = store or MarineSQLiteStore(state_dir=state_dir)
        self._repo = DiveJournalRepository(self._store)

    def record_rerank_run(
        self,
        *,
        run_id: str,
        edition_id: str,
        config_hash: str,
        ndcg_at_k: float,
        ild_score: float,
        ood_rejected: int,
        slot_conserved: bool,
        payload: dict[str, Any],
    ) -> int:
        """Append a RERANK_RUN entry and write an atomic run manifest."""
        entry = RerankJournalEntry(
            run_id=run_id,
            edition_id=edition_id,
            config_hash=config_hash,
            event_type="RERANK_RUN",
            ndcg_at_k=ndcg_at_k,
            ild_score=ild_score,
            ood_rejected=ood_rejected,
            slot_conserved=slot_conserved,
            payload=payload,
        )
        entry_id = self._repo.append(entry)
        self._repo.export_manifest(
            run_id,
            {
                "entry_id": entry_id,
                "run_id": run_id,
                "edition_id": edition_id,
                "config_hash": config_hash,
                "ndcg_at_k": ndcg_at_k,
                "ild_score": ild_score,
                "ood_rejected": ood_rejected,
                "slot_conserved": slot_conserved,
                "details": payload,
            },
        )
        return entry_id

    def record_policy_event(
        self,
        *,
        run_id: str,
        edition_id: str,
        config_hash: str,
        payload: dict[str, Any],
    ) -> int:
        """Append a POLICY_UPDATE audit record."""
        entry = RerankJournalEntry(
            run_id=run_id,
            edition_id=edition_id,
            config_hash=config_hash,
            event_type="POLICY_UPDATE",
            ndcg_at_k=0.0,
            ild_score=0.0,
            ood_rejected=0,
            slot_conserved=True,
            payload=payload,
        )
        return self._repo.append(entry)

    def list_entries(
        self,
        *,
        run_id: str | None = None,
        edition_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query persisted audit records."""
        return self._repo.fetch(
            run_id=run_id,
            edition_id=edition_id,
            event_type=event_type,
            limit=limit,
        )

    def summarize(self, edition_id: str | None = None, limit: int = 200) -> JournalAggregateMetrics:
        """Compute aggregate quality and slot conservation metrics."""
        rows = self._repo.fetch(edition_id=edition_id, limit=limit)
        return compute_journal_aggregates(rows)

    def edition_breakdown(self, limit: int = 200) -> dict[str, dict[str, float | int]]:
        """Return per-edition reconciliation metrics grouped by edition_id."""
        rows = self._repo.fetch(limit=limit)
        return summarize_by_edition(rows)
