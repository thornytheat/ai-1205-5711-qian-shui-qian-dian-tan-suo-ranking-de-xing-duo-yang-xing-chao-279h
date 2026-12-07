"""End-to-end orchestration pipeline connecting all seven diving ranking subpackages."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .boat_fatigue_damper import (
    BoatFatigueDamperService,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)
from .core import MarineSQLiteStore
from .depth_quota_allocator import (
    DepthQuotaAllocatorService,
    QuotaCandidate,
    classify_depth_band,
)
from .dive_cert_scorer import (
    CertSafetyRule,
    DiveCertScorerService,
    DiveQueryBatchItem,
    candidate_from_dict,
)
from .dive_policy_versioner import DivePolicyVersionerService, PolicyUpdateRequest
from .diving_rerank_journal import DivingRerankJournalService
from .reef_wreck_diversifier import ReefWreckDiversifierService, TerrainCandidate
from .slacktide_vis_decay import SlacktideVisDecayService, TideDecayRequest, tide_window_from_dict


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_policy_file(config_path: str | Path | None = None) -> dict[str, Any]:
    """Load default diving rank policy JSON from explicit path, env, or package root."""
    candidates: list[Path] = []
    if config_path is not None and str(config_path).strip():
        candidates.append(Path(config_path))
    env_cfg = os.environ.get("DIVING_RANK_CONFIG", "").strip()
    if env_cfg:
        candidates.append(Path(env_cfg))
    candidates.append(_project_root() / "configs" / "diving_rank_policy.json")
    candidates.append(Path("/app/configs/diving_rank_policy.json"))

    for path in candidates:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8"))
    raise FileNotFoundError("Could not locate diving_rank_policy.json")


@dataclass(frozen=True)
class PipelineExecutionResult:
    """Structured end-to-end rerank output across all seven diving subpackages."""

    run_id: str
    edition_id: str
    config_hash: str
    query_id: str
    diver_cert: str
    ood_query_rejected: bool
    ood_query_reasons: tuple[str, ...]
    ood_site_rejections: list[dict[str, Any]]
    quota_plan: dict[str, int]
    slot_conserved: bool
    final_slate: list[dict[str, Any]]
    quality: dict[str, Any]
    journal_entry_id: int

    def to_dict(self) -> dict[str, Any]:
        """Serialize execution result to JSON-friendly dictionary."""
        return asdict(self)


class DivingRankPipeline:
    """Coordinates cert scoring, tide decay, quotas, fatigue damping, MMR, policy, and journal."""

    def __init__(
        self,
        *,
        state_dir: str | Path | None = None,
        config_path: str | Path | None = None,
    ) -> None:
        self.base_policy = load_policy_file(config_path)
        self.store = MarineSQLiteStore(state_dir=state_dir)

        rules = [
            CertSafetyRule(
                rule_id=str(r["rule_id"]),
                priority=int(r["priority"]),
                condition=str(r["condition"]),
                action=str(r["action"]),
                penalty=float(r.get("penalty", 0.0)),
            )
            for r in self.base_policy.get("safety_rules", [])
        ]
        self.cert_service = DiveCertScorerService(
            temperature=float(self.base_policy.get("temperature", 1.15)),
            energy_ood_cutoff=float(self.base_policy.get("energy_ood_cutoff", 8.5)),
            cert_depth_caps=self.base_policy.get("cert_depth_caps_m"),
            safety_rules=rules or None,
        )
        windows = [tide_window_from_dict(w) for w in self.base_policy.get("tide_windows", [])]
        self.tide_service = SlacktideVisDecayService(windows=windows)
        self.diversifier_service = ReefWreckDiversifierService(
            mmr_lambda=float(self.base_policy.get("mmr_lambda", 0.68)),
            window_size=int(self.base_policy.get("terrain_window_size", 3)),
            max_consecutive_same_terrain=int(self.base_policy.get("max_consecutive_same_terrain", 2)),
        )
        self.quota_service = DepthQuotaAllocatorService(
            depth_band_weights=self.base_policy.get("depth_band_weights"),
        )
        fp = self.base_policy.get("fatigue_policy", {})
        self.fatigue_service = BoatFatigueDamperService(
            FatiguePolicy(
                min_surface_interval_min=int(fp.get("min_surface_interval_min", 45)),
                reverse_profile_tolerance_m=float(fp.get("reverse_profile_tolerance_m", 2.0)),
                transit_decay_per_hour=float(fp.get("transit_decay_per_hour", 0.12)),
                nitrogen_decay_per_dive=float(fp.get("nitrogen_decay_per_dive", 0.14)),
            )
        )
        self.journal_service = DivingRerankJournalService(store=self.store)
        self.policy_service = DivePolicyVersionerService(
            store=self.store,
            base_policy=self.base_policy,
            tide_service=self.tide_service,
            diversifier_service=self.diversifier_service,
            quota_service=self.quota_service,
            journal_service=self.journal_service,
        )

    def run_rerank(self, payload: dict[str, Any]) -> PipelineExecutionResult:
        """Execute full ranking + tide decay + quota allocation + fatigue damping + MMR."""
        run_id = str(payload.get("run_id") or f"run_{uuid.uuid4().hex[:10]}")
        query_id = str(payload.get("query_id", "query_default"))
        diver_cert = str(payload.get("diver_cert", "AOW")).upper()
        target_depth_m = float(payload.get("target_depth_m", 24.0))
        dive_minute = int(payload.get("dive_minute_of_day", 450))
        top_k = int(payload.get("top_k", self.base_policy.get("default_total_slots", 8)))

        raw_candidates = payload.get("candidates", [])
        candidates = [candidate_from_dict(item) for item in raw_candidates]
        valid_mask = tuple(bool(item.get("valid", True)) for item in raw_candidates)

        batch_item = DiveQueryBatchItem(
            query_id=query_id,
            diver_cert=diver_cert,
            target_depth_m=target_depth_m,
            candidates=tuple(candidates),
            valid_mask=valid_mask,
        )
        cert_score = self.cert_service.score_batch([batch_item])[0]

        ood_rejections = [
            {"site_id": row.site_id, "reasons": list(row.ood_reasons)}
            for row in cert_score.candidates
            if row.ood_rejected
        ]
        cand_by_id = {c.site_id: c for c in candidates}
        cert_by_id = {r.site_id: r for r in cert_score.candidates}

        eligible_ids = [r.site_id for r in cert_score.candidates if r.eligible]
        tide_requests = [
            TideDecayRequest(
                site_id=sid,
                dive_minute_of_day=dive_minute,
                base_visibility_m=cand_by_id[sid].visibility_m,
                current_knots=cand_by_id[sid].current_knots,
                terrain=cand_by_id[sid].terrain,
            )
            for sid in eligible_ids
        ]
        tide_results = {res.site_id: res for res in self.tide_service.evaluate_batch(tide_requests)}

        fatigue_raw = payload.get("fatigue_state", {})
        fatigue_state = DiverFatigueState(
            prior_dives_count=int(fatigue_raw.get("prior_dives_count", 0)),
            prior_max_depth_m=float(fatigue_raw.get("prior_max_depth_m", 0.0)),
            surface_interval_min=int(fatigue_raw.get("surface_interval_min", 90)),
            cumulative_boat_minutes=float(fatigue_raw.get("cumulative_boat_minutes", 0.0)),
            is_tech_schedule=bool(fatigue_raw.get("is_tech_schedule", diver_cert == "TECH")),
        )
        seq_candidates = [
            DiveSequenceCandidate(
                site_id=sid,
                max_depth_m=cand_by_id[sid].max_depth_m,
                boat_minutes=cand_by_id[sid].boat_minutes,
                current_knots=cand_by_id[sid].current_knots,
                base_utility=cert_by_id[sid].cert_utility * tide_results[sid].tide_multiplier,
            )
            for sid in eligible_ids
        ]
        damped = {item.site_id: item for item in self.fatigue_service.dampen_candidates(seq_candidates, fatigue_state)}

        quota_candidates = [
            QuotaCandidate(
                site_id=sid,
                depth_band=classify_depth_band(cand_by_id[sid].max_depth_m),
                terrain=cand_by_id[sid].terrain,
                score=damped[sid].adjusted_utility,
            )
            for sid in eligible_ids
            if not damped[sid].reverse_profile_blocked
        ]
        slot_budget = min(top_k, max(0, len(quota_candidates))) if quota_candidates else 0
        quota_sel = self.quota_service.allocate_and_select(quota_candidates, total_slots=slot_budget)

        # Diversify over quota-permitted pool (or all non-reverse-blocked eligible sites if pool smaller).
        pool_ids = list(quota_sel.selected_site_ids) if quota_sel.selected_site_ids else [qc.site_id for qc in quota_candidates]
        terrain_inputs = [
            TerrainCandidate(
                site_id=sid,
                terrain=cand_by_id[sid].terrain,
                max_depth_m=cand_by_id[sid].max_depth_m,
                current_knots=cand_by_id[sid].current_knots,
                effective_visibility_m=tide_results[sid].effective_visibility_m,
                relevance_score=damped[sid].adjusted_utility,
                ground_truth_grade=cand_by_id[sid].relevance_label,
            )
            for sid in pool_ids
        ]
        diversified = self.diversifier_service.diversify(terrain_inputs, top_k=top_k)

        final_slate: list[dict[str, Any]] = []
        for slot in diversified.ranked_slots:
            sid = slot.site_id
            final_slate.append(
                {
                    "rank": slot.rank,
                    "site_id": sid,
                    "terrain": slot.terrain,
                    "depth_band": classify_depth_band(cand_by_id[sid].max_depth_m),
                    "max_depth_m": cand_by_id[sid].max_depth_m,
                    "matched_tide_window": tide_results[sid].matched_window_id,
                    "tide_phase": tide_results[sid].phase_label,
                    "effective_visibility_m": tide_results[sid].effective_visibility_m,
                    "fatigue_multiplier": damped[sid].fatigue_multiplier,
                    "mmr_score": slot.mmr_score,
                    "window_penalty": slot.window_penalty,
                }
            )

        edition_id, config_hash, _ = self.policy_service.active_stamp
        quality_dict = asdict(diversified.quality)
        entry_id = self.journal_service.record_rerank_run(
            run_id=run_id,
            edition_id=edition_id,
            config_hash=config_hash,
            ndcg_at_k=diversified.quality.ndcg_at_k,
            ild_score=diversified.quality.ild_score,
            ood_rejected=len(ood_rejections) + (1 if cert_score.ood_query_rejected else 0),
            slot_conserved=quota_sel.plan.conserved,
            payload={
                "query_id": query_id,
                "diver_cert": diver_cert,
                "final_site_ids": [s["site_id"] for s in final_slate],
                "quota_plan": quota_sel.plan.allocated_slots,
                "ood_rejections": ood_rejections,
                "quality": quality_dict,
            },
        )
        return PipelineExecutionResult(
            run_id=run_id,
            edition_id=edition_id,
            config_hash=config_hash,
            query_id=query_id,
            diver_cert=diver_cert,
            ood_query_rejected=cert_score.ood_query_rejected,
            ood_query_reasons=cert_score.ood_query_reasons,
            ood_site_rejections=ood_rejections,
            quota_plan=quota_sel.plan.allocated_slots,
            slot_conserved=quota_sel.plan.conserved,
            final_slate=final_slate,
            quality=quality_dict,
            journal_entry_id=entry_id,
        )

    def apply_policy_update(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Publish a policy edition update and propagate invalidation to downstream caches."""
        req = PolicyUpdateRequest(
            edition_id=str(payload["edition_id"]),
            tide_windows=tuple(payload.get("tide_windows", ())),
            depth_band_weights=dict(payload.get("depth_band_weights", {})),
            mmr_lambda=payload.get("mmr_lambda"),
            terrain_window_size=payload.get("terrain_window_size"),
            max_consecutive_same_terrain=payload.get("max_consecutive_same_terrain"),
            reason=str(payload.get("reason", "api_policy_update")),
        )
        report = self.policy_service.apply_update(req)
        return {
            "edition_id": report.edition_id,
            "config_hash": report.config_hash,
            "version_seq": report.version_seq,
            "evicted_counts": report.evicted_counts,
            "journal_entry_id": report.journal_entry_id,
        }

    def run_sample_file(self, sample_filename: str) -> dict[str, Any]:
        """Load a sample JSON dataset from sample_data/ and execute queries inside it."""
        sample_path = _project_root() / "sample_data" / sample_filename
        if not sample_path.is_file():
            sample_path = Path("/app/sample_data") / sample_filename
        data = json.loads(sample_path.read_text(encoding="utf-8"))

        if "queries" in data:
            outputs = [self.run_rerank(q).to_dict() for q in data["queries"]]
            return {
                "dataset": sample_filename,
                "query_count": len(outputs),
                "results": outputs,
                "journal_summary": asdict(self.journal_service.summarize()),
            }
        result = self.run_rerank(data).to_dict()
        return {
            "dataset": sample_filename,
            "query_count": 1,
            "results": [result],
            "journal_summary": asdict(self.journal_service.summarize()),
        }
