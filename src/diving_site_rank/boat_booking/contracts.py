"""Public contracts for dive-boat trip inventory, seat reservations, and quota reallocation.

The boat-booking subsystem is the operational mirror of the depth-quota ranking:
a boat trip publishes the sites it actually serves and the seats available on each
of them; confirmed receipts are immutable and protected; quota slices that a
certificate-gated diver cannot use may only be spilled to shallower bands when the
trip has no certified waiting demand for the released depth band.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..depth_quota_allocator.contracts import DEPTH_BANDS


# --- Lifecycle / decision status codes -------------------------------------

TRIP_STATUS_REGISTERED = "REGISTERED"

BOOKING_STATUS_CONFIRMED = "CONFIRMED"
BOOKING_STATUS_REJECTED = "REJECTED"
BOOKING_STATUS_WAITLISTED = "WAITLISTED"

WAITLIST_STATUS_WAITING = "WAITING"
WAITLIST_STATUS_PROMOTED = "PROMOTED"
WAITLIST_STATUS_CANCELLED = "CANCELLED"

DECISION_REALLOCATE = "REALLOCATE"
DECISION_HOLD_FOR_WAITLIST = "HOLD_FOR_WAITLIST"
DECISION_NO_RELEASE = "NO_RELEASE"

# --- Reason codes -----------------------------------------------------------

REASON_CERT_GATED_BLOCKED = "CERT_GATED_BAND_EMPTY"
REASON_PLANNED_BAND_INACCESSIBLE = "PLANNED_BAND_OUTSIDE_CERT_CAP"
REASON_NO_CERTIFIED_WAITLIST = "NO_CERTIFIED_WAITLIST_DEMAND"
REASON_WAITLIST_HOLD = "HOLD_QUOTA_FOR_CERTIFIED_WAITLIST"
REASON_CONFIRMED_PROTECTED = "CONFIRMED_BOOKINGS_PROTECTED"
REASON_DESTINATION_CAPACITY = "DESTINATION_ABSORPTION_CAPPED"
REASON_OFF_TRIP_SITE = "SITE_NOT_ON_BOAT_TRIP"
REASON_SITE_SOLD_OUT = "SITE_SEATS_EXHAUSTED"
REASON_TRIP_SOLD_OUT = "TRIP_SEATS_EXHAUSTED"
REASON_IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY_ORIGINAL_RECEIPT"


# --- Domain value objects ---------------------------------------------------


@dataclass(frozen=True)
class BoatSiteSpec:
    """One dive site served by a boat trip with its seat allocation."""

    site_id: str
    total_seats: int
    depth_band: str | None = None
    max_depth_m: float | None = None
    terrain: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BoatSiteSpec":
        return cls(
            site_id=str(raw["site_id"]),
            total_seats=int(raw.get("total_seats", raw.get("seats", 0))),
            depth_band=raw.get("depth_band") or raw.get("band"),
            max_depth_m=(
                float(raw["max_depth_m"])
                if raw.get("max_depth_m") is not None
                else (float(raw["max_depth"]) if raw.get("max_depth") is not None else None)
            ),
            terrain=raw.get("terrain"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "total_seats": self.total_seats,
            "depth_band": self.depth_band,
            "max_depth_m": self.max_depth_m,
            "terrain": self.terrain,
        }


@dataclass(frozen=True)
class BoatTripSpec:
    """A single boat sailing (船期/班次) with total capacity and per-site seats."""

    trip_id: str
    total_seats: int | None = None
    sites: tuple[BoatSiteSpec, ...] = ()
    departure_at: str | None = None
    route: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def site_seat_sum(self) -> int:
        return sum(int(s.total_seats) for s in self.sites)

    @property
    def capacity(self) -> int:
        """Physical boat capacity: explicit total_seats, otherwise sum of site seats."""
        if self.total_seats is not None:
            return max(0, int(self.total_seats))
        return self.site_seat_sum

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BoatTripSpec":
        if "trip" in raw and isinstance(raw["trip"], Mapping) and "trip_id" not in raw:
            raw = raw["trip"]
        sites_raw = raw.get("sites", raw.get("site_inventory", raw.get("inventory", ()))) or ()
        sites = tuple(BoatSiteSpec.from_dict(item) for item in sites_raw)
        total = raw.get("total_seats", raw.get("capacity", raw.get("seats")))
        return cls(
            trip_id=str(raw["trip_id"]),
            total_seats=(int(total) if total is not None else None),
            sites=sites,
            departure_at=raw.get("departure_at") or raw.get("sailing_date"),
            route=raw.get("route"),
            metadata=dict(raw.get("metadata", {}) or {}),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_id": self.trip_id,
            "total_seats": self.capacity,
            "sites": [s.to_dict() for s in self.sites],
            "departure_at": self.departure_at,
            "route": self.route,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class BookingRequest:
    """Idempotent seat confirmation request for one diver on one boat trip."""

    idempotency_key: str
    trip_id: str
    diver_id: str
    site_id: str | None = None
    depth_band: str | None = None
    seats: int = 1
    diver_cert: str = "AOW"
    request_id: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "BookingRequest":
        # Accept the common idempotency-key aliases used by client retries.
        key = (
            raw.get("idempotency_key")
            or raw.get("idempotencyKey")
            or raw.get("request_id")
            or raw.get("client_token")
            or raw.get("token")
            or raw.get("booking_key")
        )
        if not key:
            raise ValueError("Booking request requires an idempotency key (idempotency_key)")
        return cls(
            idempotency_key=str(key),
            trip_id=str(raw["trip_id"]),
            diver_id=str(raw.get("diver_id") or raw.get("diver") or "diver_unknown"),
            site_id=(str(raw["site_id"]) if raw.get("site_id") else None),
            depth_band=(str(raw["depth_band"]) if raw.get("depth_band") else raw.get("band")),
            seats=max(1, int(raw.get("seats", 1))),
            diver_cert=str(raw.get("diver_cert", raw.get("cert", "AOW"))).upper(),
            request_id=(str(raw["request_id"]) if raw.get("request_id") else None),
        )

    def fingerprint_payload(self) -> dict[str, Any]:
        """Canonical fields that must match when an idempotency key is replayed."""
        return {
            "trip_id": self.trip_id,
            "diver_id": self.diver_id,
            "site_id": self.site_id,
            "depth_band": self.depth_band,
            "seats": self.seats,
            "diver_cert": self.diver_cert,
        }


@dataclass(frozen=True)
class BookingReceipt:
    """Immutable confirmation receipt returned on first confirm and on every replay."""

    receipt_id: str
    idempotency_key: str
    trip_id: str
    diver_id: str
    diver_cert: str
    site_id: str | None
    depth_band: str | None
    seats: int
    status: str
    created_at: str
    payload_hash: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "booking_id": self.receipt_id,  # friendly alias for clients
            "idempotency_key": self.idempotency_key,
            "trip_id": self.trip_id,
            "diver_id": self.diver_id,
            "diver_cert": self.diver_cert,
            "site_id": self.site_id,
            "depth_band": self.depth_band,
            "seats": self.seats,
            "status": self.status,
            "created_at": self.created_at,
            "payload_hash": self.payload_hash,
        }


@dataclass(frozen=True)
class BookingOutcome:
    """Result of a submit-style booking call (capacity rejections are outcomes, not raises)."""

    accepted: bool
    status: str
    receipt: BookingReceipt | None
    replayed: bool
    reason_code: str | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "status": self.status,
            "replayed": self.replayed,
            "reason_code": self.reason_code,
            "message": self.message,
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
        }


@dataclass(frozen=True)
class SiteAvailability:
    """Live seat accounting for one trip site."""

    site_id: str
    depth_band: str
    total_seats: int
    booked_seats: int
    remaining_seats: int

    @property
    def bookable(self) -> bool:
        return self.remaining_seats > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_id": self.site_id,
            "depth_band": self.depth_band,
            "total_seats": self.total_seats,
            "booked_seats": self.booked_seats,
            "remaining_seats": self.remaining_seats,
            "bookable": self.bookable,
        }


@dataclass(frozen=True)
class BoatAvailability:
    """Snapshot of a trip's bookable sites, seats, and certified waitlist demand."""

    trip_id: str
    total_seats: int
    booked_seats: int
    remaining_seats: int
    sites: tuple[SiteAvailability, ...]
    by_band: dict[str, dict[str, int]]
    waitlist_demand: dict[str, int]

    def site_map(self) -> dict[str, SiteAvailability]:
        return {s.site_id: s for s in self.sites}

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_id": self.trip_id,
            "total_seats": self.total_seats,
            "booked_seats": self.booked_seats,
            "remaining_seats": self.remaining_seats,
            "sites": [s.to_dict() for s in self.sites],
            "by_band": {band: dict(stats) for band, stats in self.by_band.items()},
            "waitlist_demand": dict(self.waitlist_demand),
        }


