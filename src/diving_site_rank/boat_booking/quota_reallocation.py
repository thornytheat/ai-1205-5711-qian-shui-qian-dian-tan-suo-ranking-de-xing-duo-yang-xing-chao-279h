"""Boat-aware depth quota reallocation decision engine.

The engine is intentionally pure (no SQLite, no threads): given the Hamilton plan
for one rerank, the requesting diver's certification, the bands that actually have
candidates, and the boat trip's live booking/waitlist state, it decides whether
quota slices the diver cannot legally use may be spilled to shallower bands.

Safety rules enforced here:

1. Already-confirmed bookings are never modified or counted as releasable quota;
   the caller only ever selects sites whose remaining inventory is positive.
2. A blocked band with at least one *certified* waiting diver is held
   (``HOLD_FOR_WAITLIST``); its quota is not transferred away, so a shallow diver
   cannot crowd out the deep-certified waitlist.
3. Spilled slots are conserved exactly (``sum(effective) + held + unabsorbed ==
   sum(planned)``) and absorbed only by accessible bands that both have eligible
   candidates and live seat capacity.
"""

from __future__ import annotations

from collections import Counter
from typing import Mapping, Sequence

from ..depth_quota_allocator.contracts import DEPTH_BANDS
from ..depth_quota_allocator.depth_quota import hamilton_largest_remainder
from ..dive_cert_scorer.contracts import CERT_DEPTH_CAPS_M
from .contracts import (
    DECISION_HOLD_FOR_WAITLIST,
    DECISION_NO_RELEASE,
    DECISION_REALLOCATE,
    QuotaReallocationDecision,
    QuotaTransfer,
    REASON_CERT_GATED_BLOCKED,
    REASON_CONFIRMED_PROTECTED,
    REASON_DESTINATION_CAPACITY,
    REASON_NO_CERTIFIED_WAITLIST,
    REASON_PLANNED_BAND_INACCESSIBLE,
    REASON_WAITLIST_HOLD,
)

# Minimum certification depth cap (metres) required to legally dive each band.
BAND_REQUIRED_CAP_M: dict[str, float] = {
    "shallow_0_18m": 18.0,
    "mid_18_30m": 30.0,
    "deep_30_40m": 40.0,
    "tech_40m_plus": 65.0,
}

CANONICAL_BANDS: tuple[str, ...] = DEPTH_BANDS


def cert_accessible_bands(
    diver_cert: str,
    cert_caps: Mapping[str, float] | None = None,
) -> frozenset[str]:
    """Return depth bands whose depth range the diver's certification may enter."""
    caps = dict(cert_caps or CERT_DEPTH_CAPS_M)
    cap = float(caps.get(str(diver_cert).upper(), 0.0) or 0.0)
    return frozenset(b for b in CANONICAL_BANDS if cap >= BAND_REQUIRED_CAP_M[b] - 1e-9)


def is_certified_for_band(diver_cert: str, band: str, cert_caps: Mapping[str, float] | None = None) -> bool:
    """Whether a diver holding ``diver_cert`` can legally use ``band``."""
    return band in cert_accessible_bands(diver_cert, cert_caps)


def _normalise_quota(quota: Mapping[str, int] | None) -> dict[str, int]:
    """Project a quota mapping onto the canonical band order with integer values."""
    raw = dict(quota or {})
    return {b: max(0, int(raw.get(b, 0) or 0)) for b in CANONICAL_BANDS}


