"""Hamilton largest-remainder allocation with exact Decimal sum conservation."""

from __future__ import annotations

from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Mapping, Sequence

from .contracts import DEPTH_BANDS, QuotaCandidate, QuotaRule


def classify_depth_band(max_depth_m: float) -> str:
    """Map site max_depth_m into canonical depth tier band."""
    depth = float(max_depth_m)
    if depth <= 18.0:
        return "shallow_0_18m"
    if depth <= 30.0:
        return "mid_18_30m"
    if depth <= 40.0:
        return "deep_30_40m"
    return "tech_40m_plus"


def hamilton_largest_remainder(
    weights: Mapping[str, float],
    total_slots: int,
    *,
    min_bounds: Mapping[str, int] | None = None,
    max_bounds: Mapping[str, int] | None = None,
) -> tuple[dict[str, int], dict[str, str]]:
    """Allocate exact integer slots summing to total_slots via Decimal Hamilton method."""
    target = max(0, int(total_slots))
    keys = sorted(weights.keys())
    if not keys:
        return ({}, {})
    if target == 0:
        return ({k: 0 for k in keys}, {k: "0.000000" for k in keys})

    mins = {k: max(0, int((min_bounds or {}).get(k, 0))) for k in keys}
    maxs = {k: max(mins[k], int((max_bounds or {}).get(k, target))) for k in keys}

    # Normalize weights cleanly in Decimal to avoid float rounding drift.
    with localcontext() as ctx:
        ctx.prec = 28
        raw_w = {k: max(Decimal("0"), Decimal(str(float(weights[k])))) for k in keys}
        weight_sum = sum(raw_w.values())
        if weight_sum <= Decimal("0"):
            raw_w = {k: Decimal("1") for k in keys}
            weight_sum = Decimal(len(keys))

        exact = {k: (raw_w[k] / weight_sum) * Decimal(target) for k in keys}
        floors: dict[str, int] = {}
        remainders: dict[str, Decimal] = {}
        for k in keys:
            floored = int(exact[k].to_integral_value(rounding=ROUND_DOWN))
            bounded = max(mins[k], min(maxs[k], floored))
            floors[k] = bounded
            remainders[k] = exact[k] - Decimal(floored)

    current_sum = sum(floors.values())
    if current_sum < target:
        deficit = target - current_sum
        order = sorted(keys, key=lambda k: (-remainders[k], k))
        idx = 0
        # Distribute deficit one slot at a time respecting max_bounds.
        guard = 0
        while deficit > 0 and guard < target * len(keys) + 10:
            k = order[idx % len(order)]
            if floors[k] < maxs[k]:
                floors[k] += 1
                deficit -= 1
            idx += 1
            guard += 1
    elif current_sum > target:
        excess = current_sum - target
        order = sorted(keys, key=lambda k: (remainders[k], k))
        idx = 0
        guard = 0
        while excess > 0 and guard < current_sum * len(keys) + 10:
            k = order[idx % len(order)]
            if floors[k] > mins[k]:
                floors[k] -= 1
                excess -= 1
            idx += 1
            guard += 1

    if sum(floors.values()) != target:
        raise ValueError(
            f"Quota bounds infeasible: allocated sum {sum(floors.values())} != total_slots {target}"
        )

    rem_str = {k: f"{remainders[k]:.6f}" for k in keys}
    return (floors, rem_str)


def resolve_quota_rule_bounds(
    rules: Sequence[QuotaRule],
    strata: Sequence[str],
) -> tuple[dict[str, int], dict[str, int], list[str]]:
    """Resolve conflicting QuotaRule bounds deterministically by (-priority, rule_id)."""
    min_bounds: dict[str, int] = {}
    max_bounds: dict[str, int] = {}
    winning_rule_by_stratum: dict[str, QuotaRule] = {}
    conflicts: list[str] = []

    ordered = sorted(rules, key=lambda r: (-int(r.priority), r.rule_id))
    for rule in ordered:
        if rule.stratum_key not in strata:
            continue
        if rule.stratum_key in winning_rule_by_stratum:
            prev = winning_rule_by_stratum[rule.stratum_key]
            conflicts.append(
                f"CONFLICT:{rule.stratum_key}:kept={prev.rule_id}(p={prev.priority})>ignored={rule.rule_id}(p={rule.priority})"
            )
            continue
        winning_rule_by_stratum[rule.stratum_key] = rule
        min_bounds[rule.stratum_key] = max(0, int(rule.min_slots))
        max_bounds[rule.stratum_key] = max(min_bounds[rule.stratum_key], int(rule.max_slots))

    return (min_bounds, max_bounds, conflicts)


def select_sites_under_quotas(
    candidates: Sequence[QuotaCandidate],
    depth_quotas: Mapping[str, int],
    total_slots: int,
) -> list[str]:
    """Select up to total_slots sites honoring allocated depth-band quotas, backfilling if sparse."""
    remaining_quota = dict(depth_quotas)
    ordered = sorted(candidates, key=lambda c: (-c.score, c.site_id))
    selected: list[str] = []
    deferred: list[QuotaCandidate] = []

    for cand in ordered:
        if len(selected) >= total_slots:
            break
        band = cand.depth_band if cand.depth_band in DEPTH_BANDS else "mid_18_30m"
        if remaining_quota.get(band, 0) > 0:
            selected.append(cand.site_id)
            remaining_quota[band] -= 1
        else:
            deferred.append(cand)

    for cand in deferred:
        if len(selected) >= total_slots:
            break
        selected.append(cand.site_id)

    return selected
