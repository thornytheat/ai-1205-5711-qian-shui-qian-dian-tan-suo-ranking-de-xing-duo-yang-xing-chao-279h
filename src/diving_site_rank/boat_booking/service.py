"""Public service facade for dive-boat reservation and boat-aware quota reallocation.

Usage sketch::

    svc = BoatBookingService(state_dir="/tmp/diving_rank")
    svc.register_trip({"trip_id": "boat-1", "total_seats": 10,
                       "sites": [{"site_id": "site_a", "seats": 4, "depth_band": "deep_30_40m"}]})
    receipt = svc.confirm_booking({"idempotency_key": "k1", "trip_id": "boat-1",
                                   "diver_id": "d1", "site_id": "site_a", "diver_cert": "DEEP"})
    # Retrying with the same key returns the identical original receipt.
    again = svc.confirm_booking({"idempotency_key": "k1", ...})

The service is safe to share across ThreadingHTTPServer worker threads: a
process-wide re-entrant lock serialises read-modify-write sections and the SQLite
``BEGIN IMMEDIATE`` conditional updates provide the cross-thread/cross-process
last-seat guarantee.
"""

from __future__ import annotations

import threading
from collections import Counter
from typing import Any, Mapping, Sequence

from ..core.marine_store import MarineSQLiteStore
from ..depth_quota_allocator.contracts import QuotaCandidate
from ..depth_quota_allocator.depth_quota import classify_depth_band, hamilton_largest_remainder, select_sites_under_quotas
from ..dive_cert_scorer.contracts import CERT_DEPTH_CAPS_M
from .booking_store import BoatBookingRepository
from .contracts import (
    BOOKING_STATUS_CONFIRMED,
    BOOKING_STATUS_REJECTED,
    WAITLIST_STATUS_WAITING,
    BoatAvailability,
    BoatBookingError,
    BoatTripSpec,
    BookingOutcome,
    BookingReceipt,
    BookingRequest,
    QuotaReallocationDecision,
    SiteAvailability,
    WaitlistEntry,
)
from .quota_reallocation import cert_accessible_bands, decide_quota_reallocation


