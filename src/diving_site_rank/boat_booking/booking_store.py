"""SQLite WAL persistence for boat trips, idempotent receipts, and the waitlist.

Every seat confirmation runs inside a single ``BEGIN IMMEDIATE`` transaction with
conditional capacity updates (``booked_seats + ? <= total_seats``). Together with
the ``UNIQUE(idempotency_key)`` constraint this guarantees:

* the last seat is confirmed to exactly one concurrent requester;
* a retried confirmed key returns the stored original receipt without touching
  inventory a second time;
* confirmed bookings can never be overwritten or displaced by quota planning.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..core.marine_store import MarineSQLiteStore, atomic_write_json, utc_now_iso
from ..depth_quota_allocator.depth_quota import classify_depth_band
from .contracts import (
    BOOKING_STATUS_CONFIRMED,
    WAITLIST_STATUS_WAITING,
    BookingReceipt,
    BookingRequest,
    BoatSiteSpec,
    BoatTripSpec,
    BoatTripNotFoundError,
    BoatSiteNotRegisteredError,
    IdempotencyConflictError,
    InvalidBoatTripError,
    SeatCapacityExhaustedError,
    WaitlistEntry,
)


def payload_fingerprint(request: BookingRequest) -> str:
    """Stable SHA-256 fingerprint of the booking's essential fields."""
    canonical = json.dumps(request.fingerprint_payload(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def new_receipt_id() -> str:
    return f"RCPT-{uuid.uuid4().hex[:16].upper()}"


def new_waitlist_position() -> int:
    return 0  # position is derived from waitlist_id ordering on read


class BoatBookingRepository:
    """Thread-safe-ish SQLite repository sharing the pipeline's MarineSQLiteStore DB."""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS boat_trips (
        trip_id TEXT PRIMARY KEY,
        total_seats INTEGER NOT NULL,
        booked_seats INTEGER NOT NULL DEFAULT 0,
        spec_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS boat_trip_sites (
        trip_id TEXT NOT NULL,
        site_id TEXT NOT NULL,
        depth_band TEXT NOT NULL,
        max_depth_m REAL,
        terrain TEXT,
        total_seats INTEGER NOT NULL,
        booked_seats INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (trip_id, site_id),
        FOREIGN KEY (trip_id) REFERENCES boat_trips(trip_id)
    );
    CREATE TABLE IF NOT EXISTS boat_bookings (
        receipt_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        trip_id TEXT NOT NULL,
        diver_id TEXT NOT NULL,
        diver_cert TEXT NOT NULL,
        site_id TEXT,
        depth_band TEXT,
        seats INTEGER NOT NULL,
        status TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_boat_bookings_trip ON boat_bookings(trip_id);
    CREATE INDEX IF NOT EXISTS idx_boat_bookings_diver ON boat_bookings(diver_id);
    CREATE TABLE IF NOT EXISTS boat_waitlist (
        waitlist_id INTEGER PRIMARY KEY AUTOINCREMENT,
        trip_id TEXT NOT NULL,
        diver_id TEXT NOT NULL,
        diver_cert TEXT NOT NULL,
        depth_band TEXT NOT NULL,
        site_id TEXT,
        status TEXT NOT NULL DEFAULT 'WAITING',
        idempotency_key TEXT,
        created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_boat_waitlist_trip_band
        ON boat_waitlist(trip_id, depth_band, status);
    """

    def __init__(self, store: MarineSQLiteStore) -> None:
        self.store = store
        self.db_path: Path = Path(store.db_path)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(self.SCHEMA)
        finally:
            conn.close()

    # --- Trip inventory ----------------------------------------------------

    def upsert_trip(self, spec: BoatTripSpec) -> BoatTripSpec:
        """Persist a trip and its site inventory, preserving confirmed booked counts."""
        if not spec.trip_id or not str(spec.trip_id).strip():
            raise InvalidBoatTripError("trip_id is required")
        capacity = int(spec.capacity)
        if capacity <= 0:
            raise InvalidBoatTripError(f"boat trip {spec.trip_id} must have positive capacity")
        seen_sites: set[str] = set()
        normalized_sites: list[BoatSiteSpec] = []
        for site in spec.sites:
            if not site.site_id or not str(site.site_id).strip():
                raise InvalidBoatTripError("each boat site requires site_id")
            if site.site_id in seen_sites:
                raise InvalidBoatTripError(f"duplicate site_id {site.site_id} on trip {spec.trip_id}")
            seen_sites.add(site.site_id)
            seats = int(site.total_seats)
            if seats < 0:
                raise InvalidBoatTripError(f"negative seats for site {site.site_id}")
            band = site.depth_band or (
                classify_depth_band(site.max_depth_m) if site.max_depth_m is not None else "mid_18_30m"
            )
            normalized_sites.append(
                BoatSiteSpec(
                    site_id=site.site_id,
                    total_seats=seats,
                    depth_band=band,
                    max_depth_m=site.max_depth_m,
                    terrain=site.terrain,
                )
            )

        now = utc_now_iso()
        spec_to_store = BoatTripSpec(
            trip_id=spec.trip_id,
            total_seats=capacity,
            sites=tuple(normalized_sites),
            departure_at=spec.departure_at,
            route=spec.route,
            metadata=dict(spec.metadata),
        )
        serialized = json.dumps(spec_to_store.to_dict(), sort_keys=True, ensure_ascii=False)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT booked_seats FROM boat_trips WHERE trip_id=?", (spec.trip_id,)
            ).fetchone()
            if existing is not None and int(existing["booked_seats"]) > capacity:
                raise InvalidBoatTripError(
                    f"cannot shrink trip {spec.trip_id} capacity below "
                    f"{int(existing['booked_seats'])} confirmed seats"
                )
            conn.execute(
                """
                INSERT INTO boat_trips (trip_id, total_seats, booked_seats, spec_json, created_at, updated_at)
                VALUES (?, ?, 0, ?, ?, ?)
                ON CONFLICT(trip_id) DO UPDATE SET
                    total_seats=excluded.total_seats,
                    spec_json=excluded.spec_json,
                    updated_at=excluded.updated_at
                """,
                (spec.trip_id, capacity, serialized, now, now),
            )
            for site in normalized_sites:
                conn.execute(
                    """
                    INSERT INTO boat_trip_sites
                        (trip_id, site_id, depth_band, max_depth_m, terrain, total_seats, booked_seats)
                    VALUES (?, ?, ?, ?, ?, ?, 0)
                    ON CONFLICT(trip_id, site_id) DO UPDATE SET
                        depth_band=excluded.depth_band,
                        max_depth_m=excluded.max_depth_m,
                        terrain=excluded.terrain,
                        total_seats=excluded.total_seats
                    """,
                    (
                        spec.trip_id,
                        site.site_id,
                        site.depth_band,
                        site.max_depth_m,
                        site.terrain,
                        site.total_seats,
                    ),
                )
                row = conn.execute(
                    "SELECT booked_seats FROM boat_trip_sites WHERE trip_id=? AND site_id=?",
                    (spec.trip_id, site.site_id),
                ).fetchone()
                if row is not None and int(row["booked_seats"]) > int(site.total_seats):
                    raise InvalidBoatTripError(
                        f"cannot shrink site {site.site_id} seats below "
                        f"{int(row['booked_seats'])} confirmed bookings"
                    )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        snapshot_dir = Path(self.store.state_dir) / "boat_trips"
        atomic_write_json(snapshot_dir / f"{spec.trip_id}.json", spec_to_store.to_dict())
        return spec_to_store

    def get_trip_spec(self, trip_id: str) -> BoatTripSpec | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT spec_json FROM boat_trips WHERE trip_id=?", (trip_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return BoatTripSpec.from_dict(json.loads(row["spec_json"]))

    def require_trip_spec(self, trip_id: str) -> BoatTripSpec:
        spec = self.get_trip_spec(trip_id)
        if spec is None:
            raise BoatTripNotFoundError(f"boat trip {trip_id!r} is not registered")
        return spec

    def get_inventory_rows(self, trip_id: str) -> list[sqlite3.Row]:
        conn = self._connect()
        try:
            return list(
                conn.execute(
                    "SELECT site_id, depth_band, total_seats, booked_seats "
                    "FROM boat_trip_sites WHERE trip_id=? ORDER BY site_id",
                    (trip_id,),
                ).fetchall()
            )
        finally:
            conn.close()

    def get_trip_row(self, trip_id: str) -> sqlite3.Row | None:
        conn = self._connect()
        try:
            return conn.execute(
                "SELECT trip_id, total_seats, booked_seats FROM boat_trips WHERE trip_id=?",
                (trip_id,),
            ).fetchone()
        finally:
            conn.close()

    def list_trip_ids(self, limit: int = 200) -> list[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT trip_id FROM boat_trips ORDER BY rowid DESC LIMIT ?",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        finally:
            conn.close()
        return [str(row["trip_id"]) for row in rows]

    # --- Atomic booking ----------------------------------------------------

    def find_receipt_by_key(self, idempotency_key: str) -> BookingReceipt | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM boat_bookings WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_receipt(row) if row is not None else None

    def find_receipt_by_id(self, receipt_id: str) -> BookingReceipt | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM boat_bookings WHERE receipt_id=?", (receipt_id,)
            ).fetchone()
        finally:
            conn.close()
        return self._row_to_receipt(row) if row is not None else None

    def list_receipts(self, *, trip_id: str | None = None, diver_id: str | None = None, limit: int = 200) -> list[BookingReceipt]:
        clauses: list[str] = []
        params: list[Any] = []
        if trip_id:
            clauses.append("trip_id = ?")
            params.append(trip_id)
        if diver_id:
            clauses.append("diver_id = ?")
            params.append(diver_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 1000)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM boat_bookings {where} ORDER BY rowid DESC LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        return [self._row_to_receipt(row) for row in rows]

    def confirm_booking_atomic(
        self,
        request: BookingRequest,
        *,
        cert_eligible: bool = True,
        required_band_cap: float | None = None,
    ) -> tuple[BookingReceipt, bool]:
        """Atomically confirm a booking.

        Returns ``(receipt, replayed)``. A retried idempotency key returns the
        original receipt with ``replayed=True`` and performs no inventory update.
        Raises domain errors on missing trip/site or exhausted capacity.
        """
        fingerprint = payload_fingerprint(request)
        receipt_id = new_receipt_id()
        created_at = utc_now_iso()

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")

            existing = conn.execute(
                "SELECT * FROM boat_bookings WHERE idempotency_key=?",
                (request.idempotency_key,),
            ).fetchone()
            if existing is not None:
                if str(existing["payload_hash"]) != fingerprint:
                    conn.execute("ROLLBACK")
                    raise IdempotencyConflictError(
                        f"idempotency key {request.idempotency_key!r} was already used "
                        "for a different booking payload",
                        code="idempotency_key_payload_mismatch",
                        details={"idempotency_key": request.idempotency_key},
                    )
                conn.execute("COMMIT")
                return self._row_to_receipt(existing), True

            trip = conn.execute(
                "SELECT trip_id, total_seats, booked_seats FROM boat_trips WHERE trip_id=?",
                (request.trip_id,),
            ).fetchone()
            if trip is None:
                conn.execute("ROLLBACK")
                raise BoatTripNotFoundError(f"boat trip {request.trip_id!r} is not registered")

            seats = int(request.seats)

            # Trip-level (whole-boat) seat counter: guards the literal last seat.
            trip_cur = conn.execute(
                "UPDATE boat_trips SET booked_seats = booked_seats + ? "
                "WHERE trip_id = ? AND booked_seats + ? <= total_seats",
                (seats, request.trip_id, seats),
            )
            if trip_cur.rowcount != 1:
                conn.execute("ROLLBACK")
                raise SeatCapacityExhaustedError(
                    f"boat trip {request.trip_id} has no remaining seats for {seats} request(s)",
                    code="booking_sold_out",
                    details={
                        "trip_id": request.trip_id,
                        "remaining_seats": max(0, int(trip["total_seats"]) - int(trip["booked_seats"])),
                        "requested_seats": seats,
                    },
                )

            # Optional per-site inventory counter.
            if request.site_id is not None:
                site_row = conn.execute(
                    "SELECT depth_band, total_seats, booked_seats FROM boat_trip_sites "
                    "WHERE trip_id=? AND site_id=?",
                    (request.trip_id, request.site_id),
                ).fetchone()
                if site_row is None:
                    conn.execute("ROLLBACK")
                    raise BoatSiteNotRegisteredError(
                        f"site {request.site_id!r} is not served by boat trip {request.trip_id!r}",
                        details={"trip_id": request.trip_id, "site_id": request.site_id},
                    )
                site_cur = conn.execute(
                    "UPDATE boat_trip_sites SET booked_seats = booked_seats + ? "
                    "WHERE trip_id = ? AND site_id = ? AND booked_seats + ? <= total_seats",
                    (seats, request.trip_id, request.site_id, seats),
                )
                if site_cur.rowcount != 1:
                    conn.execute("ROLLBACK")
                    raise SeatCapacityExhaustedError(
                        f"site {request.site_id} on trip {request.trip_id} has no remaining seats",
                        code="site_seats_exhausted",
                        details={
                            "trip_id": request.trip_id,
                            "site_id": request.site_id,
                            "remaining_seats": max(0, int(site_row["total_seats"]) - int(site_row["booked_seats"])),
                            "requested_seats": seats,
                        },
                    )
                band = str(site_row["depth_band"])
            else:
                band = request.depth_band

            if not cert_eligible and required_band_cap is not None:
                # Roll back the seat increments and reject the booking.
                conn.execute("ROLLBACK")
                from .contracts import CertEligibilityError

                raise CertEligibilityError(
                    f"diver cert {request.diver_cert} cannot book band {band} "
                    f"(requires depth cap {required_band_cap:g}m)",
                    details={"diver_cert": request.diver_cert, "depth_band": band},
                )

            receipt = BookingReceipt(
                receipt_id=receipt_id,
                idempotency_key=request.idempotency_key,
                trip_id=request.trip_id,
                diver_id=request.diver_id,
                diver_cert=request.diver_cert,
                site_id=request.site_id,
                depth_band=band,
                seats=seats,
                status=BOOKING_STATUS_CONFIRMED,
                created_at=created_at,
                payload_hash=fingerprint,
            )
            conn.execute(
                """
                INSERT INTO boat_bookings (
                    receipt_id, idempotency_key, trip_id, diver_id, diver_cert,
                    site_id, depth_band, seats, status, payload_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.idempotency_key,
                    receipt.trip_id,
                    receipt.diver_id,
                    receipt.diver_cert,
                    receipt.site_id,
                    receipt.depth_band,
                    receipt.seats,
                    receipt.status,
                    receipt.payload_hash,
                    receipt.created_at,
                ),
            )
            conn.execute("COMMIT")
            return receipt, False
        except sqlite3.IntegrityError:
            # Concurrent insertion of the same idempotency key: the winner committed;
            # re-read and return the original receipt.
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            existing = self.find_receipt_by_key(request.idempotency_key)
            if existing is not None:
                return existing, True
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # --- Waitlist ----------------------------------------------------------

    def add_waitlist(
        self,
        *,
        trip_id: str,
        diver_id: str,
        diver_cert: str,
        depth_band: str,
        site_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> WaitlistEntry:
        created_at = utc_now_iso()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                dup = conn.execute(
                    "SELECT * FROM boat_waitlist WHERE idempotency_key=?", (idempotency_key,)
                ).fetchone()
                if dup is not None:
                    conn.execute("COMMIT")
                    return self._row_to_waitlist(dup)
            cur = conn.execute(
                """
                INSERT INTO boat_waitlist
                    (trip_id, diver_id, diver_cert, depth_band, site_id, status, idempotency_key, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trip_id,
                    diver_id,
                    diver_cert.upper(),
                    depth_band,
                    site_id,
                    WAITLIST_STATUS_WAITING,
                    idempotency_key,
                    created_at,
                ),
            )
            row_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM boat_waitlist WHERE waitlist_id=?", (row_id,)).fetchone()
            conn.execute("COMMIT")
            return self._row_to_waitlist(row)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def list_waitlist(
        self,
        *,
        trip_id: str | None = None,
        depth_band: str | None = None,
        status: str | None = WAITLIST_STATUS_WAITING,
        limit: int = 500,
    ) -> list[WaitlistEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if trip_id:
            clauses.append("trip_id = ?")
            params.append(trip_id)
        if depth_band:
            clauses.append("depth_band = ?")
            params.append(depth_band)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(int(limit), 2000)))
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM boat_waitlist {where} ORDER BY waitlist_id ASC LIMIT ?",
                params,
            ).fetchall()
        finally:
            conn.close()
        return [self._row_to_waitlist(row, position=idx + 1) for idx, row in enumerate(rows)]

    # --- Row mapping --------------------------------------------------------

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> BookingReceipt:
        return BookingReceipt(
            receipt_id=str(row["receipt_id"]),
            idempotency_key=str(row["idempotency_key"]),
            trip_id=str(row["trip_id"]),
            diver_id=str(row["diver_id"]),
            diver_cert=str(row["diver_cert"]),
            site_id=(str(row["site_id"]) if row["site_id"] is not None else None),
            depth_band=(str(row["depth_band"]) if row["depth_band"] is not None else None),
            seats=int(row["seats"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            payload_hash=str(row["payload_hash"]),
        )

    @staticmethod
    def _row_to_waitlist(row: sqlite3.Row, *, position: int | None = None) -> WaitlistEntry:
        return WaitlistEntry(
            waitlist_id=int(row["waitlist_id"]),
            trip_id=str(row["trip_id"]),
            diver_id=str(row["diver_id"]),
            diver_cert=str(row["diver_cert"]),
            depth_band=str(row["depth_band"]),
            site_id=(str(row["site_id"]) if row["site_id"] is not None else None),
            status=str(row["status"]),
            position=position if position is not None else int(row["waitlist_id"]),
            created_at=str(row["created_at"]),
        )


__all__ = ["BoatBookingRepository", "payload_fingerprint", "new_receipt_id"]
