"""Unit tests for reef_wreck_diversifier:  safe NDCG/ILD, MMR, and  cache."""

from __future__ import annotations

import unittest

from diving_site_rank.reef_wreck_diversifier import (
    ReefWreckDiversifierService,
    TerrainCandidate,
)


def _tc(site_id: str, terrain: str, rel: float, grade: float = 1.0, depth: float = 22.0) -> TerrainCandidate:
    return TerrainCandidate(
        site_id=site_id,
        terrain=terrain,
        max_depth_m=depth,
        current_knots=0.8,
        effective_visibility_m=22.0,
        relevance_score=rel,
        ground_truth_grade=grade,
    )


class TestReefWreckDiversifier(unittest.TestCase):
    """Tests for terrain sliding-window MMR, empty-relevant NDCG, and similarity caching."""

    def test_empty_relevant_sites_safe_ndcg_no_crash(self) -> None:
        """All-zero relevance grades return EMPTY_RELEVANT_SET and ndcg=0.0 instead of ZeroDivisionError."""
        svc = ReefWreckDiversifierService()
        cands = [
            _tc("s1", "coral_reef", 0.90, grade=0.0),
            _tc("s2", "wreck", 0.85, grade=0.0),
            _tc("s3", "wall", 0.80, grade=0.0),
        ]
        out = svc.diversify(cands, top_k=3)
        self.assertEqual(out.quality.status, "EMPTY_RELEVANT_SET")
        self.assertEqual(out.quality.ndcg_at_k, 0.0)
        self.assertEqual(out.quality.empty_relevant_count, 1)
        self.assertGreater(out.quality.ild_score, 0.0)

    def test_empty_candidate_slate_safe_handling(self) -> None:
        """Empty candidate pool returns EMPTY_SLATE cleanly with zeroed metrics."""
        svc = ReefWreckDiversifierService()
        out = svc.diversify([], top_k=5)
        self.assertEqual(out.quality.status, "EMPTY_SLATE")
        self.assertEqual(len(out.ranked_slots), 0)
        self.assertEqual(out.quality.ndcg_at_k, 0.0)
        self.assertEqual(out.quality.ild_score, 0.0)

    def test_mmr_breaks_coral_monoculture_for_terrain_diversity(self) -> None:
        """Sliding-window MMR promotes wreck/wall/drift sites ahead of redundant 4th coral reef."""
        svc = ReefWreckDiversifierService(mmr_lambda=0.55, window_size=3, max_consecutive_same_terrain=1)
        cands = [
            _tc("coral_1", "coral_reef", 0.96, grade=3.0),
            _tc("coral_2", "coral_reef", 0.94, grade=2.0),
            _tc("coral_3", "coral_reef", 0.92, grade=2.0),
            _tc("wreck_1", "wreck", 0.89, grade=3.0, depth=28.0),
            _tc("wall_1", "wall", 0.87, grade=2.0, depth=30.0),
            _tc("drift_1", "drift", 0.85, grade=2.0, depth=24.0),
        ]
        out = svc.diversify(cands, top_k=4)
        top_terrains = [s.terrain for s in out.ranked_slots]
        self.assertEqual(top_terrains[0], "coral_reef")
        self.assertIn("wreck", top_terrains)
        self.assertIn("wall", top_terrains)
        self.assertGreaterEqual(out.quality.unique_terrains, 3)
        self.assertGreater(out.quality.terrain_entropy, 1.0)

    def test_single_candidate_ild_zero_no_pair_div_zero(self) -> None:
        """Single candidate slate avoids pair-count division by zero and yields ild=0.0."""
        svc = ReefWreckDiversifierService()
        out = svc.diversify([_tc("solo_wreck", "wreck", 0.9, grade=3.0)], top_k=5)
        self.assertEqual(out.quality.status, "OK")
        self.assertEqual(out.quality.ndcg_at_k, 1.0)
        self.assertEqual(out.quality.ild_score, 0.0)

    def test_ndcg_perfect_vs_suboptimal_ordering(self) -> None:
        """Optimal grade alignment produces NDCG=1.0 while inverted order yields <1.0."""
        svc = ReefWreckDiversifierService(mmr_lambda=0.95, window_size=2, max_consecutive_same_terrain=3)
        cands = [
            _tc("high", "coral_reef", 0.95, grade=3.0),
            _tc("mid", "wreck", 0.70, grade=2.0),
            _tc("low", "wall", 0.30, grade=1.0),
        ]
        out_opt = svc.diversify(cands, top_k=3)
        self.assertAlmostEqual(out_opt.quality.ndcg_at_k, 1.0, places=5)

        inverted = [
            _tc("high", "coral_reef", 0.20, grade=3.0),
            _tc("mid", "wreck", 0.60, grade=2.0),
            _tc("low", "wall", 0.95, grade=1.0),
        ]
        out_inv = svc.diversify(inverted, top_k=3)
        self.assertLess(out_inv.quality.ndcg_at_k, 0.90)

    def test_similarity_cache_hit_and_policy_invalidation(self) -> None:
        """Similarity matrix caches by (edition_id, config_hash) and invalidates cleanly."""
        svc = ReefWreckDiversifierService(edition_id="ed_a", config_hash="h_a")
        cands = [
            _tc("s1", "coral_reef", 0.9, grade=2.0),
            _tc("s2", "wreck", 0.8, grade=2.0),
        ]
        first = svc.diversify(cands, top_k=2)
        second = svc.diversify(cands, top_k=2)
        self.assertFalse(first.similarity_cache_hit)
        self.assertTrue(second.similarity_cache_hit)

        evicted = svc.invalidate_for_policy("ed_b", "h_b", mmr_lambda=0.4)
        self.assertEqual(evicted, 1)
        third = svc.diversify(cands, top_k=2)
        self.assertFalse(third.similarity_cache_hit)
        self.assertEqual(third.edition_id, "ed_b")
