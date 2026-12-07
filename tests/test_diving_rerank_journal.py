"""Unit tests for diving_rerank_journal: WAL persistence, manifests, and summaries."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from diving_site_rank.core import MarineSQLiteStore, resolve_writable_dir
from diving_site_rank.diving_rerank_journal import DivingRerankJournalService


class TestDivingRerankJournal(unittest.TestCase):
    """Tests for append-only rerank audit journal, manifest export, and aggregates."""

    def test_record_rerank_run_writes_wal_and_manifest(self) -> None:
        """Recording a rerank run writes both SQLite WAL row and atomic manifest JSON."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = DivingRerankJournalService(state_dir=tmp)
            entry_id = svc.record_rerank_run(
                run_id="run_alpha_01",
                edition_id="ed_base",
                config_hash="abc123",
                ndcg_at_k=0.912,
                ild_score=0.415,
                ood_rejected=2,
                slot_conserved=True,
                payload={"final_site_ids": ["s1", "s2"]},
            )
            self.assertGreater(entry_id, 0)
            rows = svc.list_entries(run_id="run_alpha_01")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["ndcg_at_k"], 0.912)
            manifest = Path(tmp) / "manifests" / "run_alpha_01.json"
            self.assertTrue(manifest.is_file())
            parsed = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(parsed["edition_id"], "ed_base")

    def test_filter_by_edition_and_event_type(self) -> None:
        """Journal queries filter cleanly by edition_id and event_type."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = DivingRerankJournalService(state_dir=tmp)
            svc.record_rerank_run(
                run_id="r1", edition_id="ed_1", config_hash="h1",
                ndcg_at_k=0.8, ild_score=0.4, ood_rejected=0, slot_conserved=True, payload={}
            )
            svc.record_policy_event(run_id="p1", edition_id="ed_2", config_hash="h2", payload={"reason": "test"})
            svc.record_rerank_run(
                run_id="r2", edition_id="ed_2", config_hash="h2",
                ndcg_at_k=0.9, ild_score=0.5, ood_rejected=1, slot_conserved=True, payload={}
            )
            ed2_runs = svc.list_entries(edition_id="ed_2", event_type="RERANK_RUN")
            self.assertEqual(len(ed2_runs), 1)
            self.assertEqual(ed2_runs[0]["run_id"], "r2")

    def test_aggregate_metrics_computation(self) -> None:
        """Aggregate summary computes mean NDCG, mean ILD, OOD counts, and slot conservation rate."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = DivingRerankJournalService(state_dir=tmp)
            svc.record_rerank_run(
                run_id="r1", edition_id="ed_1", config_hash="h1",
                ndcg_at_k=0.80, ild_score=0.30, ood_rejected=1, slot_conserved=True, payload={}
            )
            svc.record_rerank_run(
                run_id="r2", edition_id="ed_1", config_hash="h1",
                ndcg_at_k=1.00, ild_score=0.50, ood_rejected=3, slot_conserved=True, payload={}
            )
            svc.record_policy_event(run_id="p1", edition_id="ed_1", config_hash="h1", payload={})

            agg = svc.summarize(edition_id="ed_1")
            self.assertEqual(agg.total_entries, 3)
            self.assertEqual(agg.rerank_runs, 2)
            self.assertEqual(agg.policy_updates, 1)
            self.assertAlmostEqual(agg.mean_ndcg_at_k, 0.90, places=5)
            self.assertAlmostEqual(agg.mean_ild_score, 0.40, places=5)
            self.assertEqual(agg.total_ood_rejected, 4)
            self.assertAlmostEqual(agg.slot_conservation_rate, 1.0, places=5)

    def test_empty_journal_aggregate_defaults(self) -> None:
        """Empty journal returns zero counts and safe conservation rate 1.0."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = DivingRerankJournalService(state_dir=tmp)
            agg = svc.summarize()
            self.assertEqual(agg.total_entries, 0)
            self.assertEqual(agg.mean_ndcg_at_k, 0.0)
            self.assertEqual(agg.slot_conservation_rate, 1.0)

    def test_readonly_directory_fallback_to_tempdir(self) -> None:
        """Read-only preferred state path falls back cleanly to writable temporary directory."""
        with tempfile.TemporaryDirectory() as ro_base:
            ro_path = Path(ro_base) / "locked_dir"
            ro_path.mkdir()
            ro_path.chmod(0o555)
            try:
                resolved = resolve_writable_dir(ro_path / "nested_ro")
                self.assertTrue(resolved.exists())
                store = MarineSQLiteStore(state_dir=ro_path / "nested_ro")
                self.assertTrue(store.db_path.exists())
            finally:
                ro_path.chmod(0o755)

    def test_limit_bounds_respected_on_query(self) -> None:
        """Query limit returns exact newest N rows in descending order."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = DivingRerankJournalService(state_dir=tmp)
            for idx in range(5):
                svc.record_rerank_run(
                    run_id=f"run_{idx}", edition_id="ed", config_hash="h",
                    ndcg_at_k=0.5, ild_score=0.2, ood_rejected=0, slot_conserved=True, payload={}
                )
            rows = svc.list_entries(limit=2)
            self.assertEqual(len(rows), 2)
            self.assertEqual([r["run_id"] for r in rows], ["run_4", "run_3"])

    def test_edition_breakdown_groups_metrics_by_edition(self) -> None:
        """Edition breakdown aggregates metrics separately for each policy edition."""
        with tempfile.TemporaryDirectory() as tmp:
            svc = DivingRerankJournalService(state_dir=tmp)
            svc.record_rerank_run(
                run_id="r1", edition_id="ed_alpha", config_hash="h1",
                ndcg_at_k=0.75, ild_score=0.35, ood_rejected=1, slot_conserved=True, payload={}
            )
            svc.record_rerank_run(
                run_id="r2", edition_id="ed_beta", config_hash="h2",
                ndcg_at_k=0.95, ild_score=0.55, ood_rejected=0, slot_conserved=True, payload={}
            )
            breakdown = svc.edition_breakdown()
            self.assertIn("ed_alpha", breakdown)
            self.assertIn("ed_beta", breakdown)
            self.assertAlmostEqual(float(breakdown["ed_alpha"]["mean_ndcg_at_k"]), 0.75, places=5)
            self.assertAlmostEqual(float(breakdown["ed_beta"]["mean_ndcg_at_k"]), 0.95, places=5)
