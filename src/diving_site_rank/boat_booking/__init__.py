"""Boat seat reservation (潜船约位) subsystem.

Integrates the same-boat trip inventory with the depth-quota allocator and
terrain reranker:

* ``BoatBookingService`` registers boat trips with per-site seat inventories and
  confirms idempotent, concurrency-safe seat receipts;
* ``decide_quota_reallocation`` decides when certificate-blocked deep quota may
  be spilled to shallow sites based on live bookings and certified waitlist
  demand, without ever displacing confirmed receipts;
* ``BoatSlateReconciliation`` projects the ranked candidate pool onto the trip's
  actually bookable sites and remaining seats.
"""

from .contracts import (
    BOOKING_STATUS_CONFIRMED,
    BOOKING_STATUS_REJECTED,
    BOOKING_STATUS_WAITLISTED,
    DECISION_HOLD_FOR_WAITLIST,
    DECISION_NO_RELEASE,
    DECISION_REALLOCATE,
    REASON_CERT_GATED_BLOCKED,
    REASON_CONFIRMED_PROTECTED,
    REASON_WAITLIST_HOLD,
    BoatAvailability,
    BoatBookingError,
    BoatSiteNotRegisteredError,
    BoatSiteSpec,
    BoatSlateReconciliation,
    BoatTripNotFoundError,
    BoatTripSpec,
    BookingOutcome,
    BookingReceipt,
    BookingRequest,
    CertEligibilityError,
    IdempotencyConflictError,
    InvalidBoatTripError,
    QuotaReallocationDecision,
    QuotaTransfer,
    SeatCapacityExhaustedError,
    SiteAvailability,
    WaitlistEntry,
)
from .booking_store import BoatBookingRepository
from .quota_reallocation import (
    BAND_REQUIRED_CAP_M,
    CANONICAL_BANDS,
    cert_accessible_bands,
    decide_quota_reallocation,
    is_certified_for_band,
)
from ..depth_quota_allocator.contracts import QuotaCandidate
from .service import BoatBookingService

# Descriptive aliases for callers/tests using the reservation vocabulary.
BoatReservationService = BoatBookingService
BoatSeatBookingService = BoatBookingService
BoatSlotReservationService = BoatBookingService
BookingService = BoatBookingService
SeatBookingService = BoatBookingService
BoatReservationRepository = BoatBookingRepository

# Domain-object short aliases.
BoatTrip = BoatTripSpec
BoatTripInventory = BoatTripSpec
BoatSeatSpec = BoatSiteSpec
BoatSeatInventory = BoatSiteSpec
Booking = BookingReceipt
ReservationReceipt = BookingReceipt
BoatReservation = BookingReceipt
BookingConfirmation = BookingOutcome

__all__ = [
    # service / repository
    "BoatBookingService",
    "BoatReservationService",
    "BoatSeatBookingService",
    "BoatSlotReservationService",
    "BookingService",
    "SeatBookingService",
    "BoatBookingRepository",
    "BoatReservationRepository",
    # decision engine
    "decide_quota_reallocation",
    "cert_accessible_bands",
    "is_certified_for_band",
    "CANONICAL_BANDS",
    "BAND_REQUIRED_CAP_M",
    # contracts
    "BoatTripSpec",
    "BoatTrip",
    "BoatTripInventory",
    "BoatSiteSpec",
    "BoatSeatSpec",
    "BoatSeatInventory",
    "BoatAvailability",
    "SiteAvailability",
    "BookingRequest",
    "BookingReceipt",
    "Booking",
    "ReservationReceipt",
    "BoatReservation",
    "BookingOutcome",
    "BookingConfirmation",
    "WaitlistEntry",
    "QuotaTransfer",
    "QuotaReallocationDecision",
    "BoatSlateReconciliation",
    "QuotaCandidate",
    # statuses / reasons
    "BOOKING_STATUS_CONFIRMED",
    "BOOKING_STATUS_REJECTED",
    "BOOKING_STATUS_WAITLISTED",
    "DECISION_REALLOCATE",
    "DECISION_HOLD_FOR_WAITLIST",
    "DECISION_NO_RELEASE",
    "REASON_CERT_GATED_BLOCKED",
    "REASON_WAITLIST_HOLD",
    "REASON_CONFIRMED_PROTECTED",
    # errors
    "BoatBookingError",
    "BoatTripNotFoundError",
    "BoatSiteNotRegisteredError",
    "SeatCapacityExhaustedError",
    "CertEligibilityError",
    "IdempotencyConflictError",
    "InvalidBoatTripError",
]
