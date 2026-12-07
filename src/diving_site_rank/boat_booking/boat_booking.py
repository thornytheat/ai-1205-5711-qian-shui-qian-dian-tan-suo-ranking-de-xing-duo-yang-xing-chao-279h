"""Core boat-booking logic module (compatibility facade).

The canonical implementation is split across :mod:`diving_site_rank.boat_booking.contracts`,
:mod:`...booking_store`, :mod:`...quota_reallocation`, and :mod:`...service`.
This module re-exports the public surface so callers following the
``<subsystem>/<subsystem>.py`` layout convention (e.g.
``depth_quota_allocator/depth_quota.py``) can import the booking engine and
service from here.
"""

from __future__ import annotations

from .booking_store import BoatBookingRepository, payload_fingerprint
from .contracts import (
    BOOKING_STATUS_CONFIRMED,
    BOOKING_STATUS_REJECTED,
    BOOKING_STATUS_WAITLISTED,
    DECISION_HOLD_FOR_WAITLIST,
    DECISION_NO_RELEASE,
    DECISION_REALLOCATE,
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
from .quota_reallocation import (
    BAND_REQUIRED_CAP_M,
    CANONICAL_BANDS,
    cert_accessible_bands,
    decide_quota_reallocation,
    is_certified_for_band,
)
from ..depth_quota_allocator.contracts import QuotaCandidate
from .service import BoatBookingService

__all__ = [
    "BoatBookingService",
    "BoatBookingRepository",
    "BoatBookingError",
    "BoatTripSpec",
    "BoatSiteSpec",
    "BoatAvailability",
    "SiteAvailability",
    "BookingRequest",
    "BookingReceipt",
    "BookingOutcome",
    "WaitlistEntry",
    "QuotaTransfer",
    "QuotaReallocationDecision",
    "BoatSlateReconciliation",
    "QuotaCandidate",
    "BoatTripNotFoundError",
    "BoatSiteNotRegisteredError",
    "SeatCapacityExhaustedError",
    "CertEligibilityError",
    "IdempotencyConflictError",
    "InvalidBoatTripError",
    "decide_quota_reallocation",
    "cert_accessible_bands",
    "is_certified_for_band",
    "payload_fingerprint",
    "CANONICAL_BANDS",
    "BAND_REQUIRED_CAP_M",
    "BOOKING_STATUS_CONFIRMED",
    "BOOKING_STATUS_REJECTED",
    "BOOKING_STATUS_WAITLISTED",
    "DECISION_REALLOCATE",
    "DECISION_HOLD_FOR_WAITLIST",
    "DECISION_NO_RELEASE",
]
