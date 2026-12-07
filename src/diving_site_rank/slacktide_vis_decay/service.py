"""Public service facade for slack-tide visibility decay and policy-versioned caching."""

from __future__ import annotations

from typing import Any, Sequence

from .contracts import TideDecayRequest, TideDecayResult, TideWindowSpec
from .tide_decay import compute_slack_decay_metrics, match_half_open_window, validate_half_open_windows


DEFAULT_TIDE_WINDOWS: tuple[TideWindowSpec, ...] = (
    TideWindowSpec("morning_slack", 360, 540, 90, 42.0, 0.38, 4.5),
    TideWindowSpec("midday_exchange", 540, 780, 120, 55.0, 0.45, 2.0),
    TideWindowSpec("afternoon_slack", 780, 990, 105, 40.0, 0.36, 4.0),
    TideWindowSpec("dusk_ebb", 990, 1140, 60, 35.0, 0.52, 1.0),
)


def tide_window_from_dict(raw: dict[str, Any]) -> TideWindowSpec:
    """Parse a JSON mapping into a TideWindowSpec."""
    return TideWindowSpec(
        window_id=str(raw["window_id"]),
        start_min=int(raw["start_min"]),
        end_min=int(raw["end_min"]),
        optimal_offset_min=int(raw.get("optimal_offset_min", (int(raw["end_min"]) - int(raw["start_min"])) // 2)),
        sigma_min=float(raw.get("sigma_min", 40.0)),
        current_decay_rate=float(raw.get("current_decay_rate", 0.40)),
        vis_bonus_m=float(raw.get("vis_bonus_m", 3.0)),
    )


class SlacktideVisDecayService:
    """Computes tide window visibility decay with (edition_id, config_hash) cache keys."""

    def __init__(
        self,
        windows: Sequence[TideWindowSpec] | None = None,
        edition_id: str = "2026.12.01-reef-baseline",
        config_hash: str = "baseline",
    ) -> None:
        self._windows = validate_half_open_windows(windows or DEFAULT_TIDE_WINDOWS)
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._cache: dict[tuple[str, str, str, int, str], TideDecayResult] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.invalidations = 0

    @property
    def policy_stamp(self) -> tuple[str, str]:
        """Return active (edition_id, config_hash) tuple."""
        return (self._edition_id, self._config_hash)

    def invalidate_for_policy(
        self,
        edition_id: str,
        config_hash: str,
        windows: Sequence[TideWindowSpec] | None = None,
    ) -> int:
        """Invalidate cached tide calculations and apply optional updated windows."""
        evicted = len(self._cache)
        if windows is not None:
            self._windows = validate_half_open_windows(windows)
        self._cache.clear()
        self._edition_id = edition_id
        self._config_hash = config_hash
        self.invalidations += 1
        return evicted

    def evaluate(self, request: TideDecayRequest) -> TideDecayResult:
        """Evaluate visibility decay for a single dive site and minute-of-day."""
        minute = int(request.dive_minute_of_day)
        key = (
            self._edition_id,
            self._config_hash,
            request.site_id,
            minute,
            request.terrain,
            round(float(request.base_visibility_m), 4),
            round(float(request.current_knots), 4),
        )
        cached = self._cache.get(key)
        if cached is not None:
            self.cache_hits += 1
            return TideDecayResult(
                site_id=cached.site_id,
                dive_minute_of_day=cached.dive_minute_of_day,
                matched_window_id=cached.matched_window_id,
                phase_label=cached.phase_label,
                effective_visibility_m=cached.effective_visibility_m,
                tide_multiplier=cached.tide_multiplier,
                current_penalty=cached.current_penalty,
                cache_hit=True,
                edition_id=cached.edition_id,
                config_hash=cached.config_hash,
            )

        self.cache_misses += 1
        window = match_half_open_window(self._windows, minute)
        win_id, phase, eff_vis, mult, penalty = compute_slack_decay_metrics(
            minute_of_day=minute,
            base_visibility_m=request.base_visibility_m,
            current_knots=request.current_knots,
            terrain=request.terrain,
            window=window,
        )
        result = TideDecayResult(
            site_id=request.site_id,
            dive_minute_of_day=minute,
            matched_window_id=win_id,
            phase_label=phase,
            effective_visibility_m=eff_vis,
            tide_multiplier=mult,
            current_penalty=penalty,
            cache_hit=False,
            edition_id=self._edition_id,
            config_hash=self._config_hash,
        )
        self._cache[key] = result
        return result

    def evaluate_batch(self, requests: Sequence[TideDecayRequest]) -> list[TideDecayResult]:
        """Evaluate a sequence of dive tide requests deterministically."""
        return [self.evaluate(req) for req in requests]

    def cache_stats(self) -> dict[str, Any]:
        """Expose cache hit/miss and active policy stamp diagnostics."""
        return {
            "edition_id": self._edition_id,
            "config_hash": self._config_hash,
            "entries": len(self._cache),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "invalidations": self.invalidations,
        }
