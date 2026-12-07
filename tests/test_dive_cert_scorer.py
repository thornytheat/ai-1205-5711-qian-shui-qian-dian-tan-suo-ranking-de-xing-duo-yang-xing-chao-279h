"""Unit tests for dive_cert_scorer: , , , ."""

from __future__ import annotations

import math
import unittest

from diving_site_rank.dive_cert_scorer import (
    DEFAULT_SAFETY_RULES,
    DiveCertScorerService,
    DiveQueryBatchItem,
    DiveSiteCandidate,
)
from diving_site_rank.dive_cert_scorer.cert_utility import (
    arbitrate_safety_rules,
    decimal_logsumexp_oracle,
    stable_logsumexp,
    stable_softmax,
)


def _make_site(site_id: str, **overrides: object) -> DiveSiteCandidate:
    defaults: dict[str, object] = {
        "site_id": site_id,
        "terrain": "coral_reef",
        "max_depth_m": 18.0,
        "min_cert_tier": "OW",
        "current_knots": 0.7,
        "visibility_m": 20.0,
        "water_temp_c": 27.0,
        "coral_cover": 0.8,
        "wreck_grade": 0.0,
        "boat_minutes": 20.0,
        "base_logit": 2.0,
        "relevance_label": 2.0,
    }
    defaults.update(overrides)
    return DiveSiteCandidate(**defaults)  # type: ignore[arg-type]


