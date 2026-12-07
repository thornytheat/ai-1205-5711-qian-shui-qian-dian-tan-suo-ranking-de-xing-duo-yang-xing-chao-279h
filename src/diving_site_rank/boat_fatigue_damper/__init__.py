"""Boat fatigue damping and reverse-profile safety guard subpackage."""

from .contracts import (
    DampedDiveCandidate,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)
from .service import BoatFatigueDamperService

__all__ = [
    "BoatFatigueDamperService",
    "DampedDiveCandidate",
    "DiveSequenceCandidate",
    "DiverFatigueState",
    "FatiguePolicy",
]
