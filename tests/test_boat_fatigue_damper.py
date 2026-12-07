"""Unit tests for boat_fatigue_damper: reverse-profile guard, surface interval, and transit decay."""

from __future__ import annotations

import unittest

from diving_site_rank.boat_fatigue_damper import (
    BoatFatigueDamperService,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)


class TestBoatFatigueDamper(unittest.TestCase):
    """Tests for multi-dive nitrogen/transit fatigue damping and reverse-profile safety."""

    def test_reverse_profile_blocks_deeper_second_dive(self) -> None:
        """Subsequent dive deeper than prior_max_depth_m + tolerance is blocked for recreational divers."""
        svc = BoatFatigueDamperService(FatiguePolicy(reverse_profile_tolerance_m=2.0))
        state = DiverFatigueState(prior_dives_count=1, prior_max_depth_m=22.0, surface_interval_min=75)
        cands = [
            DiveSequenceCandidate("too_deep", max_depth_m=29.0, boat_minutes=20.0, current_knots=0.5, base_utility=0.95),
            DiveSequenceCandidate("safe_shallower", max_depth_m=18.0, boat_minutes=20.0, current_knots=0.5, base_utility=0.80),
        ]
        res = svc.dampen_candidates(cands, state)
        by_id = {item.site_id: item for item in res}
        self.assertTrue(by_id["too_deep"].reverse_profile_blocked)
        self.assertEqual(by_id["too_deep"].adjusted_utility, 0.0)
        self.assertFalse(by_id["safe_shallower"].reverse_profile_blocked)
        self.assertGreater(by_id["safe_shallower"].adjusted_utility, 0.0)
        self.assertEqual(res[0].site_id, "safe_shallower")

    def test_tech_schedule_allows_planned_depth_progression(self) -> None:
        """Tech schedule flag permits planned deeper progression without reverse-profile block."""
        svc = BoatFatigueDamperService()
        state = DiverFatigueState(
            prior_dives_count=1,
            prior_max_depth_m=25.0,
            surface_interval_min=90,
            is_tech_schedule=True,
        )
        cand = DiveSequenceCandidate("tech_wall", max_depth_m=48.0, boat_minutes=30.0, current_knots=0.8, base_utility=0.9)
        res = svc.dampen_candidates([cand], state)[0]
        self.assertFalse(res.reverse_profile_blocked)
        self.assertGreater(res.adjusted_utility, 0.0)

    def test_short_surface_interval_applies_sharp_penalty(self) -> None:
        """Surface interval shorter than min_surface_interval_min reduces fatigue multiplier sharply."""
        svc = BoatFatigueDamperService(FatiguePolicy(min_surface_interval_min=45))
        cand = DiveSequenceCandidate("reef_b", max_depth_m=16.0, boat_minutes=20.0, current_knots=0.5, base_utility=1.0)
        short_state = DiverFatigueState(prior_dives_count=1, prior_max_depth_m=24.0, surface_interval_min=20)
        long_state = DiverFatigueState(prior_dives_count=1, prior_max_depth_m=24.0, surface_interval_min=95)

        short_res = svc.dampen_candidates([cand], short_state)[0]
        long_res = svc.dampen_candidates([cand], long_state)[0]
        self.assertFalse(short_res.surface_interval_ok)
        self.assertTrue(long_res.surface_interval_ok)
        self.assertIn("SHORT_SURFACE_INTERVAL", short_res.reason_codes)
        self.assertLess(short_res.fatigue_multiplier, long_res.fatigue_multiplier * 0.5)

    def test_long_boat_transit_decays_utility_monotonically(self) -> None:
        """Longer cumulative boat transit lowers fatigue multiplier monotonically."""
        svc = BoatFatigueDamperService()
        state = DiverFatigueState(prior_dives_count=0, cumulative_boat_minutes=30.0)
        near = DiveSequenceCandidate("near_site", max_depth_m=18.0, boat_minutes=15.0, current_knots=0.6, base_utility=1.0)
        far = DiveSequenceCandidate("far_site", max_depth_m=18.0, boat_minutes=110.0, current_knots=0.6, base_utility=1.0)
        res = {r.site_id: r for r in svc.dampen_candidates([near, far], state)}
        self.assertGreater(res["near_site"].fatigue_multiplier, res["far_site"].fatigue_multiplier)
        self.assertGreater(res["far_site"].transit_penalty, res["near_site"].transit_penalty)

    def test_first_dive_full_surface_interval_credit(self) -> None:
        """First dive of the day receives full surface interval factor and zero nitrogen penalty."""
        svc = BoatFatigueDamperService()
        state = DiverFatigueState(prior_dives_count=0, surface_interval_min=0)
        cand = DiveSequenceCandidate("morning_reef", max_depth_m=24.0, boat_minutes=15.0, current_knots=0.5, base_utility=1.0)
        res = svc.dampen_candidates([cand], state)[0]
        self.assertTrue(res.surface_interval_ok)
        self.assertEqual(res.nitrogen_penalty, 0.0)
        self.assertIn("FATIGUE_WITHIN_BUDGET", res.reason_codes)

    def test_summarize_budget_telemetry(self) -> None:
        """Budget summary reflects remaining dive slots and surface interval check."""
        svc = BoatFatigueDamperService()
        summary = svc.summarize_budget(
            DiverFatigueState(prior_dives_count=2, prior_max_depth_m=26.0, surface_interval_min=65, cumulative_boat_minutes=50.0)
        )
        self.assertEqual(summary["remaining_recommended_dives"], 2)
        self.assertTrue(summary["surface_interval_ok"])
        self.assertEqual(summary["prior_max_depth_m"], 26.0)

    def test_multi_dive_rotation_progresses_deep_to_shallow(self) -> None:
        """Sequential dive rotation picks deepest high-utility site first, then shallower dives."""
        svc = BoatFatigueDamperService()
        cands = [
            DiveSequenceCandidate("deep_wall", max_depth_m=30.0, boat_minutes=20.0, current_knots=0.5, base_utility=0.95),
            DiveSequenceCandidate("mid_wreck", max_depth_m=24.0, boat_minutes=20.0, current_knots=0.6, base_utility=0.90),
            DiveSequenceCandidate("shallow_reef", max_depth_m=15.0, boat_minutes=15.0, current_knots=0.4, base_utility=0.85),
        ]
        plan = svc.plan_rotation(cands, DiverFatigueState(), max_dives=3)
        self.assertEqual([p.site_id for p in plan], ["deep_wall", "mid_wreck", "shallow_reef"])
