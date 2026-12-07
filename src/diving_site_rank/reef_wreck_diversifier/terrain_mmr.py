"""MMR reranking, sliding-window terrain dispersal, and safe NDCG/ILD metrics."""

from __future__ import annotations

import math
from collections import Counter
from typing import Mapping, Sequence

from .contracts import (
    MARINE_TERRAINS,
    DiversifiedSlot,
    RankingQualityReport,
    TerrainCandidate,
)


def _feature_vector(item: TerrainCandidate) -> list[float]:
    terrain_vec = [1.0 if item.terrain == t else 0.0 for t in MARINE_TERRAINS]
    depth_norm = max(0.0, min(1.0, item.max_depth_m / 60.0))
    current_norm = max(0.0, min(1.0, item.current_knots / 4.0))
    vis_norm = max(0.0, min(1.0, item.effective_visibility_m / 35.0))
    return terrain_vec + [depth_norm, current_norm, vis_norm]


def cosine_site_similarity(left: TerrainCandidate, right: TerrainCandidate) -> float:
    """Compute cosine similarity between two dive site terrain/physical feature vectors."""
    vec_a = _feature_vector(left)
    vec_b = _feature_vector(right)
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a <= 1e-12 or norm_b <= 1e-12:
        return 0.0
    sim = dot / (norm_a * norm_b)
    return max(0.0, min(1.0, sim))


def build_similarity_matrix(candidates: Sequence[TerrainCandidate]) -> dict[tuple[str, str], float]:
    """Precompute pairwise cosine similarities keyed by ordered (site_a, site_b) pairs."""
    matrix: dict[tuple[str, str], float] = {}
    for idx, left in enumerate(candidates):
        matrix[(left.site_id, left.site_id)] = 1.0
        for right in candidates[idx + 1 :]:
            sim = round(cosine_site_similarity(left, right), 6)
            matrix[(left.site_id, right.site_id)] = sim
            matrix[(right.site_id, left.site_id)] = sim
    return matrix


def sliding_window_terrain_penalty(
    candidate_terrain: str,
    selected_terrains: Sequence[str],
    window_size: int,
    max_consecutive: int,
) -> float:
    """Penalize terrain repetition inside the recent sliding window and streaks."""
    if not selected_terrains:
        return 0.0
    recent = selected_terrains[-max(1, int(window_size)) :]
    freq = sum(1 for t in recent if t == candidate_terrain)

    streak = 0
    for t in reversed(selected_terrains):
        if t == candidate_terrain:
            streak += 1
        else:
            break

    penalty = 0.14 * freq
    if streak >= max(1, int(max_consecutive)):
        penalty += 0.35 + 0.15 * (streak - max_consecutive)
    return round(min(0.95, penalty), 6)


def mmr_diversify_sites(
    candidates: Sequence[TerrainCandidate],
    *,
    similarity_matrix: Mapping[tuple[str, str], float],
    top_k: int,
    mmr_lambda: float,
    window_size: int,
    max_consecutive: int,
) -> list[DiversifiedSlot]:
    """Greedily select top_k dive sites using MMR + sliding-window terrain penalty."""
    if not candidates or top_k <= 0:
        return []

    lam = max(0.0, min(1.0, float(mmr_lambda)))
    remaining = sorted(candidates, key=lambda c: (-c.relevance_score, c.site_id))
    selected: list[TerrainCandidate] = []
    selected_terrains: list[str] = []
    slots: list[DiversifiedSlot] = []

    target_k = min(int(top_k), len(remaining))
    for rank_idx in range(1, target_k + 1):
        best_cand: TerrainCandidate | None = None
        best_mmr = float("-inf")
        best_win_pen = 0.0
        best_max_sim = 0.0

        for cand in remaining:
            if not selected:
                max_sim = 0.0
            else:
                max_sim = max(similarity_matrix.get((cand.site_id, prev.site_id), 0.0) for prev in selected)
            win_pen = sliding_window_terrain_penalty(
                cand.terrain,
                selected_terrains,
                window_size=window_size,
                max_consecutive=max_consecutive,
            )
            mmr_val = lam * cand.relevance_score - (1.0 - lam) * max_sim - win_pen
            if (mmr_val > best_mmr + 1e-12) or (
                abs(mmr_val - best_mmr) <= 1e-12 and (best_cand is None or cand.site_id < best_cand.site_id)
            ):
                best_cand = cand
                best_mmr = mmr_val
                best_win_pen = win_pen
                best_max_sim = max_sim

        assert best_cand is not None
        remaining.remove(best_cand)
        selected.append(best_cand)
        selected_terrains.append(best_cand.terrain)
        slots.append(
            DiversifiedSlot(
                rank=rank_idx,
                site_id=best_cand.site_id,
                terrain=best_cand.terrain,
                relevance_score=round(best_cand.relevance_score, 6),
                mmr_score=round(best_mmr, 6),
                window_penalty=best_win_pen,
                max_pair_similarity=round(best_max_sim, 6),
            )
        )
    return slots


def evaluate_ranking_quality(
    slots: Sequence[DiversifiedSlot],
    candidates: Sequence[TerrainCandidate],
    similarity_matrix: Mapping[tuple[str, str], float],
    k: int,
) -> RankingQualityReport:
    """Compute NDCG@K, Intra-List Diversity (ILD), and terrain entropy safely."""
    eval_k = min(max(1, int(k)), len(slots)) if slots else 0
    if eval_k == 0:
        return RankingQualityReport(
            status="EMPTY_SLATE",
            ndcg_at_k=0.0,
            ild_score=0.0,
            terrain_entropy=0.0,
            unique_terrains=0,
            empty_relevant_count=1,
            evaluated_k=0,
        )

    grade_map = {c.site_id: max(0.0, float(c.ground_truth_grade)) for c in candidates}
    top_slots = slots[:eval_k]

    dcg = 0.0
    for idx, slot in enumerate(top_slots):
        rel = grade_map.get(slot.site_id, 0.0)
        if rel > 0.0:
            dcg += ((2.0 ** rel) - 1.0) / math.log2(idx + 2)

    ideal_rels = sorted((g for g in grade_map.values() if g > 0.0), reverse=True)[:eval_k]
    idcg = 0.0
    for idx, rel in enumerate(ideal_rels):
        idcg += ((2.0 ** rel) - 1.0) / math.log2(idx + 2)

    # Compute ILD over distinct pairs in top_slots.
    if eval_k >= 2:
        pair_dists: list[float] = []
        for i in range(eval_k):
            for j in range(i + 1, eval_k):
                sim = similarity_matrix.get((top_slots[i].site_id, top_slots[j].site_id), 0.0)
                pair_dists.append(max(0.0, 1.0 - sim))
        ild = sum(pair_dists) / len(pair_dists) if pair_dists else 0.0
    else:
        ild = 0.0

    counts = Counter(s.terrain for s in top_slots)
    entropy = 0.0
    for count in counts.values():
        p = count / eval_k
        if p > 0.0:
            entropy -= p * math.log2(p)

    if idcg <= 0.0:
        return RankingQualityReport(
            status="EMPTY_RELEVANT_SET",
            ndcg_at_k=0.0,
            ild_score=round(ild, 6),
            terrain_entropy=round(entropy, 6),
            unique_terrains=len(counts),
            empty_relevant_count=1,
            evaluated_k=eval_k,
        )

    return RankingQualityReport(
        status="OK",
        ndcg_at_k=round(dcg / idcg, 6),
        ild_score=round(ild, 6),
        terrain_entropy=round(entropy, 6),
        unique_terrains=len(counts),
        empty_relevant_count=0,
        evaluated_k=eval_k,
    )
