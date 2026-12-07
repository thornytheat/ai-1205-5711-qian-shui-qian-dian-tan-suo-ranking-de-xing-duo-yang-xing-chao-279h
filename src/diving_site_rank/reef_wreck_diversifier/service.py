"""Public service facade for terrain MMR diversification and policy-cached similarity."""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

from .contracts import DiversificationOutput, TerrainCandidate
from .terrain_mmr import build_similarity_matrix, evaluate_ranking_quality, mmr_diversify_sites


class ReefWreckDiversifierService:
    """Diversifies dive site slates across coral, wreck, wall, drift, and cave terrains."""

    def __init__(
        self,
        *,
        mmr_lambda: float = 0.68,
        window_size: int = 3,
        max_consecutive_same_terrain: int = 2,
        edition_id: str = "2026.12.01-reef-baseline",
        config_hash: str = "baseline",
    ) -> None:
        self.mmr_lambda = float(mmr_lambda)
        self.window_size = int(window_size)
        self.max_consecutive_same_terrain = int(max_consecutive_same_terrain)
        self._edition_id = edition_id
        self._config_hash = config_hash
        self._sim_cache: dict[tuple[str, str, str], dict[tuple[str, str], float]] = {}
        self.cache_hits = 0
        self.cache_misses = 0
        self.invalidations = 0

    @property
    def policy_stamp(self) -> tuple[str, str]:
        """Return active (edition_id, config_hash) tuple."""
        return (self._edition_id, self._config_hash)

    def invalidate_for_policy(
        self,
        edition_id: str,
        config_hash: str,
        *,
        mmr_lambda: float | None = None,
        window_size: int | None = None,
        max_consecutive_same_terrain: int | None = None,
    ) -> int:
        """Clear cached similarity matrices and update MMR hyperparameters."""
        evicted = len(self._sim_cache)
        self._sim_cache.clear()
        self._edition_id = edition_id
        self._config_hash = config_hash
        if mmr_lambda is not None:
            self.mmr_lambda = float(mmr_lambda)
        if window_size is not None:
            self.window_size = int(window_size)
        if max_consecutive_same_terrain is not None:
            self.max_consecutive_same_terrain = int(max_consecutive_same_terrain)
        self.invalidations += 1
        return evicted

    def _slate_signature(self, candidates: Sequence[TerrainCandidate]) -> str:
        joined = "|".join(
            f"{c.site_id}:{c.terrain}:{c.max_depth_m:.2f}:{c.current_knots:.2f}:{c.effective_visibility_m:.2f}"
            for c in sorted(candidates, key=lambda x: x.site_id)
        )
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]

    def diversify(self, candidates: Sequence[TerrainCandidate], top_k: int = 10) -> DiversificationOutput:
        """Run terrain sliding-window + MMR reranking and compute safe NDCG/ILD metrics."""
        sig = self._slate_signature(candidates)
        cache_key = (self._edition_id, self._config_hash, sig)
        sim_matrix = self._sim_cache.get(cache_key)
        cache_hit = sim_matrix is not None
        if cache_hit:
            self.cache_hits += 1
        else:
            self.cache_misses += 1
            sim_matrix = build_similarity_matrix(candidates)
            self._sim_cache[cache_key] = sim_matrix

        slots = mmr_diversify_sites(
            candidates,
            similarity_matrix=sim_matrix,
            top_k=top_k,
            mmr_lambda=self.mmr_lambda,
            window_size=self.window_size,
            max_consecutive=self.max_consecutive_same_terrain,
        )
        quality = evaluate_ranking_quality(slots, candidates, sim_matrix, k=top_k)
        return DiversificationOutput(
            ranked_slots=tuple(slots),
            quality=quality,
            edition_id=self._edition_id,
            config_hash=self._config_hash,
            similarity_cache_hit=cache_hit,
        )

    def cache_stats(self) -> dict[str, Any]:
        """Return cache hit/miss and invalidation counters."""
        return {
            "edition_id": self._edition_id,
            "config_hash": self._config_hash,
            "entries": len(self._sim_cache),
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "invalidations": self.invalidations,
        }
