"""Reverse-profile safety guard, nitrogen residual decay, and boat transit damping."""

from __future__ import annotations

import math

from .contracts import (
    DampedDiveCandidate,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)


def compute_surface_interval_factor(surface_interval_min: int, policy: FatiguePolicy, prior_dives_count: int) -> float:
    """Compute smooth recovery factor in (0, 1] with log-barrier damping for short intervals."""
    if prior_dives_count <= 0:
        return 1.0
    si = max(0, int(surface_interval_min))
    min_si = max(1, int(policy.min_surface_interval_min))
    if si >= min_si * 2:
        return 1.0
    if si < min_si:
        # Sharp physiological penalty below minimum surface interval.
        ratio = max(0.05, si / float(min_si))
        return round(0.30 * ratio, 6)
    excess = (si - min_si) / float(min_si)
    return round(0.72 + 0.28 * math.sin((math.pi / 2.0) * min(1.0, excess)), 6)


def evaluate_candidate_fatigue(
    candidate: DiveSequenceCandidate,
    state: DiverFatigueState,
    policy: FatiguePolicy,
) -> DampedDiveCandidate:
    """Apply reverse-profile guard, cumulative boat transit fatigue, and nitrogen decay."""
    reasons: list[str] = []
    reverse_blocked = False

    if (
        state.prior_dives_count > 0
        and not state.is_tech_schedule
        and candidate.max_depth_m > (state.prior_max_depth_m + policy.reverse_profile_tolerance_m)
    ):
        reverse_blocked = True
        reasons.append("REVERSE_PROFILE_EXCEEDS_PRIOR_DEPTH")

    si_ok = state.prior_dives_count == 0 or state.surface_interval_min >= policy.min_surface_interval_min
    if not si_ok:
        reasons.append("SHORT_SURFACE_INTERVAL")

    total_boat_hours = max(0.0, (state.cumulative_boat_minutes + candidate.boat_minutes) / 60.0)
    transit_decay = math.exp(-policy.transit_decay_per_hour * total_boat_hours)
    nitrogen_decay = math.exp(-policy.nitrogen_decay_per_dive * max(0, state.prior_dives_count))
    si_factor = compute_surface_interval_factor(
        state.surface_interval_min,
        policy=policy,
        prior_dives_count=state.prior_dives_count,
    )

    # Strong currents compound physical fatigue on multi-dive boat charters.
    current_strain = math.exp(-0.08 * max(0.0, candidate.current_knots) * max(1, state.prior_dives_count))
    raw_multiplier = transit_decay * nitrogen_decay * si_factor * current_strain
    multiplier = round(max(0.05, min(1.0, raw_multiplier)), 6)

    if reverse_blocked:
        adjusted_utility = 0.0
    else:
        adjusted_utility = round(max(0.0, float(candidate.base_utility)) * multiplier, 6)

    if not reasons:
        reasons.append("FATIGUE_WITHIN_BUDGET")

    return DampedDiveCandidate(
        site_id=candidate.site_id,
        reverse_profile_blocked=reverse_blocked,
        surface_interval_ok=si_ok,
        fatigue_multiplier=multiplier,
        nitrogen_penalty=round(1.0 - nitrogen_decay, 6),
        transit_penalty=round(1.0 - transit_decay, 6),
        adjusted_utility=adjusted_utility,
        reason_codes=tuple(reasons),
    )


def plan_multi_dive_rotation(
    candidates: list[DiveSequenceCandidate],
    initial_state: DiverFatigueState,
    policy: FatiguePolicy,
    *,
    max_dives: int = 3,
    default_surface_interval_min: int = 75,
) -> list[DampedDiveCandidate]:
    """Greedily schedule up to max_dives sequential dives updating depth & boat fatigue state."""
    if not candidates or max_dives <= 0:
        return []
    remaining = list(candidates)
    state = initial_state
    chosen: list[DampedDiveCandidate] = []

    for _ in range(min(int(max_dives), len(remaining))):
        scored = [
            (evaluate_candidate_fatigue(cand, state=state, policy=policy), cand)
            for cand in remaining
        ]
        viable = [
            (res, cand)
            for res, cand in scored
            if not res.reverse_profile_blocked and res.adjusted_utility > 0.0
        ]
        if not viable:
            break
        viable.sort(key=lambda pair: (-pair[0].adjusted_utility, pair[1].site_id))
        best_res, best_cand = viable[0]
        chosen.append(best_res)
        remaining.remove(best_cand)
        state = DiverFatigueState(
            prior_dives_count=state.prior_dives_count + 1,
            prior_max_depth_m=max(state.prior_max_depth_m, best_cand.max_depth_m),
            surface_interval_min=default_surface_interval_min,
            cumulative_boat_minutes=state.cumulative_boat_minutes + best_cand.boat_minutes,
            is_tech_schedule=state.is_tech_schedule,
        )
    return chosen
