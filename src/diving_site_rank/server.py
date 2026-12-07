"""Standard-library ThreadingHTTPServer API for diving site ranking modules."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

from .boat_fatigue_damper import DiveSequenceCandidate, DiverFatigueState
from .boat_booking import (
    BoatBookingError,
    BookingRequest,
)
from .dive_cert_scorer import DiveQueryBatchItem, candidate_from_dict
from .pipeline import DivingRankPipeline
from .reef_wreck_diversifier import TerrainCandidate
from .slacktide_vis_decay import TideDecayRequest


ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service liveness and active policy stamp"},
    {"method": "GET", "path": "/routes", "description": "Available API endpoint catalog"},
    {"method": "POST", "path": "/api/v1/diving/rerank", "description": "Full end-to-end diving site rerank pipeline (boat-trip aware)"},
    {"method": "POST", "path": "/api/v1/diving/cert/score", "description": "M1 batch-invariant cert & OOD scoring"},
    {"method": "POST", "path": "/api/v1/diving/tide/decay", "description": "M2 half-open slack-tide visibility decay"},
    {"method": "POST", "path": "/api/v1/diving/terrain/diversify", "description": "M3 terrain MMR & safe NDCG/ILD"},
    {"method": "POST", "path": "/api/v1/diving/quota/allocate", "description": "M4 Hamilton depth/terrain quota allocation"},
    {"method": "POST", "path": "/api/v1/diving/fatigue/dampen", "description": "M5 boat fatigue & reverse-profile damping"},
    {"method": "POST", "path": "/api/v1/diving/policy/update", "description": "M6 policy WAL update & cache invalidation"},
    {"method": "GET", "path": "/api/v1/diving/journal", "description": "M7 rerank journal entries & aggregate metrics"},
    {"method": "POST", "path": "/api/v1/diving/boat/trips", "description": "Register/upsert a dive-boat trip with per-site seat inventory"},
    {"method": "GET", "path": "/api/v1/diving/boat/trips/{trip_id}", "description": "Boat trip availability, booked seats, and waitlist demand"},
    {"method": "POST", "path": "/api/v1/diving/boat/bookings", "description": "Atomic idempotent boat seat confirmation (last-seat safe)"},
    {"method": "POST", "path": "/api/v1/diving/boat/book", "description": "Alias for POST /api/v1/diving/boat/bookings"},
    {"method": "POST", "path": "/api/v1/diving/boat/waitlist", "description": "Join the certified depth-band waitlist for a boat trip"},
    {"method": "GET", "path": "/api/v1/diving/boat/waitlist", "description": "List waitlist entries and certified demand per depth band"},
    {"method": "POST", "path": "/api/v1/diving/boat/reallocate", "description": "Boat-booking-aware depth quota reallocation decision"},
]


class DivingHTTPHandler(BaseHTTPRequestHandler):
    """JSON-only HTTP handler delegating to DivingRankPipeline and subpackage services."""

    pipeline: DivingRankPipeline

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            raise ValueError("Request body must be non-empty JSON")
        raw = self.rfile.read(length).decode("utf-8")
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("JSON root must be an object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/healthz":
            edition_id, config_hash, version_seq = self.pipeline.policy_service.active_stamp
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "diving_site_rank",
                    "edition_id": edition_id,
                    "config_hash": config_hash,
                    "version_seq": version_seq,
                },
            )
            return

        if parsed.path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
            return

        if parsed.path == "/api/v1/diving/journal":
            qs = parse_qs(parsed.query)
            limit = int(qs.get("limit", ["25"])[0])
            run_id = qs.get("run_id", [None])[0]
            edition_id = qs.get("edition_id", [None])[0]
            entries = self.pipeline.journal_service.list_entries(
                run_id=run_id,
                edition_id=edition_id,
                limit=limit,
            )
            summary = asdict(self.pipeline.journal_service.summarize(edition_id=edition_id))
            self._send_json(HTTPStatus.OK, {"entries": entries, "summary": summary})
            return

        if parsed.path in (
            "/api/v1/diving/boat/bookings",
            "/api/v1/diving/boat/reservations",
            "/api/v1/diving/bookings",
        ):
            qs = parse_qs(parsed.query)
            trip_id = qs.get("trip_id", [None])[0]
            diver_id = qs.get("diver_id", [None])[0]
            limit = int(qs.get("limit", ["100"])[0])
            receipts = self.pipeline.boat_booking_service.list_bookings(
                trip_id=trip_id, diver_id=diver_id, limit=limit
            )
            self._send_json(
                HTTPStatus.OK,
                {"bookings": [r.to_dict() for r in receipts], "count": len(receipts)},
            )
            return

        if parsed.path == "/api/v1/diving/boat/waitlist":
            qs = parse_qs(parsed.query)
            trip_id = qs.get("trip_id", [None])[0]
            depth_band = qs.get("depth_band", [None])[0]
            if not trip_id:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "validation_error", "detail": "query parameter trip_id is required"},
                )
                return
            entries = self.pipeline.boat_booking_service.list_waitlist(
                trip_id=trip_id, depth_band=depth_band
            )
            demand = self.pipeline.boat_booking_service.waitlist_demand(trip_id)
            self._send_json(
                HTTPStatus.OK,
                {
                    "trip_id": trip_id,
                    "waitlist_demand": demand,
                    "entries": [e.to_dict() for e in entries],
                },
            )
            return

        if parsed.path == "/api/v1/diving/boat/trips":
            trips = self.pipeline.boat_booking_service.list_trips()
            self._send_json(
                HTTPStatus.OK,
                {"trips": [t.to_dict() for t in trips], "count": len(trips)},
            )
            return

        boat_trip_prefixes = ("/api/v1/diving/boat/trips/", "/api/v1/diving/boat/trip/")
        matched_prefix = next((p for p in boat_trip_prefixes if parsed.path.startswith(p)), None)
        if matched_prefix is not None:
            trip_id = parsed.path[len(matched_prefix):].strip("/")
            if not trip_id or "/" in trip_id:
                self._send_json(
                    HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": parsed.path}
                )
                return
            try:
                availability = self.pipeline.boat_booking_service.availability(trip_id)
            except BoatBookingError as exc:
                self._send_json(exc.http_status, {"error": exc.code, "detail": str(exc)})
                return
            self._send_json(HTTPStatus.OK, availability.to_dict())
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": parsed.path})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_json", "detail": str(exc)})
            return

        try:
            if parsed.path == "/api/v1/diving/rerank":
                res = self.pipeline.run_rerank(body)
                self._send_json(HTTPStatus.OK, res.to_dict())
                return

            if parsed.path == "/api/v1/diving/cert/score":
                batch_raw = body.get("queries", [body])
                items = [
                    DiveQueryBatchItem(
                        query_id=str(q.get("query_id", "q1")),
                        diver_cert=str(q.get("diver_cert", "AOW")),
                        target_depth_m=float(q.get("target_depth_m", 24.0)),
                        candidates=tuple(candidate_from_dict(c) for c in q.get("candidates", [])),
                        valid_mask=tuple(bool(c.get("valid", True)) for c in q.get("candidates", [])),
                    )
                    for q in batch_raw
                ]
                scored = [asdict(s) for s in self.pipeline.cert_service.score_batch(items)]
                self._send_json(HTTPStatus.OK, {"scores": scored})
                return

            if parsed.path == "/api/v1/diving/tide/decay":
                reqs = [
                    TideDecayRequest(
                        site_id=str(r["site_id"]),
                        dive_minute_of_day=int(r["dive_minute_of_day"]),
                        base_visibility_m=float(r.get("base_visibility_m", 15.0)),
                        current_knots=float(r.get("current_knots", 0.8)),
                        terrain=str(r.get("terrain", "coral_reef")),
                    )
                    for r in body.get("requests", [body])
                ]
                results = [asdict(item) for item in self.pipeline.tide_service.evaluate_batch(reqs)]
                self._send_json(
                    HTTPStatus.OK,
                    {"results": results, "cache": self.pipeline.tide_service.cache_stats()},
                )
                return

            if parsed.path == "/api/v1/diving/terrain/diversify":
                cands = [
                    TerrainCandidate(
                        site_id=str(c["site_id"]),
                        terrain=str(c.get("terrain", "coral_reef")),
                        max_depth_m=float(c.get("max_depth_m", 20.0)),
                        current_knots=float(c.get("current_knots", 0.8)),
                        effective_visibility_m=float(c.get("effective_visibility_m", 18.0)),
                        relevance_score=float(c.get("relevance_score", 0.5)),
                        ground_truth_grade=float(c.get("ground_truth_grade", 0.0)),
                    )
                    for c in body.get("candidates", [])
                ]
                out = self.pipeline.diversifier_service.diversify(cands, top_k=int(body.get("top_k", 8)))
                self._send_json(HTTPStatus.OK, asdict(out))
                return

            if parsed.path == "/api/v1/diving/quota/allocate":
                plan, conflicts = self.pipeline.quota_service.allocate_slots(
                    total_slots=int(body.get("total_slots", 10)),
                    weights_override=body.get("weights"),
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"plan": asdict(plan), "conflict_notes": list(conflicts)},
                )
                return

            if parsed.path == "/api/v1/diving/fatigue/dampen":
                st_raw = body.get("fatigue_state", {})
                state = DiverFatigueState(
                    prior_dives_count=int(st_raw.get("prior_dives_count", 0)),
                    prior_max_depth_m=float(st_raw.get("prior_max_depth_m", 0.0)),
                    surface_interval_min=int(st_raw.get("surface_interval_min", 90)),
                    cumulative_boat_minutes=float(st_raw.get("cumulative_boat_minutes", 0.0)),
                    is_tech_schedule=bool(st_raw.get("is_tech_schedule", False)),
                )
                seq = [
                    DiveSequenceCandidate(
                        site_id=str(c["site_id"]),
                        max_depth_m=float(c["max_depth_m"]),
                        boat_minutes=float(c.get("boat_minutes", 20.0)),
                        current_knots=float(c.get("current_knots", 0.8)),
                        base_utility=float(c.get("base_utility", 1.0)),
                    )
                    for c in body.get("candidates", [])
                ]
                damped = [asdict(d) for d in self.pipeline.fatigue_service.dampen_candidates(seq, state)]
                self._send_json(HTTPStatus.OK, {"damped": damped})
                return

            if parsed.path == "/api/v1/diving/policy/update":
                report = self.pipeline.apply_policy_update(body)
                self._send_json(HTTPStatus.OK, report)
                return

            if parsed.path in (
                "/api/v1/diving/boat/trips",
                "/api/v1/diving/boat/trip",
                "/api/v1/diving/boat/trips/register",
                "/api/v1/diving/boat/trips/create",
                "/api/v1/diving/boat/trip/create",
            ):
                trip_payload = body.get("trip", body) if isinstance(body.get("trip"), dict) else body
                spec = self.pipeline.boat_booking_service.register_trip(trip_payload)
                availability = self.pipeline.boat_booking_service.availability(spec.trip_id)
                self._send_json(
                    HTTPStatus.OK,
                    {"trip": spec.to_dict(), "availability": availability.to_dict()},
                )
                return

            if parsed.path in (
                "/api/v1/diving/boat/bookings",
                "/api/v1/diving/boat/booking",
                "/api/v1/diving/boat/book",
                "/api/v1/diving/boat/reserve",
                "/api/v1/diving/boat/reservations",
                "/api/v1/diving/boat/seats",
                "/api/v1/diving/boat/seat",
                "/api/v1/diving/bookings",
            ):
                booking_payload = body.get("booking", body) if isinstance(body.get("booking"), dict) else body
                request = BookingRequest.from_dict(booking_payload)
                receipt, replayed = self.pipeline.boat_booking_service.confirm_booking_with_replay(request)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": receipt.status,
                        "replayed": replayed,
                        "idempotent_replay": replayed,
                        "receipt": receipt.to_dict(),
                    },
                )
                return

            if parsed.path in ("/api/v1/diving/boat/waitlist", "/api/v1/diving/boat/waitlist/join"):
                entry = self.pipeline.boat_booking_service.add_waitlist_entry(body)
                self._send_json(HTTPStatus.OK, {"status": entry.status, "entry": entry.to_dict()})
                return

            if parsed.path in (
                "/api/v1/diving/boat/reallocate",
                "/api/v1/diving/boat/quota/reallocate",
                "/api/v1/diving/quota/reallocate",
                "/api/v1/diving/quota/reallocation",
            ):
                trip_id = str(body["trip_id"])
                diver_cert = str(body.get("diver_cert", "AOW")).upper()
                planned_quota = body.get("planned_quota") or body.get("quota") or {}
                candidates = body.get("candidates")
                if candidates:
                    reconciliation = self.pipeline.boat_booking_service.reconcile_slate(
                        trip_id=trip_id,
                        diver_cert=diver_cert,
                        candidates=candidates,
                        top_k=int(body.get("top_k", 8)),
                        weights=body.get("weights"),
                    )
                    self._send_json(HTTPStatus.OK, reconciliation.to_dict())
                    return
                decision = self.pipeline.boat_booking_service.decide_quota_reallocation(
                    trip_id=trip_id,
                    diver_cert=diver_cert,
                    planned_quota=planned_quota,
                    candidate_bands=body.get("candidate_bands", ()),
                    eligible_bands=body.get("eligible_bands", ()),
                    eligible_site_counts=body.get("eligible_site_counts"),
                    destination_weights=body.get("weights"),
                )
                self._send_json(HTTPStatus.OK, decision.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": parsed.path})
        except BoatBookingError as exc:
            self._send_json(
                exc.http_status,
                {"error": exc.code, "detail": str(exc), "details": exc.details},
            )
        except (KeyError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "validation_error", "detail": str(exc)})
        except Exception as exc:  # pragma: no cover
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal_error", "detail": str(exc)})


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    state_dir: str | None = None,
    config_path: str | None = None,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer bound to a DivingRankPipeline."""
    pipeline = DivingRankPipeline(state_dir=state_dir, config_path=config_path)

    class _BoundHandler(DivingHTTPHandler):
        pass

    _BoundHandler.pipeline = pipeline
    return ThreadingHTTPServer((host, int(port)), _BoundHandler)


def serve_forever(
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    state_dir: str | None = None,
    config_path: str | None = None,
) -> None:
    """Run blocking ThreadingHTTPServer until interrupted."""
    server = create_server(host=host, port=port, state_dir=state_dir, config_path=config_path)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for `python3 -m diving_site_rank.server`."""
    parser = argparse.ArgumentParser(description="Diving site ranking HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--config", default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    serve_forever(host=args.host, port=args.port, state_dir=args.state_dir, config_path=args.config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
