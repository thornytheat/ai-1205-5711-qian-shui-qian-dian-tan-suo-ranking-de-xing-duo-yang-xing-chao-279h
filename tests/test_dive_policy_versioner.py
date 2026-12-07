"""Unit tests for dive_policy_versioner:  cross-module cache invalidation & WAL."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from diving_site_rank.core import MarineSQLiteStore
from diving_site_rank.depth_quota_allocator import DepthQuotaAllocatorService
from diving_site_rank.dive_policy_versioner import DivePolicyVersionerService, PolicyUpdateRequest
from diving_site_rank.diving_rerank_journal import DivingRerankJournalService
from diving_site_rank.reef_wreck_diversifier import ReefWreckDiversifierService, TerrainCandidate
from diving_site_rank.slacktide_vis_decay import SlacktideVisDecayService, TideDecayRequest


def _sample_policy() -> dict:
    cfg_path = Path(__file__).resolve().parents[1] / "configs" / "diving_rank_policy.json"
    return json.loads(cfg_path.read_text(encoding="utf-8"))


class TestDivePolicyVersioner(unittest.TestCase):
    """Tests for WAL persistence, canonical hashing, rollback, and downstream invalidation."""

    def _build_services(self, tmp_dir: str) -> tuple[
        MarineSQLiteStore,
        SlacktideVisDecayService,
        ReefWreckDiversifierService,
        DepthQuotaAllocatorService,
        DivingRerankJournalService,
        DivePolicyVersionerService,
    ]:
        store = MarineSQLiteStore(state_dir=tmp_dir)
        tide = SlacktideVisDecayService()
        div = ReefWreckDiversifierService()
        quota = DepthQuotaAllocatorService()
        journal = DivingRerankJournalService(store=store)
        versioner = DivePolicyVersionerService(
            store=store,
            base_policy=_sample_policy(),
            tide_service=tide,
            diversifier_service=div,
            quota_service=quota,
            journal_service=journal,
        )
        return (store, tide, div, quota, journal, versioner)

    def test_policy_update_invalidates_all_three_downstream_caches(self) -> None:
        """Updating policy invalidates tide, terrain MMR, and depth quota caches + logs journal."""
        with tempfile.TemporaryDirectory() as tmp:
            _, tide, div, quota, journal, versioner = self._build_services(tmp)

            # Warm caches in all 3 downstream services
            t_req = TideDecayRequest("s1", 450, 20.0, 0.8, "coral_reef")
            self.assertFalse(tide.evaluate(t_req).cache_hit)
            self.assertTrue(tide.evaluate(t_req).cache_hit)

            mmr_cands = [
                TerrainCandidate("s1", "coral_reef", 18.0, 0.5, 22.0, 0.9, 3.0),
                TerrainCandidate("s2", "wreck", 25.0, 0.8, 19.0, 0.85, 2.0),
            ]
            self.assertFalse(div.diversify(mmr_cands, top_k=2).similarity_cache_hit)
            self.assertTrue(div.diversify(mmr_cands, top_k=2).similarity_cache_hit)

            p1, _ = quota.allocate_slots(10)
            p2, _ = quota.allocate_slots(10)
            self.assertFalse(p1.cache_hit)
            self.assertTrue(p2.cache_hit)

            report = versioner.apply_update(
                PolicyUpdateRequest(
                    edition_id="ed_winter_02",
                    depth_band_weights={
                        "shallow_0_18m": 0.15,
                        "mid_18_30m": 0.55,
                        "deep_30_40m": 0.20,
                        "tech_40m_plus": 0.10,
                    },
                    tide_windows=(
                        {
                            "window_id": "winter_slack",
                            "start_min": 360,
                            "end_min": 600,
                            "optimal_offset_min": 90,
                            "sigma_min": 40.0,
                            "current_decay_rate": 0.30,
                            "vis_bonus_m": 6.0,
                        },
                    ),
                    mmr_lambda=0.52,
                    reason="test_propagation",
                )
            )
            self.assertEqual(report.evicted_counts["slacktide_vis_decay"], 1)
            self.assertEqual(report.evicted_counts["reef_wreck_diversifier"], 1)
            self.assertEqual(report.evicted_counts["depth_quota_allocator"], 1)

            # Verify caches miss after invalidation and stamps updated
            self.assertFalse(tide.evaluate(t_req).cache_hit)
            self.assertEqual(tide.policy_stamp, (report.edition_id, report.config_hash))
            self.assertFalse(div.diversify(mmr_cands, top_k=2).similarity_cache_hit)
            self.assertEqual(div.policy_stamp, (report.edition_id, report.config_hash))
            p3, _ = quota.allocate_slots(10)
            self.assertFalse(p3.cache_hit)
            self.assertEqual(p3.edition_id, report.edition_id)

            events = journal.list_entries(edition_id="ed_winter_02", event_type="POLICY_UPDATE")
            self.assertEqual(len(events), 1)

    def test_overlapping_tide_window_policy_rejected_without_corrupting_active(self) -> None:
        """Overlapping tide intervals in policy update raise ValueError and preserve prior edition."""
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, versioner = self._build_services(tmp)
            before_stamp = versioner.active_stamp
            with self.assertRaises(ValueError):
                versioner.apply_update(
                    PolicyUpdateRequest(
                        edition_id="ed_bad_overlap",
                        tide_windows=(
                            {"window_id": "a", "start_min": 360, "end_min": 600},
                            {"window_id": "b", "start_min": 580, "end_min": 780},
                        ),
                    )
                )
            self.assertEqual(versioner.active_stamp, before_stamp)

    def test_wal_persists_edition_across_restart(self) -> None:
        """Persisted edition survives recreating MarineSQLiteStore and DivePolicyVersionerService."""
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, v1 = self._build_services(tmp)
            rep = v1.apply_update(
                PolicyUpdateRequest(edition_id="ed_persist_99", mmr_lambda=0.45, reason="persist_test")
            )
            _, tide2, div2, quota2, _, v2 = self._build_services(tmp)
            self.assertEqual(v2.active_stamp[:2], ("ed_persist_99", rep.config_hash))
            self.assertEqual(tide2.policy_stamp, ("ed_persist_99", rep.config_hash))
            self.assertEqual(div2.policy_stamp, ("ed_persist_99", rep.config_hash))
            self.assertEqual(quota2.policy_stamp, ("ed_persist_99", rep.config_hash))

    def test_rollback_restores_previous_edition_and_hash(self) -> None:
        """Rollback restores historical edition config_hash and invalidates downstream caches."""
        with tempfile.TemporaryDirectory() as tmp:
            _, tide, _, _, _, versioner = self._build_services(tmp)
            initial_id, initial_hash, _ = versioner.active_stamp
            versioner.apply_update(PolicyUpdateRequest(edition_id="ed_temp", mmr_lambda=0.33))
            rolled = versioner.rollback_to(initial_id)
            self.assertEqual(rolled.edition_id, initial_id)
            self.assertEqual(rolled.config_hash, initial_hash)
            self.assertEqual(tide.policy_stamp, (initial_id, initial_hash))

    def test_rollback_unknown_edition_raises_key_error(self) -> None:
        """Rolling back to a non-existent edition raises KeyError explicitly."""
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, versioner = self._build_services(tmp)
            with self.assertRaises(KeyError):
                versioner.rollback_to("nonexistent_edition_404")

    def test_canonical_hash_changes_on_weight_edit(self) -> None:
        """Canonical config_hash changes deterministically when depth weights change."""
        with tempfile.TemporaryDirectory() as tmp:
            _, _, _, _, _, versioner = self._build_services(tmp)
            _, h1, _ = versioner.active_stamp
            rep = versioner.apply_update(
                PolicyUpdateRequest(
                    edition_id="ed_hash_check",
                    depth_band_weights={
                        "shallow_0_18m": 0.50,
                        "mid_18_30m": 0.30,
                        "deep_30_40m": 0.15,
                        "tech_40m_plus": 0.05,
                    },
                )
            )
            self.assertNotEqual(rep.config_hash, h1)
