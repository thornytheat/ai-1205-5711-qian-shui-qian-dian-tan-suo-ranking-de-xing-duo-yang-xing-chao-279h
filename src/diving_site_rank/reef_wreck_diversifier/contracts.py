"""Public contracts for terrain sliding-window diversity, MMR reranking, and NDCG/ILD."""

from __future__ import annotations

from dataclasses import dataclass


MARINE_TERRAINS: tuple[str, ...] = (
    "coral_reef",
    "wreck",
    "wall",
    "drift",
    "cave_cenote",
)


@dataclass(frozen=True)
class TerrainCandidate:
    """Candidate dive site representation for MMR and sliding-window terrain diversification."""

    site_id: str
    terrain: str
    max_depth_m: float
    current_knots: float
    effective_visibility_m: float
    relevance_score: float
    ground_truth_grade: float = 0.0


@dataclass(frozen=True)
class DiversifiedSlot:
    """One ranked dive site after MMR and sliding-window terrain penalty."""

    rank: int
    site_id: str
    terrain: str
    relevance_score: float
    mmr_score: float
    window_penalty: float
    max_pair_similarity: float


@dataclass(frozen=True)
class RankingQualityReport:
    """Safe evaluation metrics guarding against empty-relevant-site zero division."""

    status: str  # "OK" | "EMPTY_RELEVANT_SET" | "EMPTY_SLATE"
    ndcg_at_k: float
    ild_score: float
    terrain_entropy: float
    unique_terrains: int
    empty_relevant_count: int
    evaluated_k: int


@dataclass(frozen=True)
class DiversificationOutput:
    """Complete output of terrain MMR reranking and diversity quality metrics."""

    ranked_slots: tuple[DiversifiedSlot, ...]
    quality: RankingQualityReport
    edition_id: str
    config_hash: str
    similarity_cache_hit: bool
