"""Public contracts for half-open slack-tide windows and visibility decay."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class TideWindowSpec:
    """Half-open tide interval [start_min, end_min) in minutes since midnight."""

    window_id: str
    start_min: int
    end_min: int
    optimal_offset_min: int
    sigma_min: float
    current_decay_rate: float
    vis_bonus_m: float


@dataclass(frozen=True)
class TideDecayRequest:
    """Input state for computing slack-tide visibility and utility decay."""

    site_id: str
    dive_minute_of_day: int
    base_visibility_m: float
    current_knots: float
    terrain: str = "coral_reef"


@dataclass(frozen=True)
class TideDecayResult:
    """Computed slack-tide window assignment and visibility decay metrics."""

    site_id: str
    dive_minute_of_day: int
    matched_window_id: str
    phase_label: str
    effective_visibility_m: float
    tide_multiplier: float
    current_penalty: float
    cache_hit: bool
    edition_id: str
    config_hash: str
