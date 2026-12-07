"""Public service facade for policy versioning and cross-module cache invalidation."""

from __future__ import annotations

import copy
import uuid
from typing import Any

from ..core.marine_store import MarineSQLiteStore
from ..depth_quota_allocator.service import DepthQuotaAllocatorService
from ..diving_rerank_journal.service import DivingRerankJournalService
from ..reef_wreck_diversifier.service import ReefWreckDiversifierService
from ..slacktide_vis_decay.service import SlacktideVisDecayService, tide_window_from_dict
from .contracts import PolicyPublishReport, PolicyUpdateRequest
from .dive_wal import PolicyWalManager


class DivePolicyVersionerService:
    """Commits policy editions to WAL and propagates invalidation to downstream caches."""

    def __init__(
        self,
        *,
        store: MarineSQLiteStore,
        base_policy: dict[str, Any],
        tide_service: SlacktideVisDecayService,
        diversifier_service: ReefWreckDiversifierService,
        quota_service: DepthQuotaAllocatorService,
        journal_service: DivingRerankJournalService,
    ) -> None:
        self._wal = PolicyWalManager(store)
        self._tide_service = tide_service
        self._diversifier_service = diversifier_service
        self._quota_service = quota_service
        self._journal_service = journal_service

        latest = self._wal.current_edition()
        if latest is not None:
            import json

            self._active_policy = json.loads(latest.policy_json)
            self._edition_id = latest.edition_id
            self._config_hash = latest.config_hash
            self._version_seq = latest.version_seq
        else:
            row, validated = self._wal.commit_edition(
                str(base_policy.get("edition_id", "2026.12.01-reef-baseline")),
                base_policy,
            )
            self._active_policy = validated
            self._edition_id = row.edition_id
            self._config_hash = row.config_hash
            self._version_seq = row.version_seq

        self._propagate_to_services(self._edition_id, self._config_hash, self._active_policy)

    @property
    def active_stamp(self) -> tuple[str, str, int]:
        """Return active (edition_id, config_hash, version_seq)."""
        return (self._edition_id, self._config_hash, self._version_seq)

    def active_policy(self) -> dict[str, Any]:
        """Return a deep copy of the active policy dictionary."""
        return copy.deepcopy(self._active_policy)

    def _propagate_to_services(
        self,
        edition_id: str,
        config_hash: str,
        policy: dict[str, Any],
    ) -> dict[str, int]:
        windows = [tide_window_from_dict(w) for w in policy.get("tide_windows", [])]
        evicted_tide = self._tide_service.invalidate_for_policy(
            edition_id,
            config_hash,
            windows=windows,
        )
        evicted_mmr = self._diversifier_service.invalidate_for_policy(
            edition_id,
            config_hash,
            mmr_lambda=policy.get("mmr_lambda"),
            window_size=policy.get("terrain_window_size"),
            max_consecutive_same_terrain=policy.get("max_consecutive_same_terrain"),
        )
        evicted_quota = self._quota_service.invalidate_for_policy(
            edition_id,
            config_hash,
            depth_band_weights=policy.get("depth_band_weights"),
        )
        return {
            "slacktide_vis_decay": evicted_tide,
            "reef_wreck_diversifier": evicted_mmr,
            "depth_quota_allocator": evicted_quota,
        }

    def apply_update(self, request: PolicyUpdateRequest) -> PolicyPublishReport:
        """Merge update fields, persist to WAL, invalidate downstream caches, and log audit."""
        merged = copy.deepcopy(self._active_policy)
        if request.tide_windows:
            merged["tide_windows"] = [dict(w) for w in request.tide_windows]
        if request.depth_band_weights:
            merged["depth_band_weights"] = dict(request.depth_band_weights)
        if request.mmr_lambda is not None:
            merged["mmr_lambda"] = float(request.mmr_lambda)
        if request.terrain_window_size is not None:
            merged["terrain_window_size"] = int(request.terrain_window_size)
        if request.max_consecutive_same_terrain is not None:
            merged["max_consecutive_same_terrain"] = int(request.max_consecutive_same_terrain)

        row, validated = self._wal.commit_edition(request.edition_id, merged)
        self._active_policy = validated
        self._edition_id = row.edition_id
        self._config_hash = row.config_hash
        self._version_seq = row.version_seq

        evicted = self._propagate_to_services(row.edition_id, row.config_hash, validated)
        run_id = f"policy_{uuid.uuid4().hex[:10]}"
        entry_id = self._journal_service.record_policy_event(
            run_id=run_id,
            edition_id=row.edition_id,
            config_hash=row.config_hash,
            payload={
                "reason": request.reason,
                "version_seq": row.version_seq,
                "evicted_counts": evicted,
            },
        )
        return PolicyPublishReport(
            edition_id=row.edition_id,
            config_hash=row.config_hash,
            version_seq=row.version_seq,
            evicted_counts=evicted,
            journal_entry_id=entry_id,
            active_policy=copy.deepcopy(validated),
        )

    def rollback_to(self, edition_id: str) -> PolicyPublishReport:
        """Roll back to a previously persisted policy edition and invalidate caches."""
        import json

        target_row = self._wal.get_edition(edition_id)
        if target_row is None:
            raise KeyError(f"Policy edition not found: {edition_id}")
        loaded_policy = json.loads(target_row.policy_json)
        row, validated = self._wal.commit_edition(target_row.edition_id, loaded_policy)
        self._active_policy = validated
        self._edition_id = row.edition_id
        self._config_hash = row.config_hash
        self._version_seq = row.version_seq
        evicted = self._propagate_to_services(row.edition_id, row.config_hash, validated)
        entry_id = self._journal_service.record_policy_event(
            run_id=f"rollback_{uuid.uuid4().hex[:10]}",
            edition_id=row.edition_id,
            config_hash=row.config_hash,
            payload={"reason": "rollback", "target_edition_id": edition_id, "evicted_counts": evicted},
        )
        return PolicyPublishReport(
            edition_id=row.edition_id,
            config_hash=row.config_hash,
            version_seq=row.version_seq,
            evicted_counts=evicted,
            journal_entry_id=entry_id,
            active_policy=copy.deepcopy(validated),
        )