@dataclass(frozen=True)
class WaitlistEntry:
    """A certified diver waiting for a depth-band seat on a trip."""

    waitlist_id: int
    trip_id: str
    diver_id: str
    diver_cert: str
    depth_band: str
    site_id: str | None
    status: str
    position: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "waitlist_id": self.waitlist_id,
            "trip_id": self.trip_id,
            "diver_id": self.diver_id,
            "diver_cert": self.diver_cert,
            "depth_band": self.depth_band,
            "site_id": self.site_id,
            "status": self.status,
            "position": self.position,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class QuotaTransfer:
    """One deterministic slot movement from a blocked band to an absorbing band."""

    from_band: str
    to_band: str
    slots: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "from_band": self.from_band,
            "to_band": self.to_band,
            "slots": self.slots,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class QuotaReallocationDecision:
    """Boat-aware decision on whether blocked depth quota may be spilled to shallower bands."""

    trip_id: str
    diver_cert: str
    decision: str
    planned_quota: dict[str, int]
    effective_quota: dict[str, int]
    released_quota: dict[str, int]
    held_quota: dict[str, int]
    unabsorbed_quota: dict[str, int]
    transfers: tuple[QuotaTransfer, ...]
    blocked_bands: tuple[str, ...]
    cert_blocked_bands: tuple[str, ...]
    accessible_bands: tuple[str, ...]
    waitlist_demand: dict[str, int]
    confirmed_seats_by_band: dict[str, int]
    remaining_seats_by_band: dict[str, int]
    protected_confirmed_seats: int
    selection_budget: int
    conservation_ok: bool
    reasons: tuple[str, ...]

    @property
    def allows_spillover(self) -> bool:
        """True when blocked quota was actually released/moved to shallower bands."""
        return self.decision == DECISION_REALLOCATE and sum(self.released_quota.values()) > 0

    @property
    def holds_for_waitlist(self) -> bool:
        """True when at least one blocked band's quota is reserved for certified waiters."""
        return sum(self.held_quota.values()) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_id": self.trip_id,
            "diver_cert": self.diver_cert,
            "decision": self.decision,
            "planned_quota": dict(self.planned_quota),
            "effective_quota": dict(self.effective_quota),
            "released_quota": dict(self.released_quota),
            "held_quota": dict(self.held_quota),
            "unabsorbed_quota": dict(self.unabsorbed_quota),
            "transfers": [t.to_dict() for t in self.transfers],
            "blocked_bands": list(self.blocked_bands),
            "cert_blocked_bands": list(self.cert_blocked_bands),
            "accessible_bands": list(self.accessible_bands),
            "waitlist_demand": dict(self.waitlist_demand),
            "confirmed_seats_by_band": dict(self.confirmed_seats_by_band),
            "remaining_seats_by_band": dict(self.remaining_seats_by_band),
            "protected_confirmed_seats": self.protected_confirmed_seats,
            "selection_budget": self.selection_budget,
            "conservation_ok": self.conservation_ok,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class BoatSlateReconciliation:
    """Result of reconciling a ranked candidate pool against one boat trip."""

    trip_id: str
    availability: BoatAvailability
    decision: QuotaReallocationDecision
    selected_site_ids: tuple[str, ...]
    excluded_off_trip: tuple[str, ...]
    excluded_sold_out: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "trip_id": self.trip_id,
            "availability": self.availability.to_dict(),
            "decision": self.decision.to_dict(),
            "selected_site_ids": list(self.selected_site_ids),
            "excluded_off_trip": list(self.excluded_off_trip),
            "excluded_sold_out": list(self.excluded_sold_out),
        }


