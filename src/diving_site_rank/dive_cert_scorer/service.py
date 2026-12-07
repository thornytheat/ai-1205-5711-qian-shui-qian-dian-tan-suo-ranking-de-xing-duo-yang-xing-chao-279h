"""Public service facade for dive certification scoring and batch-invariant calibration."""

from __future__ import annotations

import math
from typing import Any, Sequence

from .cert_utility import (
    arbitrate_safety_rules,
    assess_site_ood,
    compute_calibration_ece,
    decimal_logsumexp_oracle,
    stable_logsumexp,
    stable_softmax,
)
from .contracts import (
    CERT_DEPTH_CAPS_M,
    CertBatchScore,
    CertSafetyRule,
    DiveQueryBatchItem,
    DiveSiteCandidate,
    ScoredDiveCandidate,
)


DEFAULT_SAFETY_RULES: tuple[CertSafetyRule, ...] = (
    CertSafetyRule("R_CERT_DEPTH_HARD_CAP", 100, "exceeds_cert_depth", "BLOCK", 0.0),
    CertSafetyRule("R_HIGH_CURRENT_OW_BLOCK", 90, "ow_strong_current", "BLOCK", 0.0),
    CertSafetyRule("R_CAVE_REQUIRES_DEEP_OR_TECH", 85, "overhead_cert_check", "DEMOTE", 0.55),
    CertSafetyRule("R_SURGE_WRECK_DAMPING", 60, "moderate_current_wreck", "DAMPEN", 0.25),
    CertSafetyRule("R_SLACK_BONUS_ALLOW", 30, "calm_slack_window", "ALLOW", 0.0),
)


def candidate_from_dict(raw: dict[str, Any]) -> DiveSiteCandidate:
    """Parse a dictionary payload into a DiveSiteCandidate."""
    return DiveSiteCandidate(
        site_id=str(raw["site_id"]),
        terrain=str(raw.get("terrain", "coral_reef")),
        max_depth_m=float(raw["max_depth_m"]),
        min_cert_tier=str(raw.get("min_cert_tier", "OW")).upper(),
        current_knots=float(raw.get("current_knots", 0.8)),
        visibility_m=float(raw.get("visibility_m", 15.0)),
        water_temp_c=float(raw.get("water_temp_c", 26.0)),
        coral_cover=float(raw.get("coral_cover", 0.5)),
        wreck_grade=float(raw.get("wreck_grade", 0.0)),
        boat_minutes=float(raw.get("boat_minutes", 25.0)),
        base_logit=float(raw.get("base_logit", 0.0)),
        relevance_label=float(raw.get("relevance_label", 0.0)),
        safety_margin_m=float(raw.get("safety_margin_m", 2.0)),
    )


