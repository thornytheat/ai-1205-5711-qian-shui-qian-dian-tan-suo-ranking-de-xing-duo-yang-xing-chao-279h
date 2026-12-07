"""Unit tests for slacktide_vis_decay:  half-open boundaries and  caching."""

from __future__ import annotations

import unittest

from diving_site_rank.slacktide_vis_decay import (
    SlacktideVisDecayService,
    TideDecayRequest,
    TideWindowSpec,
)


class TestSlacktideVisDecay(unittest.TestCase):
    """Tests for half-open tide intervals, current decay, and versioned cache."""

    def test_half_open_boundary_assignment_no_overlap(self) -> None:
        """Adjacent windows [360, 540) and [540, 780) assign 540 exclusively to the second."""
        svc = SlacktideVisDecayService()
        at_539 = svc.evaluate(TideDecayRequest("site_a", 539, 20.0, 0.5, "coral_reef"))
        at_540 = svc.evaluate(TideDecayRequest("site_a", 540, 20.0, 0.5, "coral_reef"))
        at_360 = svc.evaluate(TideDecayRequest("site_a", 360, 20.0, 0.5, "coral_reef"))
        at_1140 = svc.evaluate(TideDecayRequest("site_a", 1140, 20.0, 0.5, "coral_reef"))

        self.assertEqual(at_360.matched_window_id, "morning_slack")
        self.assertEqual(at_539.matched_window_id, "morning_slack")
        self.assertEqual(at_540.matched_window_id, "midday_exchange")
        self.assertEqual(at_1140.matched_window_id, "OUT_OF_WINDOW")

    def test_overlapping_tide_windows_rejected(self) -> None:
        """Overlapping half-open windows raise ValueError instead of silent ambiguity."""
        bad_windows = (
            TideWindowSpec("w1", 360, 550, 90, 40.0, 0.35, 3.0),
            TideWindowSpec("w2", 540, 780, 120, 40.0, 0.35, 3.0),
        )
        with self.assertRaises(ValueError):
            SlacktideVisDecayService(windows=bad_windows)

    def test_slack_peak_visibility_beats_off_peak_and_strong_current(self) -> None:
        """Optimal slack offset produces higher visibility and multiplier than ebb drift or high knots."""
        svc = SlacktideVisDecayService()
        # morning_slack is [360, 540) with optimal_offset_min=90 -> peak at 450
        peak_calm = svc.evaluate(TideDecayRequest("reef_1", 450, 20.0, 0.3, "coral_reef"))
        off_peak_calm = svc.evaluate(TideDecayRequest("reef_1", 370, 20.0, 0.3, "coral_reef"))
        peak_strong = svc.evaluate(TideDecayRequest("reef_1", 450, 20.0, 3.2, "coral_reef"))

        self.assertEqual(peak_calm.phase_label, "SLACK_OPTIMAL")
        self.assertEqual(off_peak_calm.phase_label, "PRE_SLACK")
        self.assertGreater(peak_calm.effective_visibility_m, off_peak_calm.effective_visibility_m)
        self.assertGreater(peak_calm.tide_multiplier, peak_strong.tide_multiplier)

    def test_drift_terrain_relief_vs_coral_in_current(self) -> None:
        """Drift dive sites incur lower current penalty than coral reef macro sites at equal knots."""
        svc = SlacktideVisDecayService()
        coral = svc.evaluate(TideDecayRequest("s_coral", 450, 22.0, 2.2, "coral_reef"))
        drift = svc.evaluate(TideDecayRequest("s_drift", 450, 22.0, 2.2, "drift"))
        self.assertLess(drift.current_penalty, coral.current_penalty)
        self.assertGreater(drift.tide_multiplier, coral.tide_multiplier)

    def test_cache_hit_and_policy_invalidation(self) -> None:
        """Repeated queries hit cache; policy invalidation clears stale cache entries."""
        svc = SlacktideVisDecayService(edition_id="ed_1", config_hash="hash_1")
        req = TideDecayRequest("site_x", 450, 18.0, 0.8, "wreck")
        first = svc.evaluate(req)
        second = svc.evaluate(req)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(svc.cache_hits, 1)

        new_windows = (
            TideWindowSpec("shifted_morning", 360, 600, 100, 30.0, 0.25, 6.0),
        )
        evicted = svc.invalidate_for_policy("ed_2", "hash_2", windows=new_windows)
        self.assertEqual(evicted, 1)
        after = svc.evaluate(req)
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.edition_id, "ed_2")
        self.assertEqual(after.matched_window_id, "shifted_morning")
        self.assertGreater(after.effective_visibility_m, first.effective_visibility_m)

    def test_out_of_window_behavior_bounded(self) -> None:
        """Dives outside all configured tide windows still return bounded positive multipliers."""
        svc = SlacktideVisDecayService()
        night = svc.evaluate(TideDecayRequest("night_reef", 1320, 15.0, 1.0, "coral_reef"))
        self.assertEqual(night.matched_window_id, "OUT_OF_WINDOW")
        self.assertGreaterEqual(night.tide_multiplier, 0.15)
        self.assertLess(night.effective_visibility_m, 15.0)
