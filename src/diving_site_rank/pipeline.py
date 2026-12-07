"""End-to-end orchestration pipeline connecting all seven diving ranking subpackages."""

from __future__ import annotations

import json
import os
import uuid
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Sequence

from .boat_fatigue_damper import (
    BoatFatigueDamperService,
    DiveSequenceCandidate,
    DiverFatigueState,
    FatiguePolicy,
)
from .boat_booking import (
    BoatBookingService,
    BoatTripSpec,
    BookingRequest,
)
from .core import MarineSQLiteStore
from .depth_quota_allocator import (
    DepthQuotaAllocatorService,
    QuotaCandidate,
    classify_depth_band,
)
from .depth_quota_allocator.depth_quota import select_sites_under_quotas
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
    boat_trip_id: str | None = None
    boat: dict[str, Any] | None = None
    quota_reallocation: dict[str, Any] | None = None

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
        self.boat_booking_service = BoatBookingService(store=self.store)
        self.policy_service = DivePolicyVersionerService(
            store=self.store,
            base_policy=self.base_policy,
            tide_service=self.tide_service,
            diversifier_service=self.diversifier_service,
            quota_service=self.quota_service,
            journal_service=self.journal_service,
        )

    def _resolve_boat_context(
        self,
        payload: dict[str, Any],
        cand_by_id: dict[str, Any],
    ) -> tuple[str, BoatTripSpec | None, list[dict[str, Any]]]:
        """Resolve the same-boat trip context for a rerank request.

        Returns ``(trip_id, registered_spec_or_None, inline_waitlist_seeds)``.

        Accepted payload shapes (all optional):

        * ``boat_trip``: inline trip spec (registered/upserted before ranking);
        * ``boat``: either an inline trip spec (``{"trip_id": ..., "sites": ...}``)
          or a wrapper ``{"trip": {...}}`` / reference ``{"trip_id": ...}``;
        * ``boat_trip_id`` / ``trip_id``: reference to a trip registered via the
          boat booking API or a previous inline rerank;
        * ``boat_waitlist`` / ``waitlist``: optional waitlist seed entries that
          are inserted before the quota decision (scenario self-containment).

        Site specs missing depth metadata are enriched from the ranked candidates
        so band accounting stays consistent with the depth classifier.
        """
        inline_raw: dict[str, Any] | None = None
        reference_id: str | None = None

        if isinstance(payload.get("boat_trip"), dict):
            inline_raw = payload["boat_trip"]
        elif isinstance(payload.get("boat_trip"), str) and payload["boat_trip"].strip():
            reference_id = payload["boat_trip"].strip()
        boat_block = payload.get("boat")
        if isinstance(boat_block, dict):
            if isinstance(boat_block.get("trip"), dict):
                inline_raw = boat_block["trip"]
            elif boat_block.get("sites") or boat_block.get("site_inventory") or boat_block.get("inventory"):
                inline_raw = boat_block
            elif boat_block.get("trip_id"):
                reference_id = str(boat_block["trip_id"])
        elif isinstance(boat_block, str) and boat_block.strip():
            reference_id = boat_block.strip()

        boat_booking_block = payload.get("boat_booking")
        if inline_raw is None and reference_id is None and isinstance(boat_booking_block, dict):
            if boat_booking_block.get("sites") or boat_booking_block.get("site_inventory"):
                inline_raw = boat_booking_block
            elif boat_booking_block.get("trip_id"):
                reference_id = str(boat_booking_block["trip_id"])
        elif isinstance(boat_booking_block, str) and boat_booking_block.strip() and not reference_id:
            reference_id = boat_booking_block.strip()

        if payload.get("boat_trip_id"):
            reference_id = str(payload["boat_trip_id"])
        elif payload.get("trip_id") and not inline_raw:
            reference_id = str(payload["trip_id"])

        waitlist_seeds: list[dict[str, Any]] = []
        if isinstance(payload.get("boat_waitlist"), list):
            waitlist_seeds = [dict(item) for item in payload["boat_waitlist"] if isinstance(item, dict)]
        if isinstance(payload.get("waitlist"), list) and not waitlist_seeds:
            waitlist_seeds = [dict(item) for item in payload["waitlist"] if isinstance(item, dict)]
        if isinstance(boat_block, dict) and isinstance(boat_block.get("waitlist"), list):
            waitlist_seeds.extend(dict(item) for item in boat_block["waitlist"] if isinstance(item, dict))

        if inline_raw is not None:
            raw_sites = list(inline_raw.get("sites", inline_raw.get("site_inventory", inline_raw.get("inventory", ()))))
            enriched_sites: list[dict[str, Any]] = []
            for raw_site in raw_sites:
                site = dict(raw_site)
                sid = str(site["site_id"])
                candidate = cand_by_id.get(sid)
                if candidate is not None:
                    site.setdefault("max_depth_m", candidate.max_depth_m)
                    site.setdefault("terrain", candidate.terrain)
                    if not site.get("depth_band"):
                        site["depth_band"] = classify_depth_band(candidate.max_depth_m)
                enriched_sites.append(site)
            spec_payload = dict(inline_raw)
            spec_payload["sites"] = enriched_sites
            spec = BoatTripSpec.from_dict(spec_payload)
            registered = self.boat_booking_service.register_trip(spec)
            return registered.trip_id, registered, waitlist_seeds

        if reference_id:
            spec = self.boat_booking_service.get_trip_spec(reference_id)
            return reference_id, spec, waitlist_seeds

        return "", None, waitlist_seeds

    def _seed_waitlist(self, trip_id: str, seeds: Sequence[dict[str, Any]]) -> None:
        """Insert inline waitlist seeds (idempotent via optional key)."""
        for idx, seed in enumerate(seeds):
            self.boat_booking_service.join_waitlist(
                trip_id=trip_id,
                diver_id=str(seed.get("diver_id") or seed.get("diver") or f"waiter_{idx}"),
                diver_cert=str(seed.get("diver_cert", seed.get("cert", "AOW"))).upper(),
                depth_band=str(seed["depth_band"]),
                site_id=seed.get("site_id"),
                idempotency_key=(
                    str(seed["idempotency_key"]) if seed.get("idempotency_key") else f"seed:{trip_id}:{idx}:{seed['depth_band']}"
                ),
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

        # --- Boat-trip integration: intersect the ranking with the same boat's
        # actual bookable sites/seats and apply booking-aware quota reallocation.
        boat_trip_id, boat_spec, waitlist_seeds = self._resolve_boat_context(payload, cand_by_id)
        boat_block: dict[str, Any] | None = None
        reallocation_dict: dict[str, Any] | None = None
        boat_avail_by_site: dict[str, Any] = {}
        boat_diversify_top_k = top_k
        journal_quota_plan: dict[str, int]
        slot_conserved: bool

        if boat_trip_id:
            self._seed_waitlist(boat_trip_id, waitlist_seeds)
            availability = self.boat_booking_service.availability(boat_trip_id)
            boat_avail_by_site = availability.site_map()

            boat_pool = [
                qc
                for qc in quota_candidates
                if qc.site_id in boat_avail_by_site
                and boat_avail_by_site[qc.site_id].remaining_seats > 0
            ]
            excluded_off_trip = [
                qc.site_id for qc in quota_candidates if qc.site_id not in boat_avail_by_site
            ]
            excluded_sold_out = [
                qc.site_id
                for qc in quota_candidates
                if qc.site_id in boat_avail_by_site
                and boat_avail_by_site[qc.site_id].remaining_seats <= 0
            ]

            boat_budget = (
                min(top_k, len(boat_pool), max(0, availability.remaining_seats)) if boat_pool else 0
            )
            boat_plan, _boat_conflicts = self.quota_service.allocate_slots(total_slots=boat_budget)
            planned_quota = boat_plan.allocated_slots

            # Candidate bands from the FULL raw query so cert-gated deep sites
            # count as evidence for the release decision.
            raw_candidate_bands = {classify_depth_band(c.max_depth_m) for c in candidates}
            boat_eligible_bands = {qc.depth_band for qc in boat_pool}
            boat_site_counts = Counter(qc.depth_band for qc in boat_pool)

            decision = self.boat_booking_service.decide_quota_reallocation(
                trip_id=boat_trip_id,
                diver_cert=diver_cert,
                planned_quota=planned_quota,
                candidate_bands=raw_candidate_bands,
                eligible_bands=boat_eligible_bands,
                eligible_site_counts=dict(boat_site_counts),
                destination_weights=self.base_policy.get("depth_band_weights"),
            )
            reallocation_dict = decision.to_dict()
            selection_total = max(0, decision.selection_budget)
            selected_ids = select_sites_under_quotas(
                boat_pool,
                decision.effective_quota,
                total_slots=selection_total,
            )
            pool_ids = list(selected_ids) if selected_ids else [qc.site_id for qc in boat_pool]
            boat_diversify_top_k = min(top_k, selection_total) if selection_total > 0 else top_k

            journal_quota_plan = dict(planned_quota)
            slot_conserved = bool(boat_plan.conserved and decision.conservation_ok)
            boat_block = {
                "trip_id": boat_trip_id,
                "registered": boat_spec is not None,
                "availability": availability.to_dict(),
                "reallocation": reallocation_dict,
                "excluded_off_trip_site_ids": excluded_off_trip,
                "excluded_sold_out_site_ids": excluded_sold_out,
            }
        else:
            slot_budget = min(top_k, max(0, len(quota_candidates))) if quota_candidates else 0
            quota_sel = self.quota_service.allocate_and_select(
                quota_candidates, total_slots=slot_budget
            )

            # Diversify over quota-permitted pool (or all non-reverse-blocked eligible sites if pool smaller).
            pool_ids = (
                list(quota_sel.selected_site_ids)
                if quota_sel.selected_site_ids
                else [qc.site_id for qc in quota_candidates]
            )
            journal_quota_plan = dict(quota_sel.plan.allocated_slots)
            slot_conserved = bool(quota_sel.plan.conserved)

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
        diversified = self.diversifier_service.diversify(terrain_inputs, top_k=boat_diversify_top_k)

        final_slate: list[dict[str, Any]] = []
        for slot in diversified.ranked_slots:
            sid = slot.site_id
            slate_item: dict[str, Any] = {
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
            if boat_trip_id:
                spot = boat_avail_by_site.get(sid)
                slate_item.update(
                    {
                        "boat_trip_id": boat_trip_id,
                        "bookable": bool(spot is not None and spot.remaining_seats > 0),
                        "boat_site_total_seats": spot.total_seats if spot is not None else 0,
                        "boat_site_booked_seats": spot.booked_seats if spot is not None else 0,
                        "boat_site_remaining_seats": spot.remaining_seats if spot is not None else 0,
                    }
                )
            final_slate.append(slate_item)

        # Optional explicit booking embedded in the rerank request: confirm the
        # requested site (or the top-ranked bookable site) atomically and attach
        # the original receipt to the boat context. Idempotency key defaults to a
        # stable key derived from run_id + site so timeout retries of the same
        # rerank return the same receipt without double occupancy.
        booking_receipt_dict: dict[str, Any] | None = None
        booking_raw = payload.get("booking") or payload.get("booking_request")
        if boat_trip_id and isinstance(booking_raw, dict) and booking_raw.get("diver_id"):
            target_site = booking_raw.get("site_id") or (
                final_slate[0]["site_id"] if final_slate else None
            )
            idem_key = str(
                booking_raw.get("idempotency_key")
                or booking_raw.get("request_id")
                or f"rerank:{run_id}:{target_site}"
            )
            booking_req = BookingRequest(
                idempotency_key=idem_key,
                trip_id=boat_trip_id,
                diver_id=str(booking_raw["diver_id"]),
                site_id=str(target_site) if target_site else None,
                depth_band=booking_raw.get("depth_band"),
                seats=int(booking_raw.get("seats", 1)),
                diver_cert=str(booking_raw.get("diver_cert", diver_cert)).upper(),
            )
            receipt = self.boat_booking_service.confirm_booking(booking_req)
            booking_receipt_dict = receipt.to_dict()
            if boat_block is not None:
                boat_block["booking_receipt"] = booking_receipt_dict
                # Refresh availability snapshot after the confirmation so the
                # response reflects the seat just consumed.
                boat_block["availability"] = self.boat_booking_service.availability(
                    boat_trip_id
                ).to_dict()

        edition_id, config_hash, _ = self.policy_service.active_stamp
        quality_dict = asdict(diversified.quality)
        journal_payload: dict[str, Any] = {
            "query_id": query_id,
            "diver_cert": diver_cert,
            "final_site_ids": [s["site_id"] for s in final_slate],
            "quota_plan": journal_quota_plan,
            "ood_rejections": ood_rejections,
            "quality": quality_dict,
        }
        if boat_trip_id:
            journal_payload["boat"] = {
                "trip_id": boat_trip_id,
                "decision": reallocation_dict["decision"] if reallocation_dict else None,
                "released_quota": reallocation_dict["released_quota"] if reallocation_dict else {},
                "held_quota": reallocation_dict["held_quota"] if reallocation_dict else {},
                "conservation_ok": slot_conserved,
                "booking_receipt_id": (booking_receipt_dict or {}).get("receipt_id"),
            }
        entry_id = self.journal_service.record_rerank_run(
            run_id=run_id,
            edition_id=edition_id,
            config_hash=config_hash,
            ndcg_at_k=diversified.quality.ndcg_at_k,
            ild_score=diversified.quality.ild_score,
            ood_rejected=len(ood_rejections) + (1 if cert_score.ood_query_rejected else 0),
            slot_conserved=slot_conserved,
            payload=journal_payload,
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
            quota_plan=journal_quota_plan,
            slot_conserved=slot_conserved,
            final_slate=final_slate,
            quality=quality_dict,
            journal_entry_id=entry_id,
            boat_trip_id=boat_trip_id or None,
            boat=boat_block,
            quota_reallocation=reallocation_dict,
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