def _capped_hamilton_distribution(
    slots: int,
    weights: Mapping[str, float],
    max_add: Mapping[str, int],
) -> dict[str, int]:
    """Distribute ``slots`` one-by-one via largest remainder under per-band caps.

    Returns the number of slots assigned to each destination; any slot that cannot
    be placed because every destination is at its absorption cap is omitted from
    the result (the caller records it as unabsorbed).
    """
    if slots <= 0:
        return {b: 0 for b in max_add}
    keys = [b for b in CANONICAL_BANDS if b in max_add and max_add[b] > 0]
    if not keys:
        return {}

    # Use the shared Decimal Hamilton routine for the raw proportional split,
    # then repair cap violations deterministically.
    raw_weights = {b: float(weights.get(b, 0.0) or 0.0) for b in keys}
    if sum(max(0.0, w) for w in raw_weights.values()) <= 0:
        raw_weights = {b: 1.0 for b in keys}
    alloc, _remainders = hamilton_largest_remainder(raw_weights, total_slots=slots)
    assigned = {b: 0 for b in keys}
    overflow: list[str] = []
    for b in keys:
        want = min(int(alloc.get(b, 0)), int(max_add[b]))
        assigned[b] = want
        if int(alloc.get(b, 0)) > int(max_add[b]):
            overflow.append(b)

    placed = sum(assigned.values())
    remaining = slots - placed
    if remaining > 0:
        # Greedy fill: repeatedly give a slot to the destination with the most
        # remaining absorption headroom, ties broken by canonical band order.
        headroom = {b: int(max_add[b]) - assigned[b] for b in keys}
        guard = 0
        while remaining > 0 and guard < slots * len(keys) + 10:
            candidates = [b for b in keys if headroom[b] > 0]
            if not candidates:
                break
            target = sorted(candidates, key=lambda b: (-headroom[b], CANONICAL_BANDS.index(b)))[0]
            assigned[target] += 1
            headroom[target] -= 1
            remaining -= 1
            guard += 1
    return assigned


