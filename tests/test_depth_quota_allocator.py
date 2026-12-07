"""Unit tests for depth_quota_allocator:  Hamilton conservation, , ."""

from __future__ import annotations

import unittest

from diving_site_rank.depth_quota_allocator import (
    DepthQuotaAllocatorService,
    QuotaCandidate,
    QuotaRule,
    classify_depth_band,
)


class TestDepthQuotaAllocator(unittest.TestCase):
    """Tests for Hamilton largest-remainder conservation, rule priority, and caching."""

    def test_hamilton_largest_remainder_exact_conservation(self) -> None:
        """Non-terminating rational shares sum strictly to total_slots across prime totals."""
        svc = DepthQuotaAllocatorService(
            depth_band_weights={
                "shallow_0_18m": 1.0 / 3.0,
                "mid_18_30m": 1.0 / 3.0,
                "deep_30_40m": 1.0 / 6.0,
                "tech_40m_plus": 1.0 / 6.0,
            }
        )
        # Naive round() of [3.66, 3.66, 1.83, 1.83] gives [4, 4, 2, 2] = 12 != 11!
        for total in (1, 5, 7, 11, 13, 29):
            plan, _ = svc.allocate_slots(total_slots=total)
            self.assertEqual(plan.allocated_sum, total)
            self.assertTrue(plan.conserved)
            self.assertEqual(sum(plan.allocated_slots.values()), total)

    def test_quota_rule_priority_conflict_order_invariant(self) -> None:
        """Conflicting QuotaRules on same stratum always obey highest priority."""
        rules_a = [
            QuotaRule("low_prio_deep", priority=10, stratum_key="deep_30_40m", min_slots=0, max_slots=1),
            QuotaRule("high_prio_deep", priority=95, stratum_key="deep_30_40m", min_slots=3, max_slots=4),
        ]
        rules_b = list(reversed(rules_a))
        svc = DepthQuotaAllocatorService()
        plan_a, conf_a = svc.allocate_slots(total_slots=10, rules_override=rules_a)
        plan_b, conf_b = svc.allocate_slots(total_slots=10, rules_override=rules_b)

        self.assertEqual(plan_a.allocated_slots, plan_b.allocated_slots)
        self.assertGreaterEqual(plan_a.allocated_slots["deep_30_40m"], 3)
        self.assertTrue(any("high_prio_deep" in note for note in conf_a))
        self.assertEqual(conf_a, conf_b)

    def test_infeasible_quota_bounds_raise_value_error(self) -> None:
        """Infeasible minimum slot bounds exceeding total_slots fail loudly."""
        rules = [
            QuotaRule("min_shallow", priority=50, stratum_key="shallow_0_18m", min_slots=4, max_slots=5),
            QuotaRule("min_mid", priority=50, stratum_key="mid_18_30m", min_slots=4, max_slots=5),
        ]
        svc = DepthQuotaAllocatorService(quota_rules=rules)
        with self.assertRaises(ValueError):
            svc.allocate_slots(total_slots=5)

    def test_allocate_and_select_backfills_when_band_sparse(self) -> None:
        """Selection respects band quotas first and backfills remaining slots if a band lacks sites."""
        svc = DepthQuotaAllocatorService()
        cands = [
            QuotaCandidate("s1", "shallow_0_18m", "coral_reef", 0.95),
            QuotaCandidate("s2", "shallow_0_18m", "coral_reef", 0.90),
            QuotaCandidate("s3", "mid_18_30m", "wreck", 0.88),
            QuotaCandidate("s4", "mid_18_30m", "wall", 0.85),
            QuotaCandidate("s5", "mid_18_30m", "drift", 0.80),
        ]
        res = svc.allocate_and_select(cands, total_slots=4)
        self.assertEqual(res.plan.allocated_sum, 4)
        self.assertEqual(len(res.selected_site_ids), 4)

    def test_classify_depth_band_boundaries(self) -> None:
        """Depth band classification aligns with OW 18m, AOW 30m, Deep 40m boundaries."""
        self.assertEqual(classify_depth_band(18.0), "shallow_0_18m")
        self.assertEqual(classify_depth_band(18.1), "mid_18_30m")
        self.assertEqual(classify_depth_band(30.0), "mid_18_30m")
        self.assertEqual(classify_depth_band(40.0), "deep_30_40m")
        self.assertEqual(classify_depth_band(45.0), "tech_40m_plus")

    def test_quota_cache_and_policy_invalidation(self) -> None:
        """Quota cache hits under same stamp and clears on policy invalidation."""
        svc = DepthQuotaAllocatorService(edition_id="e1", config_hash="c1")
        p1, _ = svc.allocate_slots(10)
        p2, _ = svc.allocate_slots(10)
        self.assertFalse(p1.cache_hit)
        self.assertTrue(p2.cache_hit)

        evicted = svc.invalidate_for_policy(
            "e2",
            "c2",
            depth_band_weights={
                "shallow_0_18m": 0.10,
                "mid_18_30m": 0.60,
                "deep_30_40m": 0.20,
                "tech_40m_plus": 0.10,
            },
        )
        self.assertEqual(evicted, 1)
        p3, _ = svc.allocate_slots(10)
        self.assertFalse(p3.cache_hit)
        self.assertGreater(p3.allocated_slots["mid_18_30m"], p1.allocated_slots["mid_18_30m"])
