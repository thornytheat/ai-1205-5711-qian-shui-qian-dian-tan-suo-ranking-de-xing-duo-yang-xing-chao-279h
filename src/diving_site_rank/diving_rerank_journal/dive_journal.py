"""Journal persistence, manifest export, and aggregate metric reconciliation."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

from ..core.marine_store import MarineSQLiteStore, atomic_write_json
from .contracts import JournalAggregateMetrics, RerankJournalEntry


class DiveJournalRepository:
    """SQLite WAL-backed audit journal and atomic manifest exporter."""

    def __init__(self, store: MarineSQLiteStore) -> None:
        self.store = store

    def append(self, entry: RerankJournalEntry) -> int:
        """Persist a RerankJournalEntry into the SQLite WAL journal."""
        return self.store.append_journal(
            run_id=entry.run_id,
            edition_id=entry.edition_id,
            config_hash=entry.config_hash,
            event_type=entry.event_type,
            ndcg_at_k=entry.ndcg_at_k,
            ild_score=entry.ild_score,
            ood_rejected=entry.ood_rejected,
            slot_conserved=entry.slot_conserved,
            payload=entry.payload,
        )

    def fetch(
        self,
        *,
        run_id: str | None = None,
        edition_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Retrieve journal records matching optional filters."""
        return self.store.query_journal(
            run_id=run_id,
            edition_id=edition_id,
            event_type=event_type,
            limit=limit,
        )

    def export_manifest(self, run_id: str, manifest_payload: dict[str, Any]) -> Path:
        """Atomically export a run reconciliation manifest JSON file."""
        target = self.store.state_dir / "manifests" / f"{run_id}.json"
        return atomic_write_json(target, manifest_payload)


def compute_journal_aggregates(rows: Sequence[dict[str, Any]]) -> JournalAggregateMetrics:
    """Compute exact aggregate quality and conservation metrics over journal entries."""
    if not rows:
        return JournalAggregateMetrics(
            total_entries=0,
            rerank_runs=0,
            policy_updates=0,
            mean_ndcg_at_k=0.0,
            mean_ild_score=0.0,
            total_ood_rejected=0,
            slot_conservation_rate=1.0,
        )

    rerank_rows = [r for r in rows if r.get("event_type") == "RERANK_RUN"]
    policy_rows = [r for r in rows if r.get("event_type") == "POLICY_UPDATE"]
    total_ood = sum(int(r.get("ood_rejected", 0)) for r in rows)

    if rerank_rows:
        mean_ndcg = sum(float(r.get("ndcg_at_k", 0.0)) for r in rerank_rows) / len(rerank_rows)
        mean_ild = sum(float(r.get("ild_score", 0.0)) for r in rerank_rows) / len(rerank_rows)
        conserved = sum(1 for r in rerank_rows if bool(r.get("slot_conserved", True)))
        cons_rate = conserved / len(rerank_rows)
    else:
        mean_ndcg = 0.0
        mean_ild = 0.0
        cons_rate = 1.0

    return JournalAggregateMetrics(
        total_entries=len(rows),
        rerank_runs=len(rerank_rows),
        policy_updates=len(policy_rows),
        mean_ndcg_at_k=round(mean_ndcg, 6),
        mean_ild_score=round(mean_ild, 6),
        total_ood_rejected=total_ood,
        slot_conservation_rate=round(cons_rate, 6),
    )


def summarize_by_edition(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, float | int]]:
    """Group journal reconciliation metrics by policy edition_id."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        ed = str(row.get("edition_id", "unknown"))
        grouped.setdefault(ed, []).append(row)
    report: dict[str, dict[str, float | int]] = {}
    for edition_id, subset in sorted(grouped.items()):
        agg = compute_journal_aggregates(subset)
        report[edition_id] = {
            "total_entries": agg.total_entries,
            "rerank_runs": agg.rerank_runs,
            "policy_updates": agg.policy_updates,
            "mean_ndcg_at_k": agg.mean_ndcg_at_k,
            "mean_ild_score": agg.mean_ild_score,
            "total_ood_rejected": agg.total_ood_rejected,
            "slot_conservation_rate": agg.slot_conservation_rate,
        }
    return report
