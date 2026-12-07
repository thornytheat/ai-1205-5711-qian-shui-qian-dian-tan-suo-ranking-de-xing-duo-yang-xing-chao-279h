"""Boat and depth-tier quota allocation subpackage."""

from .contracts import (
    DEPTH_BANDS,
    QuotaAllocationPlan,
    QuotaCandidate,
    QuotaRule,
    QuotaSelectionResult,
)
from .service import DEFAULT_DEPTH_BAND_WEIGHTS, DepthQuotaAllocatorService, classify_depth_band

__all__ = [
    "DEFAULT_DEPTH_BAND_WEIGHTS",
    "DEPTH_BANDS",
    "DepthQuotaAllocatorService",
    "QuotaAllocationPlan",
    "QuotaCandidate",
    "QuotaRule",
    "QuotaSelectionResult",
    "classify_depth_band",
]
