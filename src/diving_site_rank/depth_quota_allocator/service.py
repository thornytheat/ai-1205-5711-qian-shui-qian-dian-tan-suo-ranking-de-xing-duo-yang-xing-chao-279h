"""Public service facade for conserved boat/depth-tier quota allocation."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Sequence

from .contracts import QuotaAllocationPlan, QuotaCandidate, QuotaRule, QuotaSelectionResult
from .depth_quota import (
    classify_depth_band,
    hamilton_largest_remainder,
    resolve_quota_rule_bounds,
    select_sites_under_quotas,
)


DEFAULT_DEPTH_BAND_WEIGHTS: dict[str, float] = {
    "shallow_0_18m": 0.35,
    "mid_18_30m": 0.35,
    "deep_30_40m": 0.20,
    "tech_40m_plus": 0.10,
}


class DepthQuotaAllocatorService:
    """Allocates conserved boat/depth-tier slots with (edition_id, config_hash) caching."""

    def __init__(
        self,
        *,
        depth_band_weights: Mapping[str, float] | None = None,
        quota_rules: Sequence[QuotaRule] | None = None,
        edition_id: str = "2026.12.01-reef-baseline",
        config_hash: str = "baseline",
    ) -> None:
        self._weights = dict(depth_band_weights or DEFAULT_DEPTH_BAND_WEIGHTS)
        self._rules = tuple(quota_rules or ())
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._plan_cache: dict[tuple[str, str, int, str], QuotaAllocationPlan] = {}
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
        *,
        depth_band_weights: Mapping[str, float] | None = None,
        quota_rules: Sequence[QuotaRule] | None = None,
    ) -> int:
        """Clear cached quota plans and apply updated weights/rules."""
        evicted = len(self._plan_cache)
        self._plan_cache.clear()
        self._edition_id = edition_id
        self._config_hash = config_hash
        if depth_band_weights is not None:
            self._weights = dict(depth_band_weights)
        if quota_rules is not None:
            self._rules = tuple(quota_rules)
        self.invalidations += 1
        return evicted

    def allocate_slots(
        self,
        total_slots: int,
        weights_override: Mapping[str, float] | None = None,
        rules_override: Sequence[QuotaRule] | None = None,
    ) -> tuple[QuotaAllocationPlan, tuple[str, ...]]:
        """Allocate conserved integer slots using Hamilton largest-remainder method."""
        active_weights = dict(weights_override or self._weights)
        active_rules = tuple(rules_override) if rules_override is not None else self._rules
        sig_payload = {"weights": active_weights, "rules": [r.__dict__ for r in active_rules]}
        sig = hashlib.sha256(json.dumps(sig_payload, sort_keys=True).encode("utf-8")).hexdigest()[:12]
        cache_key = (self._edition_id, self._config_hash, int(total_slots), sig)

        min_bounds, max_bounds, conflicts = resolve_quota_rule_bounds(active_rules, tuple(active_weights.keys()))
        cached = self._plan_cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return (
                QuotaAllocationPlan(
                    total_slots=cached.total_slots,
                    allocated_slots=dict(cached.allocated_slots),
                    allocated_sum=cached.allocated_sum,
                    conserved=cached.conserved,
                    remainders=dict(cached.remainders),
                    edition_id=cached.edition_id,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                ),
                tuple(conflicts),
            )

        self.cache_misses += 1
        allocated, remainders = hamilton_largest_remainder(
            active_weights,
            total_slots=total_slots,
            min_bounds=min_bounds,
            max_bounds=max_bounds,
        )
        allocated_sum = sum(allocated.values())
        plan = QuotaAllocationPlan(
            total_slots=int(total_slots),
            allocated_slots=allocated,
            allocated_sum=allocated_sum,
            conserved=(allocated_sum == max(0, int(total_slots)) if active_weights else True),
            remainders=remainders,
            edition_id=self._edition_id,
            config_hash=self._config_hash,
            cache_hit=False,
        )
        self._plan_cache[cache_key] = plan
        return (plan, tuple(conflicts))

    def allocate_and_select(
        self,
        candidates: Sequence[QuotaCandidate],
        total_slots: int,
        weights_override: Mapping[str, float] | None = None,
    ) -> QuotaSelectionResult:
        """Compute conserved depth quotas and pick candidate sites honoring the quotas."""
        plan, conflicts = self.allocate_slots(total_slots=total_slots, weights_override=weights_override)
        selected = select_sites_under_quotas(candidates, plan.allocated_slots, total_slots=total_slots)
        return QuotaSelectionResult(
            plan=plan,
            selected_site_ids=tuple(selected),
            conflict_notes=conflicts,
        )

    def cache_stats(self) -> dict[str, Any]:
        """Return cache telemetry for quota allocation."""
        return {
            "edition_id": self._edition_id,
            "config_hash": self._config_hash,
            "entries": len(self._plan_cache),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "invalidations": self.invalidations,
        }


__all__ = [
    "DEFAULT_DEPTH_BAND_WEIGHTS",
    "DepthQuotaAllocatorService",
    "classify_depth_band",
]
