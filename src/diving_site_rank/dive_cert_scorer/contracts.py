"""Public contracts for dive certification gating, OOD rejection, and batch scoring."""

from __future__ import annotations

from dataclasses import dataclass, field


CERT_DEPTH_CAPS_M: dict[str, float] = {
    "OW": 18.0,
    "AOW": 30.0,
    "DEEP": 40.0,
    "RESCUE": 40.0,
    "TECH": 65.0,
}

CERT_RANK_ORDER: dict[str, int] = {
    "OW": 1,
    "AOW": 2,
    "DEEP": 3,
    "RESCUE": 3,
    "TECH": 4,
}


@dataclass(frozen=True)
class DiveSiteCandidate:
    """Candidate dive site feature vector for certification and utility scoring."""

    site_id: str
    terrain: str
    max_depth_m: float
    min_cert_tier: str
    current_knots: float
    visibility_m: float
    water_temp_c: float
    coral_cover: float
    wreck_grade: float
    boat_minutes: float
    base_logit: float
    relevance_label: float = 0.0
    safety_margin_m: float = 2.0


@dataclass(frozen=True)
class CertSafetyRule:
    """Declarative safety or gating rule with explicit deterministic priority."""

    rule_id: str
    priority: int
    condition: str
    action: str  # "BLOCK" | "DEMOTE" | "DAMPEN" | "ALLOW"
    penalty: float = 0.0


@dataclass(frozen=True)
class RuleArbitrationResult:
    """Result of deterministic priority conflict resolution over triggered rules."""

    site_id: str
    winning_rule_id: str
    winning_action: str
    penalty_factor: float
    triggered_rules: tuple[str, ...]
    conflict_detected: bool


@dataclass(frozen=True)
class OODAssessment:
    """Out-of-distribution and physical plausibility check result for a site or query."""

    is_ood: bool
    reason_codes: tuple[str, ...]
    energy_score: float
    threshold: float


@dataclass(frozen=True)
class ScoredDiveCandidate:
    """Calibrated certification utility and probability for one candidate site."""

    site_id: str
    eligible: bool
    ood_rejected: bool
    ood_reasons: tuple[str, ...]
    winning_rule_id: str
    winning_action: str
    raw_logit: float
    calibrated_logit: float
    calibrated_prob: float
    cert_utility: float


@dataclass(frozen=True)
class DiveQueryBatchItem:
    """One query row in a padded batch with explicit candidate validity masks."""

    query_id: str
    diver_cert: str
    target_depth_m: float
    candidates: tuple[DiveSiteCandidate, ...]
    valid_mask: tuple[bool, ...]


@dataclass(frozen=True)
class CertBatchScore:
    """Batch-invariant per-query scoring output preserving mask alignment."""

    query_id: str
    diver_cert: str
    ood_query_rejected: bool
    ood_query_reasons: tuple[str, ...]
    logsumexp_value: float
    oracle_abs_error: float
    candidates: tuple[ScoredDiveCandidate, ...]
    calibration_ece: float = 0.0
    metadata: dict[str, str] = field(default_factory=dict)
