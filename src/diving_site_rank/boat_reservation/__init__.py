"""Compatibility alias package for the boat reservation (潜船约位) subsystem.

The canonical implementation lives in :mod:`diving_site_rank.boat_booking`;
this package re-exports its public API so callers using the ``reservation``
vocabulary have a stable import surface.
"""

from ..boat_booking import *  # noqa: F401,F403
from ..boat_booking import (  # noqa: F401
    BoatAvailability,
    BoatBookingError,
    BoatBookingRepository,
    BoatBookingService,
    BoatReservationRepository,
    BoatReservationService,
    BoatSeatBookingService,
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
    cert_accessible_bands,
    decide_quota_reallocation,
    is_certified_for_band,
)

__all__ = [
    "BoatBookingService",
    "BoatReservationService",
    "BoatSeatBookingService",
    "BoatBookingRepository",
    "BoatReservationRepository",
    "decide_quota_reallocation",
    "cert_accessible_bands",
    "is_certified_for_band",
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
    "BoatBookingError",
    "BoatTripNotFoundError",
    "BoatSiteNotRegisteredError",
    "SeatCapacityExhaustedError",
    "CertEligibilityError",
    "IdempotencyConflictError",
    "InvalidBoatTripError",
]
