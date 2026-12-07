"""Stabilized logsumexp/softmax, Decimal oracle, OOD energy check, and rule arbitration."""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from typing import Sequence

from .contracts import (
    CERT_DEPTH_CAPS_M,
    CERT_RANK_ORDER,
    CertSafetyRule,
    DiveSiteCandidate,
    OODAssessment,
    RuleArbitrationResult,
)


_FEATURE_REFERENCE_MEANS: dict[str, float] = {
    "max_depth_m": 24.0,
    "current_knots": 1.1,
    "visibility_m": 18.0,
    "water_temp_c": 26.5,
    "boat_minutes": 32.0,
}

_FEATURE_REFERENCE_STDS: dict[str, float] = {
    "max_depth_m": 11.0,
    "current_knots": 0.85,
    "visibility_m": 7.5,
    "water_temp_c": 4.5,
    "boat_minutes": 20.0,
}


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(x))) without overflow/underflow for extreme logits."""
    if not logits:
        return float("-inf")
    finite = [float(x) for x in logits if math.isfinite(x)]
    if not finite:
        return float("-inf")
    max_val = max(finite)
    acc = sum(math.exp(x - max_val) for x in finite)
    if acc <= 0.0:
        return max_val
    return max_val + math.log(acc)


def decimal_logsumexp_oracle(logits: Sequence[float]) -> Decimal:
    """High-precision Decimal reference oracle for logsumexp parity verification."""
    if not logits:
        return Decimal("-Infinity")
    with localcontext() as ctx:
        ctx.prec = 50
        d_logits = [Decimal(str(float(x))) for x in logits]
        m = max(d_logits)
        exp_sum = sum((val - m).exp() for val in d_logits)
        return m + exp_sum.ln()


def stable_softmax(logits: Sequence[float], temperature: float = 1.0, valid_mask: Sequence[bool] | None = None) -> list[float]:
    """Temperature-scaled stabilized softmax respecting optional validity masks."""
    if not logits:
        return []
    temp = max(float(temperature), 1e-4)
    mask = list(valid_mask) if valid_mask is not None else [True] * len(logits)
    if len(mask) != len(logits):
        raise ValueError("valid_mask length must match logits length")

    active_scaled = [
        float(val) / temp
        for val, keep in zip(logits, mask)
        if keep and math.isfinite(val)
    ]
    if not active_scaled:
        return [0.0] * len(logits)

    max_val = max(active_scaled)
    weights: list[float] = []
    denom = 0.0
    for val, keep in zip(logits, mask):
        if not keep or not math.isfinite(val):
            weights.append(0.0)
            continue
        w = math.exp((float(val) / temp) - max_val)
        weights.append(w)
        denom += w
    if denom <= 0.0 or not math.isfinite(denom):
        active_count = sum(1 for keep in mask if keep)
        fallback = 1.0 / active_count if active_count > 0 else 0.0
        return [fallback if keep else 0.0 for keep in mask]
    return [w / denom for w in weights]


def compute_calibration_ece(probs: Sequence[float], labels: Sequence[float], num_bins: int = 5) -> float:
    """Compute Expected Calibration Error across probability confidence bins."""
    if not probs or len(probs) != len(labels):
        return 0.0
    bins = max(1, int(num_bins))
    total = len(probs)
    ece = 0.0
    for bin_idx in range(bins):
        low = bin_idx / bins
        high = (bin_idx + 1) / bins
        members = [
            (p, 1.0 if y > 0.0 else 0.0)
            for p, y in zip(probs, labels)
            if (low <= p < high) or (bin_idx == bins - 1 and p == 1.0)
        ]
        if not members:
            continue
        avg_conf = sum(p for p, _ in members) / len(members)
        avg_acc = sum(y for _, y in members) / len(members)
        ece += (len(members) / total) * abs(avg_conf - avg_acc)
    return ece


def assess_site_ood(
    site: DiveSiteCandidate,
    diver_cert: str,
    target_depth_m: float,
    energy_cutoff: float = 8.5,
) -> OODAssessment:
    """Reject non-aquatic, physically impossible, non-finite, or high-energy OOD inputs."""
    reasons: list[str] = []
    cert_key = diver_cert.strip().upper()
    if cert_key not in CERT_DEPTH_CAPS_M:
        reasons.append(f"OOD_UNKNOWN_CERT:{diver_cert}")
    if site.min_cert_tier.strip().upper() not in CERT_DEPTH_CAPS_M:
        reasons.append(f"OOD_UNKNOWN_SITE_CERT:{site.min_cert_tier}")

    numeric_checks = (
        site.max_depth_m,
        site.current_knots,
        site.visibility_m,
        site.water_temp_c,
        site.coral_cover,
        site.wreck_grade,
        site.boat_minutes,
        site.base_logit,
        target_depth_m,
    )
    if any(not math.isfinite(v) for v in numeric_checks):
        reasons.append("OOD_NON_FINITE_FEATURE")
        return OODAssessment(is_ood=True, reason_codes=tuple(reasons), energy_score=float("inf"), threshold=energy_cutoff)

    if site.max_depth_m <= 0.0 or site.max_depth_m > 120.0:
        reasons.append("OOD_IMPOSSIBLE_SITE_DEPTH")
    if target_depth_m <= 0.0 or target_depth_m > 120.0:
        reasons.append("OOD_IMPOSSIBLE_QUERY_DEPTH")
    if site.current_knots < 0.0 or site.current_knots > 12.0:
        reasons.append("OOD_EXTREME_CURRENT")
    if site.visibility_m < 0.0 or site.visibility_m > 80.0:
        reasons.append("OOD_IMPOSSIBLE_VISIBILITY")
    if site.water_temp_c < -2.0 or site.water_temp_c > 42.0:
        reasons.append("OOD_NON_AQUATIC_TEMP")
    if site.boat_minutes < 0.0 or site.boat_minutes > 360.0:
        reasons.append("OOD_IMPOSSIBLE_TRANSIT")

    z_sq_sum = 0.0
    observed = {
        "max_depth_m": site.max_depth_m,
        "current_knots": site.current_knots,
        "visibility_m": site.visibility_m,
        "water_temp_c": site.water_temp_c,
        "boat_minutes": site.boat_minutes,
    }
    for key, val in observed.items():
        z = (val - _FEATURE_REFERENCE_MEANS[key]) / _FEATURE_REFERENCE_STDS[key]
        z_sq_sum += z * z
    energy_score = math.sqrt(z_sq_sum)
    if energy_score > energy_cutoff:
        reasons.append("OOD_HIGH_FEATURE_ENERGY")

    return OODAssessment(
        is_ood=bool(reasons),
        reason_codes=tuple(reasons),
        energy_score=round(energy_score, 6),
        threshold=energy_cutoff,
    )


def _rule_matches(rule: CertSafetyRule, site: DiveSiteCandidate, diver_cert: str, cert_cap_m: float) -> bool:
    cert_key = diver_cert.strip().upper()
    site_req = site.min_cert_tier.strip().upper()
    diver_rank = CERT_RANK_ORDER.get(cert_key, 0)
    site_rank = CERT_RANK_ORDER.get(site_req, 99)

    cond = rule.condition
    if cond == "exceeds_cert_depth":
        return site.max_depth_m > cert_cap_m or diver_rank < site_rank
    if cond == "ow_strong_current":
        return cert_key == "OW" and site.current_knots >= 2.2
    if cond == "overhead_cert_check":
        return site.terrain == "cave_cenote" and diver_rank < CERT_RANK_ORDER["DEEP"]
    if cond == "moderate_current_wreck":
        return site.terrain == "wreck" and site.current_knots >= 1.8
    if cond == "calm_slack_window":
        return site.current_knots <= 1.2 and site.visibility_m >= 12.0
    return False


def arbitrate_safety_rules(
    rules: Sequence[CertSafetyRule],
    site: DiveSiteCandidate,
    diver_cert: str,
    cert_depth_caps: dict[str, float] | None = None,
) -> RuleArbitrationResult:
    """Resolve conflicting safety rules by deterministic (-priority, rule_id) order."""
    caps = cert_depth_caps or CERT_DEPTH_CAPS_M
    cert_cap = caps.get(diver_cert.strip().upper(), 18.0)

    ordered = sorted(rules, key=lambda r: (-int(r.priority), r.rule_id))
    triggered = [r for r in ordered if _rule_matches(r, site, diver_cert, cert_cap)]
    if not triggered:
        return RuleArbitrationResult(
            site_id=site.site_id,
            winning_rule_id="DEFAULT_ALLOW",
            winning_action="ALLOW",
            penalty_factor=1.0,
            triggered_rules=(),
            conflict_detected=False,
        )

    winner = triggered[0]
    distinct_actions = {r.action for r in triggered}
    if winner.action == "BLOCK":
        factor = 0.0
    elif winner.action in ("DEMOTE", "DAMPEN"):
        factor = max(0.05, 1.0 - max(0.0, min(0.95, float(winner.penalty))))
    else:
        factor = 1.0

    return RuleArbitrationResult(
        site_id=site.site_id,
        winning_rule_id=winner.rule_id,
        winning_action=winner.action,
        penalty_factor=round(factor, 6),
        triggered_rules=tuple(r.rule_id for r in triggered),
        conflict_detected=len(distinct_actions) > 1,
    )
