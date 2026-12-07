"""Half-open tide window lookup, Gaussian slack kernel, and current-knot decay."""

from __future__ import annotations

import math
from typing import Sequence

from .contracts import TideWindowSpec


def validate_half_open_windows(windows: Sequence[TideWindowSpec]) -> list[TideWindowSpec]:
    """Validate and sort half-open tide windows [start_min, end_min) without overlaps."""
    ordered = sorted(windows, key=lambda w: (int(w.start_min), int(w.end_min), w.window_id))
    prev_end: int | None = None
    prev_id = ""
    for win in ordered:
        if win.end_min <= win.start_min:
            raise ValueError(f"Invalid half-open tide window {win.window_id}: [{win.start_min}, {win.end_min})")
        if win.sigma_min <= 0.0:
            raise ValueError(f"Invalid sigma_min for {win.window_id}: {win.sigma_min}")
        if prev_end is not None and win.start_min < prev_end:
            raise ValueError(
                f"Overlapping half-open tide windows: {prev_id} ends at {prev_end}, {win.window_id} starts at {win.start_min}"
            )
        prev_end = win.end_min
        prev_id = win.window_id
    return ordered


def match_half_open_window(windows: Sequence[TideWindowSpec], minute_of_day: int) -> TideWindowSpec | None:
    """Assign minute_of_day strictly to [start_min, end_min) so boundary belongs to next slot."""
    minute = int(minute_of_day)
    for win in windows:
        if win.start_min <= minute < win.end_min:
            return win
    return None


def compute_slack_decay_metrics(
    *,
    minute_of_day: int,
    base_visibility_m: float,
    current_knots: float,
    terrain: str,
    window: TideWindowSpec | None,
) -> tuple[str, str, float, float, float]:
    """Compute (matched_window_id, phase_label, effective_vis_m, tide_multiplier, current_penalty)."""
    safe_vis = max(0.0, float(base_visibility_m))
    safe_knots = max(0.0, float(current_knots))

    if window is None:
        current_penalty = math.exp(-0.55 * safe_knots)
        eff_vis = round(safe_vis * 0.65 * current_penalty, 6)
        mult = round(max(0.15, 0.55 * current_penalty), 6)
        return ("OUT_OF_WINDOW", "OFF_PEAK_DRIFT", eff_vis, mult, round(1.0 - current_penalty, 6))

    peak_minute = window.start_min + window.optimal_offset_min
    delta = minute_of_day - peak_minute
    slack_kernel = math.exp(-0.5 * ((delta / window.sigma_min) ** 2))

    # Drift sites tolerate stronger flow better than coral macro or cavern sites.
    terrain_flow_relief = 0.65 if terrain == "drift" else (1.15 if terrain == "cave_cenote" else 1.0)
    current_decay = math.exp(-window.current_decay_rate * terrain_flow_relief * safe_knots)

    if abs(delta) <= window.sigma_min * 0.45:
        phase = "SLACK_OPTIMAL"
    elif delta < 0:
        phase = "PRE_SLACK"
    else:
        phase = "EBB_DRIFT"

    eff_vis = round((safe_vis + window.vis_bonus_m * slack_kernel) * (0.72 + 0.28 * current_decay), 6)
    tide_mult = round(max(0.20, (0.45 + 0.55 * slack_kernel) * current_decay), 6)
    current_penalty = round(1.0 - current_decay, 6)
    return (window.window_id, phase, eff_vis, tide_mult, current_penalty)
