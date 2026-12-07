"""Public contracts for boat transit fatigue damping and reverse-profile safety."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FatiguePolicy:
    """Physiological surface-interval and boat transit damping policy."""

    min_surface_interval_min: int = 45
    reverse_profile_tolerance_m: float = 2.0
    transit_decay_per_hour: float = 0.12
    nitrogen_decay_per_dive: float = 0.14


@dataclass(frozen=True)
class DiveSequenceCandidate:
    """Candidate dive site evaluated in the context of prior dives today."""

    site_id: str
    max_depth_m: float
    boat_minutes: float
    current_knots: float
    base_utility: float


@dataclass(frozen=True)
class DiverFatigueState:
    """Diver cumulative exposure state before selecting the next dive."""

    prior_dives_count: int = 0
    prior_max_depth_m: float = 0.0
    surface_interval_min: int = 90
    cumulative_boat_minutes: float = 0.0
    is_tech_schedule: bool = False


@dataclass(frozen=True)
class DampedDiveCandidate:
    """Fatigue-adjusted utility and reverse-profile safety status for one dive."""

    site_id: str
    reverse_profile_blocked: bool
    surface_interval_ok: bool
    fatigue_multiplier: float
    nitrogen_penalty: float
    transit_penalty: float
    adjusted_utility: float
    reason_codes: tuple[str, ...]