class DiveCertScorerService:
    """Scores diver-site compatibility with OOD gating, rule arbitration, and batch invariance."""

    def __init__(
        self,
        *,
        temperature: float = 1.15,
        energy_ood_cutoff: float = 8.5,
        cert_depth_caps: dict[str, float] | None = None,
        safety_rules: Sequence[CertSafetyRule] | None = None,
    ) -> None:
        self.temperature = max(float(temperature), 1e-4)
        self.energy_ood_cutoff = float(energy_ood_cutoff)
        self.cert_depth_caps = dict(cert_depth_caps or CERT_DEPTH_CAPS_M)
        self.safety_rules = tuple(safety_rules or DEFAULT_SAFETY_RULES)

    def update_rules(
        self,
        *,
        temperature: float | None = None,
        energy_ood_cutoff: float | None = None,
        cert_depth_caps: dict[str, float] | None = None,
        safety_rules: Sequence[CertSafetyRule] | None = None,
    ) -> None:
        """Update scoring calibration and safety rule definitions."""
        if temperature is not None:
            self.temperature = max(float(temperature), 1e-4)
        if energy_ood_cutoff is not None:
            self.energy_ood_cutoff = float(energy_ood_cutoff)
        if cert_depth_caps is not None:
            self.cert_depth_caps = dict(cert_depth_caps)
        if safety_rules is not None:
            self.safety_rules = tuple(safety_rules)

    def _score_single_query(self, item: DiveQueryBatchItem) -> CertBatchScore:
        if len(item.candidates) != len(item.valid_mask):
            raise ValueError(f"Query {item.query_id}: candidates and valid_mask length mismatch")

        query_reasons: list[str] = []
        cert_key = item.diver_cert.strip().upper()
        if cert_key not in self.cert_depth_caps:
            query_reasons.append(f"OOD_UNKNOWN_QUERY_CERT:{item.diver_cert}")
        if not math.isfinite(item.target_depth_m) or item.target_depth_m <= 0.0 or item.target_depth_m > 120.0:
            query_reasons.append("OOD_IMPOSSIBLE_QUERY_DEPTH")

        raw_logits: list[float] = []
        calibrated_logits: list[float] = []
        effective_mask: list[bool] = []
        ood_results = []
        rule_results = []

        for cand, is_valid in zip(item.candidates, item.valid_mask):
            if not is_valid:
                raw_logits.append(0.0)
                calibrated_logits.append(0.0)
                effective_mask.append(False)
                ood_results.append(None)
                rule_results.append(None)
                continue

            ood = assess_site_ood(
                cand,
                diver_cert=cert_key,
                target_depth_m=item.target_depth_m,
                energy_cutoff=self.energy_ood_cutoff,
            )
            rule_res = arbitrate_safety_rules(
                self.safety_rules,
                cand,
                diver_cert=cert_key,
                cert_depth_caps=self.cert_depth_caps,
            )
            ood_results.append(ood)
            rule_results.append(rule_res)

            if ood.is_ood or rule_res.winning_action == "BLOCK":
                raw_logits.append(float(cand.base_logit) if math.isfinite(cand.base_logit) else 0.0)
                calibrated_logits.append(0.0)
                effective_mask.append(False)
            else:
                depth_fit = max(0.0, 1.0 - abs(cand.max_depth_m - item.target_depth_m) / 45.0)
                adj_logit = (float(cand.base_logit) + 0.65 * depth_fit) * rule_res.penalty_factor
                raw_logits.append(float(cand.base_logit))
                calibrated_logits.append(adj_logit)
                effective_mask.append(True)

        active_logits = [val for val, keep in zip(calibrated_logits, effective_mask) if keep]
        lse_val = stable_logsumexp(active_logits)
        if active_logits:
            oracle_val = decimal_logsumexp_oracle(active_logits)
            abs_err = abs(Decimal_to_float(oracle_val) - lse_val)
        else:
            abs_err = 0.0

        probs = stable_softmax(calibrated_logits, temperature=self.temperature, valid_mask=effective_mask)
        scored_rows: list[ScoredDiveCandidate] = []
        active_probs: list[float] = []
        active_labels: list[float] = []

        for idx, (cand, is_valid) in enumerate(zip(item.candidates, item.valid_mask)):
            if not is_valid:
                scored_rows.append(
                    ScoredDiveCandidate(
                        site_id=cand.site_id,
                        eligible=False,
                        ood_rejected=False,
                        ood_reasons=("MASKED_PADDING",),
                        winning_rule_id="PADDING_MASK",
                        winning_action="MASKED",
                        raw_logit=0.0,
                        calibrated_logit=0.0,
                        calibrated_prob=0.0,
                        cert_utility=0.0,
                    )
                )
                continue

            ood = ood_results[idx]
            rule_res = rule_results[idx]
            prob = probs[idx]
            eligible = bool(effective_mask[idx])
            if eligible:
                active_probs.append(prob)
                active_labels.append(cand.relevance_label)

            utility = prob * (1.0 + 0.25 * cand.coral_cover + 0.2 * cand.wreck_grade) if eligible else 0.0
            scored_rows.append(
                ScoredDiveCandidate(
                    site_id=cand.site_id,
                    eligible=eligible,
                    ood_rejected=bool(ood and ood.is_ood),
                    ood_reasons=ood.reason_codes if ood else (),
                    winning_rule_id=rule_res.winning_rule_id if rule_res else "NONE",
                    winning_action=rule_res.winning_action if rule_res else "BLOCK",
                    raw_logit=round(raw_logits[idx], 8),
                    calibrated_logit=round(calibrated_logits[idx], 8),
                    calibrated_prob=round(prob, 8),
                    cert_utility=round(utility, 8),
                )
            )

        ece = compute_calibration_ece(active_probs, active_labels)
        return CertBatchScore(
            query_id=item.query_id,
            diver_cert=cert_key,
            ood_query_rejected=bool(query_reasons),
            ood_query_reasons=tuple(query_reasons),
            logsumexp_value=round(lse_val, 8) if math.isfinite(lse_val) else float("-inf"),
            oracle_abs_error=abs_err,
            candidates=tuple(scored_rows),
            calibration_ece=round(ece, 8),
            metadata={"temperature": f"{self.temperature:.4f}"},
        )

    def score_batch(self, batch_items: Sequence[DiveQueryBatchItem]) -> list[CertBatchScore]:
        """Score a batch with strict per-query statistical isolation (batch invariant)."""
        return [self._score_single_query(item) for item in batch_items]


def Decimal_to_float(val: Any) -> float:
    """Convert high-precision Decimal oracle output cleanly to float for delta checks."""
    return float(val)
