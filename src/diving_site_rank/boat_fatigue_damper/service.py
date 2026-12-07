"""Public service facade for boat transit fatigue and multi-dive safety damping."""

from __future__ import annotations

from typing import Sequence

from .contracts import (
    DampedDiveCandidate,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)
from .fatigue_guard import evaluate_candidate_fatigue, plan_multi_dive_rotation


class BoatFatigueDamperService:
    """Applies reverse-profile guard and multi-dive boat fatigue damping."""

    def __init__(self, policy: FatiguePolicy | None = None) -> None:
        self.policy = policy or FatiguePolicy()

    def update_policy(self, policy: FatiguePolicy) -> None:
        """Replace active physiological and transit fatigue policy."""
        self.policy = policy

    def dampen_candidates(
        self,
        candidates: Sequence[DiveSequenceCandidate],
        state: DiverFatigueState,
    ) -> list[DampedDiveCandidate]:
        """Score and sort candidates after boat fatigue and reverse-profile constraints."""
        evaluated = [evaluate_candidate_fatigue(cand, state=state, policy=self.policy) for cand in candidates]
        return sorted(
            evaluated,
            key=lambda item: (item.reverse_profile_blocked, -item.adjusted_utility, item.site_id),
        )

    def plan_rotation(
        self,
        candidates: Sequence[DiveSequenceCandidate],
        initial_state: DiverFatigueState,
        *,
        max_dives: int = 3,
        default_surface_interval_min: int = 75,
    ) -> list[DampedDiveCandidate]:
        """Build a multi-dive sequential schedule respecting reverse-profile and boat fatigue."""
        return plan_multi_dive_rotation(
            list(candidates),
            initial_state=initial_state,
            policy=self.policy,
            max_dives=max_dives,
            default_surface_interval_min=default_surface_interval_min,
        )

    def summarize_budget(self, state: DiverFatigueState) -> dict[str, float | int | bool]:
        """Compute remaining multi-dive budget telemetry for a diver state."""
        remaining_dives = max(0, 4 - max(0, state.prior_dives_count))
        return {
            "prior_dives_count": state.prior_dives_count,
            "remaining_recommended_dives": remaining_dives,
            "surface_interval_ok": (
                state.prior_dives_count == 0
                or state.surface_interval_min >= self.policy.min_surface_interval_min
            ),
            "prior_max_depth_m": state.prior_max_depth_m,
            "cumulative_boat_minutes": state.cumulative_boat_minutes,
        }