class TestDiveCertScorer(unittest.TestCase):
    """Contract, numerical stability, OOD, rule arbitration, and batch-invariance tests."""

    def test_extreme_logits_parity_against_decimal_oracle(self) -> None:
        """Stabilized logsumexp and softmax handle +-800 logits without NaN/Inf."""
        extreme_logits = [800.0, 798.5, -800.0, 12.0]
        # Naive exp(800.0) overflows float64 immediately:
        with self.assertRaises(OverflowError):
            _ = sum(math.exp(x) for x in extreme_logits)

        lse = stable_logsumexp(extreme_logits)
        oracle = float(decimal_logsumexp_oracle(extreme_logits))
        self.assertTrue(math.isfinite(lse))
        self.assertLess(abs(lse - oracle), 1e-6)

        probs = stable_softmax(extreme_logits, temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)
        self.assertGreater(probs[0], probs[1])
        self.assertEqual(probs[2], 0.0)

    def test_ood_and_impossible_depth_rejection(self) -> None:
        """Non-aquatic temp, impossible depth >120m, NaN, and unknown cert trigger OOD rejection."""
        svc = DiveCertScorerService(temperature=1.1, energy_ood_cutoff=8.5)
        normal = _make_site("s_ok", max_depth_m=16.0, base_logit=2.5, relevance_label=3.0)
        impossible_depth = _make_site("s_abyss", max_depth_m=195.0, min_cert_tier="TECH", base_logit=50.0)
        boiling_vent = _make_site("s_vent", water_temp_c=82.0, base_logit=40.0)
        nan_site = _make_site("s_nan", current_knots=float("nan"), base_logit=10.0)
        bad_cert = _make_site("s_unknown_cert", min_cert_tier="ASTRONAUT")

        item = DiveQueryBatchItem(
            query_id="q_ood",
            diver_cert="OW",
            target_depth_m=15.0,
            candidates=(normal, impossible_depth, boiling_vent, nan_site, bad_cert),
            valid_mask=(True, True, True, True, True),
        )
        res = svc.score_batch([item])[0]
        by_id = {c.site_id: c for c in res.candidates}
        self.assertTrue(by_id["s_ok"].eligible)
        self.assertFalse(by_id["s_ok"].ood_rejected)
        for bad_id in ("s_abyss", "s_vent", "s_nan", "s_unknown_cert"):
            self.assertFalse(by_id[bad_id].eligible)
            self.assertTrue(by_id[bad_id].ood_rejected)
            self.assertEqual(by_id[bad_id].calibrated_prob, 0.0)

    def test_batch_invariance_padded_vs_unpadded(self) -> None:
        """batch=1 unpadded output equals batch=8 heavily padded output within <1e-6."""
        svc = DiveCertScorerService(temperature=1.25)
        c1 = _make_site("s1", max_depth_m=16.0, base_logit=3.2, relevance_label=3.0)
        c2 = _make_site("s2", terrain="wreck", max_depth_m=24.0, min_cert_tier="AOW", base_logit=2.4, wreck_grade=0.9)
        c3 = _make_site("s3", terrain="wall", max_depth_m=27.0, min_cert_tier="AOW", base_logit=1.9, coral_cover=0.95)
        pad = _make_site("pad", max_depth_m=10.0, base_logit=400.0)

        single_item = DiveQueryBatchItem(
            query_id="q_target",
            diver_cert="AOW",
            target_depth_m=23.0,
            candidates=(c1, c2, c3),
            valid_mask=(True, True, True),
        )
        single_out = svc.score_batch([single_item])[0]

        padded_target = DiveQueryBatchItem(
            query_id="q_target",
            diver_cert="AOW",
            target_depth_m=23.0,
            candidates=(c1, c2, c3, pad, pad, pad),
            valid_mask=(True, True, True, False, False, False),
        )
        other_items = [
            DiveQueryBatchItem(
                query_id=f"q_noise_{idx}",
                diver_cert="TECH",
                target_depth_m=55.0,
                candidates=(_make_site(f"n_{idx}_a", max_depth_m=52.0, min_cert_tier="TECH", base_logit=200.0), pad),
                valid_mask=(True, False),
            )
            for idx in range(7)
        ]
        batch_out = svc.score_batch([padded_target] + other_items)[0]

        self.assertLess(abs(single_out.logsumexp_value - batch_out.logsumexp_value), 1e-6)
        for a, b in zip(single_out.candidates, batch_out.candidates[:3]):
            self.assertEqual(a.site_id, b.site_id)
            self.assertLess(abs(a.calibrated_prob - b.calibrated_prob), 1e-6)
            self.assertLess(abs(a.cert_utility - b.cert_utility), 1e-6)
        for padded_row in batch_out.candidates[3:]:
            self.assertFalse(padded_row.eligible)
            self.assertEqual(padded_row.calibrated_prob, 0.0)

    def test_rule_priority_arbitration_order_invariant(self) -> None:
        """Reordering safety rules does not change winning rule or penalty factor."""
        # Site triggers both R_CAVE_REQUIRES_DEEP_OR_TECH (priority 85) and R_SLACK_BONUS_ALLOW (priority 30)
        cave_site = _make_site(
            "s_cavern",
            terrain="cave_cenote",
            max_depth_m=22.0,
            min_cert_tier="AOW",
            current_knots=0.3,
            visibility_m=22.0,
        )
        forward = arbitrate_safety_rules(DEFAULT_SAFETY_RULES, cave_site, diver_cert="AOW")
        reversed_res = arbitrate_safety_rules(list(reversed(DEFAULT_SAFETY_RULES)), cave_site, diver_cert="AOW")

        self.assertEqual(forward.winning_rule_id, "R_CAVE_REQUIRES_DEEP_OR_TECH")
        self.assertEqual(forward.winning_action, "DEMOTE")
        self.assertTrue(forward.conflict_detected)
        self.assertEqual(forward.winning_rule_id, reversed_res.winning_rule_id)
        self.assertEqual(forward.penalty_factor, reversed_res.penalty_factor)

    def test_cert_depth_hard_cap_blocks_ow_from_deep_site(self) -> None:
        """OW diver (18m cap) is strictly blocked from 28m AOW site."""
        svc = DiveCertScorerService()
        deep_site = _make_site("s_wall_28", terrain="wall", max_depth_m=28.0, min_cert_tier="AOW", base_logit=4.5)
        shallow_site = _make_site("s_reef_14", terrain="coral_reef", max_depth_m=14.0, min_cert_tier="OW", base_logit=1.5)
        item = DiveQueryBatchItem(
            query_id="q_ow_cap",
            diver_cert="OW",
            target_depth_m=15.0,
            candidates=(deep_site, shallow_site),
            valid_mask=(True, True),
        )
        res = svc.score_batch([item])[0]
        by_id = {c.site_id: c for c in res.candidates}
        self.assertFalse(by_id["s_wall_28"].eligible)
        self.assertEqual(by_id["s_wall_28"].winning_rule_id, "R_CERT_DEPTH_HARD_CAP")
        self.assertTrue(by_id["s_shallow_14" if "s_shallow_14" in by_id else "s_reef_14"].eligible)
        self.assertAlmostEqual(by_id["s_reef_14"].calibrated_prob, 1.0, places=6)

    def test_decimal_oracle_error_bound_and_ece_reported(self) -> None:
        """Oracle error stays under 1e-6 and calibration ECE is finite in [0, 1]."""
        svc = DiveCertScorerService(temperature=1.15)
        cands = (
            _make_site("a", max_depth_m=15.0, base_logit=3.0, relevance_label=3.0),
            _make_site("b", max_depth_m=17.0, base_logit=1.5, relevance_label=1.0),
            _make_site("c", max_depth_m=12.0, base_logit=0.2, relevance_label=0.0),
        )
        res = svc.score_batch(
            [DiveQueryBatchItem("q_cal", "OW", 15.0, cands, (True, True, True))]
        )[0]
        self.assertLess(res.oracle_abs_error, 1e-6)
        self.assertGreaterEqual(res.calibration_ece, 0.0)
        self.assertLessEqual(res.calibration_ece, 1.0)