# --- Typed errors -----------------------------------------------------------


class BoatBookingError(Exception):
    """Base class for boat-booking domain errors with an HTTP mapping."""

    code = "boat_booking_error"
    http_status = 400

    def __init__(self, message: str, *, code: str | None = None, details: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.details: dict[str, Any] = dict(details or {})


class BoatTripNotFoundError(BoatBookingError):
    code = "boat_trip_not_found"
    http_status = 404


class BoatSiteNotRegisteredError(BoatBookingError):
    code = "boat_site_not_registered"
    http_status = 422


class SeatCapacityExhaustedError(BoatBookingError):
    code = "booking_sold_out"
    http_status = 409


class CertEligibilityError(BoatBookingError):
    code = "cert_not_eligible_for_site"
    http_status = 422


class IdempotencyConflictError(BoatBookingError):
    code = "idempotency_key_payload_mismatch"
    http_status = 409


class InvalidBoatTripError(BoatBookingError):
    code = "invalid_boat_trip"
    http_status = 422


__all__ = [
    "DEPTH_BANDS",
    "TRIP_STATUS_REGISTERED",
    "BOOKING_STATUS_CONFIRMED",
    "BOOKING_STATUS_REJECTED",
    "BOOKING_STATUS_WAITLISTED",
    "WAITLIST_STATUS_WAITING",
    "WAITLIST_STATUS_PROMOTED",
    "WAITLIST_STATUS_CANCELLED",
    "DECISION_REALLOCATE",
    "DECISION_HOLD_FOR_WAITLIST",
    "DECISION_NO_RELEASE",
    "REASON_CERT_GATED_BLOCKED",
    "REASON_PLANNED_BAND_INACCESSIBLE",
    "REASON_NO_CERTIFIED_WAITLIST",
    "REASON_WAITLIST_HOLD",
    "REASON_CONFIRMED_PROTECTED",
    "REASON_DESTINATION_CAPACITY",
    "REASON_OFF_TRIP_SITE",
    "REASON_SITE_SOLD_OUT",
    "REASON_TRIP_SOLD_OUT",
    "REASON_IDEMPOTENT_REPLAY",
    "BoatSiteSpec",
    "BoatTripSpec",
    "BookingRequest",
    "BookingReceipt",
    "BookingOutcome",
    "SiteAvailability",
    "BoatAvailability",
    "WaitlistEntry",
    "QuotaTransfer",
    "QuotaReallocationDecision",
    "BoatSlateReconciliation",
    "BoatBookingError",
    "BoatTripNotFoundError",
    "BoatSiteNotRegisteredError",
    "SeatCapacityExhaustedError",
    "CertEligibilityError",
    "IdempotencyConflictError",
    "InvalidBoatTripError",
]
