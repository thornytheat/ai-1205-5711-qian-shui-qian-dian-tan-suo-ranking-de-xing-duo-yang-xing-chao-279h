"""SQLite WAL storage, atomic JSON snapshots, and read-only path fallback."""

from __future__ import annotations

import hashlib
import json
import os
import random
import sqlite3
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp string."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_config_hash(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest over canonical JSON."""
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()[:16]


def deterministic_seed_rng(seed: int) -> random.Random:
    """Create an isolated PRNG instance without mutating global random state."""
    return random.Random(int(seed))


def _is_dir_writable(candidate: Path) -> bool:
    """Probe whether candidate directory can be created and written atomically."""
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / f".write_probe_{os.getpid()}_{uuid.uuid4().hex[:8]}"
        with probe.open("w", encoding="utf-8") as handle:
            handle.write("ok")
            handle.flush()
            os.fsync(handle.fileno())
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def resolve_writable_dir(preferred: str | Path | None = None, app_subdir: str = "diving_site_rank") -> Path:
    """Resolve a writable state directory, falling back to temp dir if mount is read-only."""
    candidates: list[Path] = []
    if preferred is not None and str(preferred).strip():
        candidates.append(Path(preferred))
    env_dir = os.environ.get("DIVING_RANK_STATE_DIR", "").strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path(tempfile.gettempdir()) / app_subdir)

    for candidate in candidates:
        if _is_dir_writable(candidate):
            return candidate
    fallback = Path(tempfile.mkdtemp(prefix=f"{app_subdir}_"))
    return fallback


def atomic_write_json(target_path: Path, payload: Any) -> Path:
    """Atomically write JSON to target_path using temp file + fsync + replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target_path


@dataclass(frozen=True)
class PolicyEditionRow:
    """Persisted policy edition metadata row."""

    edition_id: str
    config_hash: str
    version_seq: int
    policy_json: str
    created_at: str


class MarineSQLiteStore:
    """Thread-safe SQLite WAL store for policy editions and rerank audit journal."""

    def __init__(self, state_dir: str | Path | None = None, db_filename: str = "diving_rank.db") -> None:
        self.state_dir = resolve_writable_dir(state_dir)
        self.db_path = self.state_dir / db_filename
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level="DEFERRED")
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_editions (
                    edition_id TEXT PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    version_seq INTEGER NOT NULL,
                    policy_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS rerank_journal (
                    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    edition_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    ndcg_at_k REAL NOT NULL,
                    ild_score REAL NOT NULL,
                    ood_rejected INTEGER NOT NULL,
                    slot_conserved INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_journal_run ON rerank_journal(run_id);
                CREATE INDEX IF NOT EXISTS idx_journal_edition ON rerank_journal(edition_id);
                """
            )

    def save_edition(self, edition_id: str, config_hash: str, policy_payload: dict[str, Any]) -> PolicyEditionRow:
        """Persist or update a policy edition in WAL SQLite and write atomic JSON snapshot."""
        created_at = utc_now_iso()
        serialized = json.dumps(policy_payload, sort_keys=True, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            cur = conn.execute("SELECT COALESCE(MAX(version_seq), 0) AS max_seq FROM policy_editions")
            max_seq = int(cur.fetchone()["max_seq"])
            next_seq = max_seq + 1
            conn.execute(
                """
                INSERT INTO policy_editions (edition_id, config_hash, version_seq, policy_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(edition_id) DO UPDATE SET
                    config_hash = excluded.config_hash,
                    version_seq = excluded.version_seq,
                    policy_json = excluded.policy_json,
                    created_at = excluded.created_at
                """,
                (edition_id, config_hash, next_seq, serialized, created_at),
            )
        snapshot_path = self.state_dir / "editions" / f"{edition_id}.json"
        atomic_write_json(
            snapshot_path,
            {
                "edition_id": edition_id,
                "config_hash": config_hash,
                "version_seq": next_seq,
                "created_at": created_at,
                "policy": policy_payload,
            },
        )
        return PolicyEditionRow(
            edition_id=edition_id,
            config_hash=config_hash,
            version_seq=next_seq,
            policy_json=serialized,
            created_at=created_at,
        )

    def load_latest_edition(self) -> PolicyEditionRow | None:
        """Load the highest version_seq policy edition, if any."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT edition_id, config_hash, version_seq, policy_json, created_at
                FROM policy_editions
                ORDER BY version_seq DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return None
        return PolicyEditionRow(
            edition_id=row["edition_id"],
            config_hash=row["config_hash"],
            version_seq=int(row["version_seq"]),
            policy_json=row["policy_json"],
            created_at=row["created_at"],
        )

    def load_edition(self, edition_id: str) -> PolicyEditionRow | None:
        """Fetch a specific policy edition by edition_id."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT edition_id, config_hash, version_seq, policy_json, created_at
                FROM policy_editions
                WHERE edition_id = ?
                """,
                (edition_id,),
            ).fetchone()
        if row is None:
            return None
        return PolicyEditionRow(
            edition_id=row["edition_id"],
            config_hash=row["config_hash"],
            version_seq=int(row["version_seq"]),
            policy_json=row["policy_json"],
            created_at=row["created_at"],
        )

    def append_journal(
        self,
        *,
        run_id: str,
        edition_id: str,
        config_hash: str,
        event_type: str,
        ndcg_at_k: float,
        ild_score: float,
        ood_rejected: int,
        slot_conserved: bool,
        payload: dict[str, Any],
    ) -> int:
        """Append an immutable rerank or policy event to the SQLite WAL journal."""
        created_at = utc_now_iso()
        serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO rerank_journal (
                    run_id, edition_id, config_hash, event_type,
                    ndcg_at_k, ild_score, ood_rejected, slot_conserved,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    edition_id,
                    config_hash,
                    event_type,
                    float(ndcg_at_k),
                    float(ild_score),
                    int(ood_rejected),
                    1 if slot_conserved else 0,
                    serialized,
                    created_at,
                ),
            )
            return int(cur.lastrowid)

    def query_journal(
        self,
        *,
        run_id: str | None = None,
        edition_id: str | None = None,
        event_type: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Query journal entries with optional filters, newest first."""
        clauses: list[str] = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id = ?")
            params.append(run_id)
        if edition_id:
            clauses.append("edition_id = ?")
            params.append(edition_id)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            "SELECT entry_id, run_id, edition_id, config_hash, event_type, "
            "ndcg_at_k, ild_score, ood_rejected, slot_conserved, payload_json, created_at "
            f"FROM rerank_journal {where_sql} ORDER BY entry_id DESC LIMIT ?"
        )
        params.append(max(1, min(int(limit), 500)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            results.append(
                {
                    "entry_id": int(row["entry_id"]),
                    "run_id": row["run_id"],
                    "edition_id": row["edition_id"],
                    "config_hash": row["config_hash"],
                    "event_type": row["event_type"],
                    "ndcg_at_k": float(row["ndcg_at_k"]),
                    "ild_score": float(row["ild_score"]),
                    "ood_rejected": int(row["ood_rejected"]),
                    "slot_conserved": bool(row["slot_conserved"]),
                    "payload": json.loads(row["payload_json"]),
                    "created_at": row["created_at"],
                }
            )
        return results