def decide_quota_reallocation(
    *,
    trip_id: str,
    diver_cert: str,
    planned_quota: Mapping[str, int],
    candidate_bands: Sequence[str] | Collection[str] = (),
    eligible_bands: Sequence[str] | Collection[str] = (),
    eligible_site_counts: Mapping[str, int] | Counter[str] | None = None,
    waitlist_demand: Mapping[str, int] | None = None,
    confirmed_seats_by_band: Mapping[str, int] | None = None,
    remaining_seats_by_band: Mapping[str, int] | None = None,
    protected_confirmed_seats: int = 0,
    destination_weights: Mapping[str, float] | None = None,
    cert_caps: Mapping[str, float] | None = None,
) -> QuotaReallocationDecision:
    """Compute the boat-aware quota reallocation decision for one rerank.

    See module docstring for the safety invariants. The function never mutates
    booking state; all inputs are snapshots of the trip's booking situation.
    """
    cert = str(diver_cert).upper()
    planned = _normalise_quota(planned_quota)
    planned_total = sum(planned.values())

    candidate_set = {str(b) for b in candidate_bands}
    eligible_set = {str(b) for b in eligible_bands}
    site_counts = {b: max(0, int((eligible_site_counts or {}).get(b, 0) or 0)) for b in CANONICAL_BANDS}
    demand = {b: max(0, int((waitlist_demand or {}).get(b, 0) or 0)) for b in CANONICAL_BANDS}
    confirmed_band = {b: max(0, int((confirmed_seats_by_band or {}).get(b, 0) or 0)) for b in CANONICAL_BANDS}
    remaining_band = {b: max(0, int((remaining_seats_by_band or {}).get(b, 0) or 0)) for b in CANONICAL_BANDS}

    accessible = cert_accessible_bands(cert, cert_caps)
    reasons: list[str] = [REASON_CONFIRMED_PROTECTED]

    blocked_bands: list[str] = []
    cert_blocked_bands: list[str] = []
    released: dict[str, int] = {}
    held: dict[str, int] = {}
    effective = dict(planned)

    for band in CANONICAL_BANDS:
        slice_slots = planned[band]
        if slice_slots <= 0 or band in accessible:
            continue
        blocked_bands.append(band)
        cert_gated = band in candidate_set and band not in eligible_set
        if cert_gated:
            cert_blocked_bands.append(band)
        if demand.get(band, 0) > 0:
            # Certified demand is waiting for exactly this depth band: keep the
            # quota slice reserved rather than handing it to a shallower diver.
            held[band] = slice_slots
            effective[band] = 0
            reasons.append(f"{REASON_WAITLIST_HOLD}:{band}:waiting_certified={demand[band]}")
        else:
            released[band] = slice_slots
            effective[band] = 0
            if cert_gated:
                reasons.append(f"{REASON_CERT_GATED_BLOCKED}:{band}:released={slice_slots}")
            else:
                reasons.append(f"{REASON_PLANNED_BAND_INACCESSIBLE}:{band}:released={slice_slots}")
            reasons.append(f"{REASON_NO_CERTIFIED_WAITLIST}:{band}")

    # --- Redistribute released slots into absorbable accessible bands -------
    release_total = sum(released.values())
    transfers: list[QuotaTransfer] = []
    unabsorbed: dict[str, int] = {b: 0 for b in CANONICAL_BANDS}

    destination_bands = [
        b
        for b in CANONICAL_BANDS
        if b in accessible
        and site_counts.get(b, 0) > 0
        and remaining_band.get(b, 0) > 0
    ]
    max_add: dict[str, int] = {}
    for b in destination_bands:
        # A band can absorb at most one recommended site per eligible bookable
        # candidate beyond the quota it already holds.
        headroom = max(0, site_counts[b] - effective.get(b, 0))
        max_add[b] = headroom

    added: dict[str, int] = {}
    if release_total > 0 and destination_bands:
        weights = destination_weights or {}
        distribution = _capped_hamilton_distribution(release_total, weights, max_add)
        added = {b: int(distribution.get(b, 0)) for b in destination_bands}
        placed_total = sum(added.values())
        if placed_total < release_total:
            # Record the unabsorbed remainder against the first blocked source for
            # audit visibility (the conservation equation still closes).
            leftover = release_total - placed_total
            source_band = next(iter(released))
            unabsorbed[source_band] += leftover
            reasons.append(f"{REASON_DESTINATION_CAPACITY}:unabsorbed={leftover}")

        # Pair released source slots with destination increments in canonical
        # order so the transfer ledger is deterministic and human-readable.
        source_queue: list[tuple[str, int]] = [(b, released[b]) for b in CANONICAL_BANDS if released.get(b)]
        dest_queue: list[tuple[str, int]] = [(b, added.get(b, 0)) for b in CANONICAL_BANDS if added.get(b)]
        for src, src_slots in source_queue:
            remaining_src = src_slots
            while remaining_src > 0 and dest_queue:
                dst, dst_left = dest_queue[0]
                move = min(remaining_src, dst_left)
                if move > 0:
                    transfers.append(
                        QuotaTransfer(
                            from_band=src,
                            to_band=dst,
                            slots=move,
                            reason=REASON_CERT_GATED_BLOCKED if src in cert_blocked_bands else REASON_PLANNED_BAND_INACCESSIBLE,
                        )
                    )
                    remaining_src -= move
                    new_dst_left = dst_left - move
                    if new_dst_left <= 0:
                        dest_queue.pop(0)
                    else:
                        dest_queue[0] = (dst, new_dst_left)
    elif release_total > 0:
        # No destination can absorb (no eligible shallow sites / no seats).
        for b, slots in released.items():
            unabsorbed[b] += slots
        reasons.append(f"{REASON_DESTINATION_CAPACITY}:no_absorbing_band")

    for b, inc in added.items():
        effective[b] = effective.get(b, 0) + inc

    selection_budget = sum(effective.values())
    conserved = (
        sum(effective.values())
        + sum(held.values())
        + sum(unabsorbed.values())
        == planned_total
    )

    if held:
        decision = DECISION_HOLD_FOR_WAITLIST
    elif released and sum(added.values()) > 0:
        decision = DECISION_REALLOCATE
    elif released:
        # Release was decided but nothing could be absorbed; report reallocate
        # intent with the unabsorbed audit trail.
        decision = DECISION_REALLOCATE
    else:
        decision = DECISION_NO_RELEASE

    return QuotaReallocationDecision(
        trip_id=str(trip_id),
        diver_cert=cert,
        decision=decision,
        planned_quota=planned,
        effective_quota={b: effective.get(b, 0) for b in CANONICAL_BANDS},
        released_quota={b: released.get(b, 0) for b in CANONICAL_BANDS},
        held_quota={b: held.get(b, 0) for b in CANONICAL_BANDS},
        unabsorbed_quota={b: unabsorbed.get(b, 0) for b in CANONICAL_BANDS},
        transfers=tuple(transfers),
        blocked_bands=tuple(blocked_bands),
        cert_blocked_bands=tuple(cert_blocked_bands),
        accessible_bands=tuple(CANONICAL_BANDS[i] for i, b in enumerate(CANONICAL_BANDS) if b in accessible),
        waitlist_demand=demand,
        confirmed_seats_by_band=confirmed_band,
        remaining_seats_by_band=remaining_band,
        protected_confirmed_seats=int(protected_confirmed_seats),
        selection_budget=int(selection_budget),
        conservation_ok=bool(conserved),
        reasons=tuple(reasons),
    )


__all__ = [
    "BAND_REQUIRED_CAP_M",
    "CANONICAL_BANDS",
    "cert_accessible_bands",
    "is_certified_for_band",
    "decide_quota_reallocation",
]
