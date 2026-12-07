"""WAL-backed policy edition storage, half-open window validation, and canonical hashing."""

from __future__ import annotations

import copy
from typing import Any

from ..core.marine_store import MarineSQLiteStore, PolicyEditionRow, canonical_config_hash


def validate_policy_payload(policy: dict[str, Any]) -> dict[str, Any]:
    """Validate tide half-open intervals and quota weights before persisting."""
    normalized = copy.deepcopy(policy)
    windows = normalized.get("tide_windows", [])
    if not isinstance(windows, list) or not windows:
        raise ValueError("Policy must contain non-empty tide_windows")

    ordered = sorted(windows, key=lambda w: (int(w["start_min"]), int(w["end_min"]), str(w["window_id"])))
    prev_end: int | None = None
    prev_id = ""
    for win in ordered:
        start_min = int(win["start_min"])
        end_min = int(win["end_min"])
        if end_min <= start_min:
            raise ValueError(f"Invalid tide interval for {win['window_id']}: [{start_min}, {end_min})")
        if prev_end is not None and start_min < prev_end:
            raise ValueError(
                f"Overlapping tide intervals: {prev_id} ends at {prev_end}, {win['window_id']} starts at {start_min}"
            )
        prev_end = end_min
        prev_id = str(win["window_id"])
    normalized["tide_windows"] = ordered

    depth_weights = normalized.get("depth_band_weights", {})
    if not isinstance(depth_weights, dict) or not depth_weights:
        raise ValueError("Policy must contain non-empty depth_band_weights")
    if sum(max(0.0, float(v)) for v in depth_weights.values()) <= 0.0:
        raise ValueError("Sum of depth_band_weights must be positive")

    return normalized


class PolicyWalManager:
    """Manages canonical hashing and WAL edition commits via MarineSQLiteStore."""

    def __init__(self, store: MarineSQLiteStore) -> None:
        self.store = store

    def commit_edition(self, edition_id: str, policy_payload: dict[str, Any]) -> tuple[PolicyEditionRow, dict[str, Any]]:
        """Validate, hash, and commit a new policy edition to SQLite WAL."""
        validated = validate_policy_payload(policy_payload)
        validated["edition_id"] = edition_id
        digest = canonical_config_hash(validated)
        row = self.store.save_edition(edition_id=edition_id, config_hash=digest, policy_payload=validated)
        return (row, validated)

    def current_edition(self) -> PolicyEditionRow | None:
        """Load the latest persisted policy edition from SQLite WAL."""
        return self.store.load_latest_edition()

    def get_edition(self, edition_id: str) -> PolicyEditionRow | None:
        """Fetch a historical policy edition by ID."""
        return self.store.load_edition(edition_id)
