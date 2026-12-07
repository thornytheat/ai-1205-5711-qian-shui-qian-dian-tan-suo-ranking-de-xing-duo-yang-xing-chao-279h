"""Dive certification gating, OOD rejection, and stabilized scoring subpackage."""

from .contracts import (
    CERT_DEPTH_CAPS_M,
    CERT_RANK_ORDER,
    CertBatchScore,
    CertSafetyRule,
    DiveQueryBatchItem,
    DiveSiteCandidate,
    OODAssessment,
    RuleArbitrationResult,
    ScoredDiveCandidate,
)
from .service import DEFAULT_SAFETY_RULES, DiveCertScorerService, candidate_from_dict

__all__ = [
    "CERT_DEPTH_CAPS_M",
    "CERT_RANK_ORDER",
    "CertBatchScore",
    "CertSafetyRule",
    "DEFAULT_SAFETY_RULES",
    "DiveCertScorerService",
    "DiveQueryBatchItem",
    "DiveSiteCandidate",
    "OODAssessment",
    "RuleArbitrationResult",
    "ScoredDiveCandidate",
    "candidate_from_dict",
]