class BoatBookingService:
    """Facade for boat trip inventory, atomic idempotent bookings, waitlist, and reallocation."""

    def __init__(
        self,
        *,
        store: MarineSQLiteStore | None = None,
        state_dir: str | None = None,
        db_filename: str = "diving_rank.db",
        cert_caps: Mapping[str, float] | None = None,
    ) -> None:
        self.store = store or MarineSQLiteStore(state_dir=state_dir, db_filename=db_filename)
        self.repo = BoatBookingRepository(self.store)
        self.cert_caps = dict(cert_caps or CERT_DEPTH_CAPS_M)
        self._lock = threading.RLock()
        # Telemetry useful for tests/ops.
        self.booking_attempts = 0
        self.idempotent_replays = 0
        self.sold_out_rejections = 0

    # --- Trip registration & availability ----------------------------------

    def register_trip(self, trip: BoatTripSpec | Mapping[str, Any]) -> BoatTripSpec:
        """Register or upsert a boat trip with per-site seat inventory."""
        spec = trip if isinstance(trip, BoatTripSpec) else BoatTripSpec.from_dict(trip)
        with self._lock:
            return self.repo.upsert_trip(spec)

    #: Friendly alias for callers that prefer the reservation vocabulary.
    register_boat_trip = register_trip
    create_trip = register_trip
    upsert_trip = register_trip
    add_trip = register_trip

    def get_trip_spec(self, trip_id: str) -> BoatTripSpec:
        with self._lock:
            return self.repo.require_trip_spec(str(trip_id))

    get_trip = get_trip_spec

    def trip_exists(self, trip_id: str) -> bool:
        with self._lock:
            return self.repo.get_trip_spec(str(trip_id)) is not None

    def list_trips(self, limit: int = 200) -> list[BoatAvailability]:
        """Return availability snapshots for all registered trips, newest first."""
        with self._lock:
            trip_ids = self.repo.list_trip_ids(limit=limit)
        return [self.availability(trip_id) for trip_id in trip_ids]

    def availability(self, trip_id: str) -> BoatAvailability:
        """Return a live seat snapshot with per-site and per-band accounting."""
        trip_id = str(trip_id)
        with self._lock:
            trip_row = self.repo.get_trip_row(trip_id)
            if trip_row is None:
                from .contracts import BoatTripNotFoundError

                raise BoatTripNotFoundError(f"boat trip {trip_id!r} is not registered")
            rows = self.repo.get_inventory_rows(trip_id)
            demand = self.waitlist_demand(trip_id)

            sites: list[SiteAvailability] = []
            band_stats: dict[str, dict[str, int]] = {}
            for row in rows:
                band = str(row["depth_band"])
                total = int(row["total_seats"])
                booked = int(row["booked_seats"])
                remaining = max(0, total - booked)
                sites.append(
                    SiteAvailability(
                        site_id=str(row["site_id"]),
                        depth_band=band,
                        total_seats=total,
                        booked_seats=booked,
                        remaining_seats=remaining,
                    )
                )
                stats = band_stats.setdefault(band, {"total_seats": 0, "booked_seats": 0, "remaining_seats": 0})
                stats["total_seats"] += total
                stats["booked_seats"] += booked
                stats["remaining_seats"] += remaining

            total_capacity = int(trip_row["total_seats"])
            total_booked = int(trip_row["booked_seats"])
            return BoatAvailability(
                trip_id=trip_id,
                total_seats=total_capacity,
                booked_seats=total_booked,
                remaining_seats=max(0, total_capacity - total_booked),
                sites=tuple(sorted(sites, key=lambda s: s.site_id)),
                by_band={b: band_stats[b] for b in sorted(band_stats)},
                waitlist_demand=demand,
            )

    get_availability = availability
    trip_availability = availability
    get_trip_availability = availability
    boat_availability = availability

    # --- Booking ------------------------------------------------------------

    def confirm_booking_with_replay(
        self, request: BookingRequest | Mapping[str, Any]
    ) -> tuple[BookingReceipt, bool]:
        """Confirm a seat and return ``(receipt, replayed)``.

        ``replayed=True`` means an existing receipt for the same idempotency key
        was returned verbatim and no inventory was consumed.
        """
        req = request if isinstance(request, BookingRequest) else BookingRequest.from_dict(request)
        self.booking_attempts += 1

        cert_ok = True
        required_cap: float | None = None
        if req.site_id is not None:
            spec = self.repo.get_trip_spec(req.trip_id)
            site_band: str | None = None
            if spec is not None:
                for site in spec.sites:
                    if site.site_id == req.site_id:
                        site_band = site.depth_band
                        break
            if site_band is None and req.depth_band:
                site_band = req.depth_band
            if site_band is not None:
                accessible = cert_accessible_bands(req.diver_cert, self.cert_caps)
                if site_band not in accessible:
                    cert_ok = False
                    required_cap = float(
                        {
                            "shallow_0_18m": 18.0,
                            "mid_18_30m": 30.0,
                            "deep_30_40m": 40.0,
                            "tech_40m_plus": 65.0,
                        }.get(site_band, 0.0)
                    )

        with self._lock:
            receipt, replayed = self.repo.confirm_booking_atomic(
                req, cert_eligible=cert_ok, required_band_cap=required_cap
            )
        if replayed:
            self.idempotent_replays += 1
        return receipt, replayed

    def confirm_booking(self, request: BookingRequest | Mapping[str, Any]) -> BookingReceipt:
        """Atomically confirm one seat; retries with the same key return the original receipt."""
        receipt, _replayed = self.confirm_booking_with_replay(request)
        return receipt

    reserve_seat = confirm_booking
    book_seat = confirm_booking
    create_booking = confirm_booking
    make_booking = confirm_booking
    add_booking = confirm_booking
    place_booking = confirm_booking
    reserve_boat_seat = confirm_booking
    reserve = confirm_booking
    book = confirm_booking

    def submit_booking(self, request: BookingRequest | Mapping[str, Any]) -> BookingOutcome:
        """Submit a booking and return an outcome instead of raising on sold-out capacity.

        Trip-not-found, validation, and idempotency-payload conflicts still raise
        typed ``BoatBookingError`` subclasses.
        """
        try:
            receipt, replayed = self.confirm_booking_with_replay(request)
        except Exception as exc:  # capacity rejection is a normal business outcome
            from .contracts import SeatCapacityExhaustedError

            if isinstance(exc, SeatCapacityExhaustedError):
                self.sold_out_rejections += 1
                return BookingOutcome(
                    accepted=False,
                    status=BOOKING_STATUS_REJECTED,
                    receipt=None,
                    replayed=False,
                    reason_code=exc.code,
                    message=str(exc),
                )
            raise
        return BookingOutcome(
            accepted=True,
            status=BOOKING_STATUS_CONFIRMED,
            receipt=receipt,
            replayed=replayed,
        )

    def get_receipt(
        self,
        *,
        idempotency_key: str | None = None,
        receipt_id: str | None = None,
    ) -> BookingReceipt | None:
        with self._lock:
            if idempotency_key is not None:
                return self.repo.find_receipt_by_key(str(idempotency_key))
            if receipt_id is not None:
                return self.repo.find_receipt_by_id(str(receipt_id))
            raise ValueError("Provide idempotency_key or receipt_id")

    def list_bookings(
        self,
        *,
        trip_id: str | None = None,
        diver_id: str | None = None,
        limit: int = 200,
    ) -> list[BookingReceipt]:
        with self._lock:
            return self.repo.list_receipts(trip_id=trip_id, diver_id=diver_id, limit=limit)

    # --- Waitlist -----------------------------------------------------------

    def join_waitlist(
        self,
        *,
        trip_id: str,
        diver_id: str,
        diver_cert: str,
        depth_band: str,
        site_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WaitlistEntry:
        with self._lock:
            return self.repo.add_waitlist(
                trip_id=str(trip_id),
                diver_id=str(diver_id),
                diver_cert=str(diver_cert).upper(),
                depth_band=str(depth_band),
                site_id=(str(site_id) if site_id else None),
                idempotency_key=(str(idempotency_key) if idempotency_key else None),
            )

    def add_waitlist_entry(self, raw: Mapping[str, Any]) -> WaitlistEntry:
        """Dict-friendly waitlist insertion (accepts the same JSON shape as the API)."""
        return self.join_waitlist(
            trip_id=str(raw["trip_id"]),
            diver_id=str(raw.get("diver_id") or raw.get("diver") or "diver_unknown"),
            diver_cert=str(raw.get("diver_cert", raw.get("cert", "AOW"))).upper(),
            depth_band=str(raw["depth_band"]),
            site_id=raw.get("site_id"),
            idempotency_key=raw.get("idempotency_key"),
        )

    def list_waitlist(
        self,
        *,
        trip_id: str | None = None,
        depth_band: str | None = None,
        status: str | None = WAITLIST_STATUS_WAITING,
        limit: int = 500,
    ) -> list[WaitlistEntry]:
        with self._lock:
            return self.repo.list_waitlist(
                trip_id=trip_id, depth_band=depth_band, status=status, limit=limit
            )

    def waitlist_demand(self, trip_id: str, *, certified_only: bool = True) -> dict[str, int]:
        """Count waiting divers per depth band.

        With ``certified_only=True`` (the reallocation safety gate) only waiters
        whose certification legally covers the band are counted; an OW diver
        waiting for a deep band is not a deep-certified demand and must not block
        the release of deep quota.
        """
        entries = self.list_waitlist(trip_id=trip_id)
        demand: Counter[str] = Counter()
        for entry in entries:
            if certified_only and not cert_accessible_bands(entry.diver_cert, self.cert_caps):
                continue
            if certified_only and entry.depth_band not in cert_accessible_bands(
                entry.diver_cert, self.cert_caps
            ):
                continue
            demand[entry.depth_band] += 1
        return {band: int(count) for band, count in sorted(demand.items())}

    # --- Quota reallocation -------------------------------------------------

    def decide_quota_reallocation(
        self,
        *,
        trip_id: str,
        diver_cert: str,
        planned_quota: Mapping[str, int],
        candidate_bands: Sequence[str] = (),
        eligible_bands: Sequence[str] = (),
        eligible_site_counts: Mapping[str, int] | None = None,
        destination_weights: Mapping[str, float] | None = None,
        waitlist_demand_override: Mapping[str, int] | None = None,
        confirmed_seats_by_band: Mapping[str, int] | None = None,
        remaining_seats_by_band: Mapping[str, int] | None = None,
        protected_confirmed_seats: int | None = None,
    ) -> QuotaReallocationDecision:
        """Gather the trip's live booking state and run the pure reallocation decision.

        Booking snapshots are read from the persisted trip; callers may pass
        explicit band snapshots (e.g. for a capacity-only trip or a dry-run) via
        the ``*_override`` / band mapping parameters.
        """
        trip_id = str(trip_id)
        availability = self.availability(trip_id)
        return decide_quota_reallocation(
            trip_id=trip_id,
            diver_cert=diver_cert,
            planned_quota=planned_quota,
            candidate_bands=candidate_bands,
            eligible_bands=eligible_bands,
            eligible_site_counts=eligible_site_counts,
            waitlist_demand=(
                dict(waitlist_demand_override)
                if waitlist_demand_override is not None
                else availability.waitlist_demand
            ),
            confirmed_seats_by_band=(
                dict(confirmed_seats_by_band)
                if confirmed_seats_by_band is not None
                else {band: int(stats["booked_seats"]) for band, stats in availability.by_band.items()}
            ),
            remaining_seats_by_band=(
                dict(remaining_seats_by_band)
                if remaining_seats_by_band is not None
                else {band: int(stats["remaining_seats"]) for band, stats in availability.by_band.items()}
            ),
            protected_confirmed_seats=(
                int(protected_confirmed_seats)
                if protected_confirmed_seats is not None
                else int(availability.booked_seats)
            ),
            destination_weights=destination_weights,
            cert_caps=self.cert_caps,
        )

    reallocate_quota = decide_quota_reallocation

    def reconcile_slate(
        self,
        *,
        trip_id: str,
        diver_cert: str,
        candidates: Sequence[QuotaCandidate | Mapping[str, Any]],
        top_k: int,
        weights: Mapping[str, float] | None = None,
    ):
        """High-level boat-aware reconciliation used by the pipeline and standalone callers.

        Filters candidates to sites the trip actually serves with positive
        remaining seats, computes a Hamilton plan for the slate budget, applies
        the waitlist/booking-aware reallocation decision, and selects sites under
        the effective quotas.
        """
        from .contracts import BoatSlateReconciliation

        normalized: list[QuotaCandidate] = []
        for cand in candidates:
            if isinstance(cand, QuotaCandidate):
                normalized.append(cand)
            else:
                band = cand.get("depth_band") or classify_depth_band(float(cand.get("max_depth_m", 0.0)))
                normalized.append(
                    QuotaCandidate(
                        site_id=str(cand["site_id"]),
                        depth_band=str(band),
                        terrain=str(cand.get("terrain", "coral_reef")),
                        score=float(cand.get("score", cand.get("relevance_score", 0.0))),
                    )
                )

        availability = self.availability(trip_id)
        site_map = availability.site_map()
        accessible = cert_accessible_bands(diver_cert, self.cert_caps)
        on_trip: list[QuotaCandidate] = []
        excluded_off_trip: list[str] = []
        excluded_sold_out: list[str] = []
        for cand in normalized:
            spot = site_map.get(cand.site_id)
            if spot is None:
                excluded_off_trip.append(cand.site_id)
            elif spot.remaining_seats <= 0:
                excluded_sold_out.append(cand.site_id)
            elif cand.depth_band not in accessible:
                # Certification gate (same stage as the ranking pipeline): the
                # diver cannot legally use this band, so it never enters the
                # selectable pool; the decision records it as cert-blocked.
                continue
            else:
                on_trip.append(cand)

        budget = min(int(top_k), len(on_trip), max(0, availability.remaining_seats))
        active_weights = dict(weights or {
            "shallow_0_18m": 0.35,
            "mid_18_30m": 0.35,
            "deep_30_40m": 0.20,
            "tech_40m_plus": 0.10,
        })
        planned, _remainders = hamilton_largest_remainder(active_weights, total_slots=max(0, budget))
        candidate_bands = {c.depth_band for c in normalized}
        eligible_bands = {c.depth_band for c in on_trip}
        site_counts = Counter(c.depth_band for c in on_trip)
        decision = self.decide_quota_reallocation(
            trip_id=trip_id,
            diver_cert=diver_cert,
            planned_quota=planned,
            candidate_bands=candidate_bands,
            eligible_bands=eligible_bands,
            eligible_site_counts=dict(site_counts),
            destination_weights=active_weights,
        )
        selected = select_sites_under_quotas(
            on_trip, decision.effective_quota, total_slots=decision.selection_budget
        )
        return BoatSlateReconciliation(
            trip_id=trip_id,
            availability=availability,
            decision=decision,
            selected_site_ids=tuple(selected),
            excluded_off_trip=tuple(excluded_off_trip),
            excluded_sold_out=tuple(excluded_sold_out),
        )

    def stats(self) -> dict[str, int]:
        """Return booking telemetry counters."""
        return {
            "booking_attempts": self.booking_attempts,
            "idempotent_replays": self.idempotent_replays,
            "sold_out_rejections": self.sold_out_rejections,
        }


__all__ = ["BoatBookingService"]
