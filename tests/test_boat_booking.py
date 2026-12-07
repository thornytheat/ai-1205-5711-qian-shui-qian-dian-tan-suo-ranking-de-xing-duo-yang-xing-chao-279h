"""Tests for the dive-boat reservation subsystem and its pipeline/API integration.

Covers the task invariants:

* rerank slates reflect the same boat trip's actually bookable sites/seats;
* certificate-blocked deep quota is spilled to shallow bands only when the trip
  has no certified waiting deep demand;
* reallocation never displaces already-confirmed receipts;
* concurrent submissions for the last seat confirm exactly one diver;
* a retried confirmed booking returns the original receipt without double occupancy.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from diving_site_rank.boat_booking import (
    BoatBookingService,
    BoatSiteSpec,
    BoatTripSpec,
    BookingRequest,
    IdempotencyConflictError,
    SeatCapacityExhaustedError,
    decide_quota_reallocation,
)
from diving_site_rank.pipeline import DivingRankPipeline
from diving_site_rank.server import create_server


SAMPLE_QUERY_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "candidates_marine.json"


def _aow_query() -> dict:
    """First sample query: AOW diver with two DEEP-only sites (34m, 38m) blocked."""
    data = json.loads(SAMPLE_QUERY_PATH.read_text(encoding="utf-8"))
    return json.loads(json.dumps(data["queries"][0]))


def _boat_payload(query: dict, *, trip_id: str = "boat_palau_am_01", seats_per_site: int = 3,
                  total_seats: int = 20) -> dict:
    return {
        "trip_id": trip_id,
        "total_seats": total_seats,
        "sites": [{"site_id": c["site_id"], "seats": seats_per_site} for c in query["candidates"]],
    }


class TestBoatTripInventoryAndReceipts(unittest.TestCase):
    """Trip registration, availability projection, and receipt lookup."""

    def test_register_trip_and_availability_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            spec = svc.register_trip(
                BoatTripSpec(
                    trip_id="boat-1",
                    total_seats=6,
                    sites=(
                        BoatSiteSpec(site_id="site_a", total_seats=4, depth_band="shallow_0_18m"),
                        BoatSiteSpec(site_id="site_b", total_seats=2, depth_band="deep_30_40m"),
                    ),
                )
            )
            self.assertEqual(spec.capacity, 6)
            avail = svc.availability("boat-1")
            self.assertEqual((avail.total_seats, avail.booked_seats, avail.remaining_seats), (6, 0, 6))
            bands = avail.by_band
            self.assertEqual(bands["shallow_0_18m"]["remaining_seats"], 4)
            self.assertEqual(bands["deep_30_40m"]["remaining_seats"], 2)

            receipt = svc.confirm_booking(
                BookingRequest(
                    idempotency_key="k-1", trip_id="boat-1", diver_id="d1",
                    site_id="site_b", diver_cert="DEEP",
                )
            )
            self.assertEqual(receipt.status, "CONFIRMED")
            avail = svc.availability("boat-1")
            self.assertEqual(avail.booked_seats, 1)
            self.assertEqual(avail.remaining_seats, 5)
            self.assertEqual(avail.site_map()["site_b"].remaining_seats, 1)
            self.assertEqual(svc.get_receipt(receipt_id=receipt.receipt_id).idempotency_key, "k-1")

    def test_unknown_trip_and_unknown_site_raise_typed_errors(self) -> None:
        from diving_site_rank.boat_booking import BoatTripNotFoundError, BoatSiteNotRegisteredError

        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            with self.assertRaises(BoatTripNotFoundError):
                svc.availability("missing")
            svc.register_trip({"trip_id": "t", "total_seats": 2,
                               "sites": [{"site_id": "a", "seats": 1, "depth_band": "shallow_0_18m"}]})
            with self.assertRaises(BoatSiteNotRegisteredError):
                svc.confirm_booking({"idempotency_key": "k", "trip_id": "t",
                                     "diver_id": "d", "site_id": "ghost"})

    def test_cert_gate_blocks_deep_booking_for_ow_diver(self) -> None:
        from diving_site_rank.boat_booking import CertEligibilityError

        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "t", "total_seats": 4,
                               "sites": [{"site_id": "deep_a", "seats": 2,
                                          "depth_band": "deep_30_40m", "max_depth_m": 36.0}]})
            with self.assertRaises(CertEligibilityError):
                svc.confirm_booking({"idempotency_key": "ow-deep", "trip_id": "t",
                                     "diver_id": "ow1", "site_id": "deep_a", "diver_cert": "OW"})
            # Rejected attempt consumed nothing.
            self.assertEqual(svc.availability("t").booked_seats, 0)

    def test_idempotency_key_payload_mismatch_is_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "t", "total_seats": 4})
            svc.confirm_booking({"idempotency_key": "same-key", "trip_id": "t",
                                 "diver_id": "d1", "seats": 1})
            with self.assertRaises(IdempotencyConflictError):
                svc.confirm_booking({"idempotency_key": "same-key", "trip_id": "t",
                                     "diver_id": "d2", "seats": 2})

    def test_trip_cannot_shrink_below_confirmed_bookings(self) -> None:
        from diving_site_rank.boat_booking import InvalidBoatTripError

        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "t", "total_seats": 2,
                               "sites": [{"site_id": "a", "seats": 2, "depth_band": "shallow_0_18m"}]})
            svc.confirm_booking({"idempotency_key": "k1", "trip_id": "t", "diver_id": "d1", "site_id": "a"})
            svc.confirm_booking({"idempotency_key": "k2", "trip_id": "t", "diver_id": "d2", "site_id": "a"})
            with self.assertRaises(InvalidBoatTripError):
                svc.register_trip({"trip_id": "t", "total_seats": 1,
                                    "sites": [{"site_id": "a", "seats": 1, "depth_band": "shallow_0_18m"}]})
            # Original inventory and receipts survive the rejected shrink.
            self.assertEqual(svc.availability("t").site_map()["a"].total_seats, 2)
            self.assertEqual(len(svc.list_bookings(trip_id="t")), 2)


class TestIdempotentRetry(unittest.TestCase):
    """Timeout retries of one confirmed booking return the original receipt."""

    def test_sequential_retry_returns_original_receipt_and_no_double_occupancy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "t", "total_seats": 5})
            payload = {"idempotency_key": "order-7788", "trip_id": "t",
                       "diver_id": "diver_ada", "seats": 1, "diver_cert": "AOW"}
            first = svc.confirm_booking(payload)
            for _ in range(5):  # simulated timeout retries
                retried, replayed = svc.confirm_booking_with_replay(dict(payload))
                self.assertTrue(replayed)
                self.assertEqual(retried.receipt_id, first.receipt_id)
                self.assertEqual(retried.created_at, first.created_at)
            self.assertEqual(svc.availability("t").booked_seats, 1)
            self.assertEqual(len(svc.list_bookings(trip_id="t")), 1)
            self.assertEqual(svc.idempotent_replays, 5)

    def test_retry_survives_new_service_instance_same_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc1 = BoatBookingService(state_dir=tmp)
            svc1.register_trip({"trip_id": "t", "total_seats": 3})
            receipt = svc1.confirm_booking({"idempotency_key": "persist-key", "trip_id": "t",
                                           "diver_id": "d1"})
            svc2 = BoatBookingService(state_dir=tmp)
            replayed = svc2.confirm_booking({"idempotency_key": "persist-key", "trip_id": "t",
                                             "diver_id": "d1"})
            self.assertEqual(replayed.receipt_id, receipt.receipt_id)
            self.assertEqual(svc2.availability("t").booked_seats, 1)


class TestConcurrentLastSeat(unittest.TestCase):
    """Different divers submitting simultaneously: the last seat has exactly one owner."""

    def _run_concurrent(self, svc: BoatBookingService, key_prefix: str, workers: int) -> list[tuple[str, str | None]]:
        barrier = threading.Barrier(workers)

        def book(i: int) -> tuple[str, str | None]:
            barrier.wait()
            try:
                receipt = svc.confirm_booking(
                    {"idempotency_key": f"{key_prefix}-{i}", "trip_id": "race", "diver_id": f"d{i}"}
                )
                return ("confirmed", receipt.receipt_id)
            except SeatCapacityExhaustedError:
                return ("sold_out", None)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(book, range(workers)))

    def test_trip_level_last_seat_confirmed_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "race", "total_seats": 1})
            outcomes = self._run_concurrent(svc, "k", 24)
            confirmed = [o for o in outcomes if o[0] == "confirmed"]
            self.assertEqual(len(confirmed), 1, outcomes)
            self.assertEqual(sum(1 for o in outcomes if o[0] == "sold_out"), 23)
            avail = svc.availability("race")
            self.assertEqual(avail.booked_seats, 1)
            self.assertEqual(avail.remaining_seats, 0)
            receipts = svc.list_bookings(trip_id="race")
            self.assertEqual(len(receipts), 1)

    def test_site_level_last_seat_confirmed_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "race", "total_seats": 10,
                               "sites": [{"site_id": "only_site", "seats": 1,
                                          "depth_band": "shallow_0_18m"}]})

            def book(i: int) -> tuple[str, str | None]:
                try:
                    receipt = svc.confirm_booking(
                        {"idempotency_key": f"site-k-{i}", "trip_id": "race",
                         "diver_id": f"d{i}", "site_id": "only_site", "diver_cert": "OW"}
                    )
                    return ("confirmed", receipt.receipt_id)
                except SeatCapacityExhaustedError:
                    return ("sold_out", None)

            with ThreadPoolExecutor(max_workers=16) as pool:
                outcomes = list(pool.map(book, range(16)))
            self.assertEqual(sum(1 for o in outcomes if o[0] == "confirmed"), 1)
            site = svc.availability("race").site_map()["only_site"]
            self.assertEqual((site.booked_seats, site.remaining_seats), (1, 0))

    def test_concurrent_same_idempotency_key_yields_one_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "race", "total_seats": 5})
            barrier = threading.Barrier(10)

            def retry(_i: int) -> tuple[str, bool]:
                barrier.wait()
                receipt, replayed = svc.confirm_booking_with_replay(
                    {"idempotency_key": "shared-key", "trip_id": "race", "diver_id": "same-diver"}
                )
                return receipt.receipt_id, replayed

            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(retry, range(10)))
            self.assertEqual({rid for rid, _ in results}, {results[0][0]})
            self.assertEqual(sum(1 for _, replayed in results if not replayed), 1)
            self.assertEqual(svc.availability("race").booked_seats, 1)

    def test_concurrency_across_service_instances_sharing_db(self) -> None:
        """Separate service objects (e.g. multiple workers) share the SQLite file."""
        with tempfile.TemporaryDirectory() as tmp:
            BoatBookingService(state_dir=tmp).register_trip(
                {"trip_id": "race", "total_seats": 1}
            )

            def book(i: int) -> str:
                svc = BoatBookingService(state_dir=tmp)
                try:
                    svc.confirm_booking(
                        {"idempotency_key": f"multi-{i}", "trip_id": "race", "diver_id": f"d{i}"}
                    )
                    return "ok"
                except SeatCapacityExhaustedError:
                    return "sold"

            with ThreadPoolExecutor(max_workers=12) as pool:
                outcomes = list(pool.map(book, range(12)))
            self.assertEqual(outcomes.count("ok"), 1)
            svc = BoatBookingService(state_dir=tmp)
            self.assertEqual(svc.availability("race").booked_seats, 1)


class TestWaitlistDemandAndReallocationDecision(unittest.TestCase):
    """The quota-release gate driven by the trip's certified waitlist."""

    def test_uncertified_waiter_does_not_count_as_deep_demand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "t", "total_seats": 10,
                               "sites": [{"site_id": "deep", "seats": 5, "depth_band": "deep_30_40m"}]})
            svc.join_waitlist(trip_id="t", diver_id="ow1", diver_cert="OW", depth_band="deep_30_40m")
            svc.join_waitlist(trip_id="t", diver_id="deep1", diver_cert="DEEP", depth_band="deep_30_40m")
            demand = svc.waitlist_demand("t")
            self.assertEqual(demand.get("deep_30_40m"), 1)  # only the certified DEEP waiter

    def test_release_when_no_certified_waitlist(self) -> None:
        decision = decide_quota_reallocation(
            trip_id="t", diver_cert="AOW",
            planned_quota={"shallow_0_18m": 3, "mid_18_30m": 3, "deep_30_40m": 1, "tech_40m_plus": 1},
            candidate_bands={"shallow_0_18m", "mid_18_30m", "deep_30_40m"},
            eligible_bands={"shallow_0_18m", "mid_18_30m"},
            eligible_site_counts={"shallow_0_18m": 4, "mid_18_30m": 4},
            remaining_seats_by_band={"shallow_0_18m": 10, "mid_18_30m": 10,
                                     "deep_30_40m": 6, "tech_40m_plus": 4},
            waitlist_demand={},
            destination_weights={"shallow_0_18m": 0.35, "mid_18_30m": 0.35,
                                  "deep_30_40m": 0.2, "tech_40m_plus": 0.1},
        )
        self.assertEqual(decision.decision, "REALLOCATE")
        self.assertEqual(decision.released_quota["deep_30_40m"], 1)
        self.assertEqual(decision.held_quota["deep_30_40m"], 0)
        self.assertEqual(decision.effective_quota["deep_30_40m"], 0)
        self.assertEqual(decision.effective_quota["shallow_0_18m"], 4)
        self.assertEqual(decision.effective_quota["mid_18_30m"], 4)
        self.assertEqual(decision.selection_budget, 8)
        self.assertTrue(decision.conservation_ok)
        self.assertTrue(any(t.from_band == "deep_30_40m" and t.to_band == "shallow_0_18m"
                            for t in decision.transfers))

    def test_hold_when_certified_deep_waitlist_exists(self) -> None:
        decision = decide_quota_reallocation(
            trip_id="t", diver_cert="AOW",
            planned_quota={"shallow_0_18m": 3, "mid_18_30m": 3, "deep_30_40m": 1, "tech_40m_plus": 1},
            candidate_bands={"shallow_0_18m", "mid_18_30m", "deep_30_40m"},
            eligible_bands={"shallow_0_18m", "mid_18_30m"},
            eligible_site_counts={"shallow_0_18m": 4, "mid_18_30m": 4},
            remaining_seats_by_band={"shallow_0_18m": 10, "mid_18_30m": 10,
                                     "deep_30_40m": 6, "tech_40m_plus": 4},
            waitlist_demand={"deep_30_40m": 2},
            protected_confirmed_seats=3,
            destination_weights={"shallow_0_18m": 0.35, "mid_18_30m": 0.35,
                                  "deep_30_40m": 0.2, "tech_40m_plus": 0.1},
        )
        self.assertEqual(decision.decision, "HOLD_FOR_WAITLIST")
        self.assertEqual(decision.held_quota["deep_30_40m"], 1)
        self.assertEqual(decision.effective_quota["deep_30_40m"], 0)
        self.assertEqual(decision.protected_confirmed_seats, 3)
        self.assertEqual(decision.selection_budget, 7)
        self.assertTrue(decision.conservation_ok)
        self.assertTrue(any("HOLD_QUOTA_FOR_CERTIFIED_WAITLIST" in r for r in decision.reasons))

    def test_tech_diver_has_nothing_blocked(self) -> None:
        decision = decide_quota_reallocation(
            trip_id="t", diver_cert="TECH",
            planned_quota={"shallow_0_18m": 2, "mid_18_30m": 2, "deep_30_40m": 2, "tech_40m_plus": 2},
            candidate_bands={"shallow_0_18m", "mid_18_30m", "deep_30_40m", "tech_40m_plus"},
            eligible_bands={"shallow_0_18m", "mid_18_30m", "deep_30_40m", "tech_40m_plus"},
            eligible_site_counts={b: 2 for b in ["shallow_0_18m", "mid_18_30m",
                                                 "deep_30_40m", "tech_40m_plus"]},
            remaining_seats_by_band={b: 4 for b in ["shallow_0_18m", "mid_18_30m",
                                                     "deep_30_40m", "tech_40m_plus"]},
        )
        self.assertEqual(decision.decision, "NO_RELEASE")
        self.assertEqual(decision.blocked_bands, ())
        self.assertEqual(decision.selection_budget, 8)


class TestPipelineBoatIntegration(unittest.TestCase):
    """End-to-end rerank + boat trip integration."""

    def test_rerank_without_boat_context_keeps_legacy_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            out = pipe.run_rerank(_aow_query()).to_dict()
            self.assertIsNone(out["boat_trip_id"])
            self.assertIsNone(out["boat"])
            self.assertIsNone(out["quota_reallocation"])
            self.assertTrue(out["slot_conserved"])

    def test_inline_boat_trip_reallocates_blocked_deep_quota_to_shallow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            query = _aow_query()
            query["boat_trip"] = _boat_payload(query)
            out = pipe.run_rerank(query).to_dict()

            self.assertEqual(out["boat_trip_id"], "boat_palau_am_01")
            boat = out["boat"]
            decision = boat["reallocation"]
            self.assertEqual(decision["decision"], "REALLOCATE")
            self.assertEqual(decision["released_quota"]["deep_30_40m"], 1)
            self.assertTrue(decision["conservation_ok"])

            slate = out["final_slate"]
            self.assertEqual(len(slate), 8)  # all 8 cert-eligible shallow/mid sites
            slate_ids = {s["site_id"] for s in slate}
            # The two DEEP-only sites were cert-blocked and never enter the slate.
            self.assertNotIn("site_siaes_tunnel_deep", slate_ids)
            self.assertNotIn("site_peleliu_express", slate_ids)
            # Every slate item is an actually bookable site on the same trip.
            trip_site_ids = {s["site_id"] for s in query["boat_trip"]["sites"]}
            self.assertTrue(slate_ids <= trip_site_ids)
            self.assertTrue(all(s["bookable"] is True for s in slate))
            self.assertTrue(all(s["boat_trip_id"] == "boat_palau_am_01" for s in slate))
            self.assertTrue(all(s["boat_site_remaining_seats"] > 0 for s in slate))
            self.assertEqual(boat["excluded_off_trip_site_ids"], [])
            # Journal carries the boat decision audit fragment.
            entries = pipe.journal_service.list_entries(event_type="RERANK_RUN", limit=5)
            latest = entries[0]["payload"]
            self.assertEqual(latest["boat"]["trip_id"], "boat_palau_am_01")
            self.assertEqual(latest["boat"]["decision"], "REALLOCATE")

    def test_waitlist_hold_keeps_deep_quota_and_confirmed_booking_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            svc = pipe.boat_booking_service
            # Register the trip first, then create the booking situation.
            query = _aow_query()
            svc.register_trip(_boat_payload(query))
            deep_site = "site_siaes_tunnel_deep"
            confirmed = svc.confirm_booking(
                {"idempotency_key": "confirmed-deep-1", "trip_id": "boat_palau_am_01",
                 "diver_id": "deep_diver_9", "diver_cert": "DEEP", "site_id": deep_site}
            )
            svc.join_waitlist(
                trip_id="boat_palau_am_01", diver_id="deep_waiter_1",
                diver_cert="DEEP", depth_band="deep_30_40m", site_id=deep_site,
            )

            query2 = _aow_query()
            query2["boat_trip_id"] = "boat_palau_am_01"
            out = pipe.run_rerank(query2).to_dict()
            decision = out["boat"]["reallocation"]

            self.assertEqual(decision["decision"], "HOLD_FOR_WAITLIST")
            self.assertEqual(decision["held_quota"]["deep_30_40m"], 1)
            self.assertEqual(decision["selection_budget"], 7)
            self.assertEqual(decision["protected_confirmed_seats"], 1)
            self.assertEqual(decision["waitlist_demand"]["deep_30_40m"], 1)

            slate = out["final_slate"]
            self.assertEqual(len(slate), 7)
            self.assertFalse(any("deep" in s["depth_band"] or "tech" in s["depth_band"] for s in slate))

            # The confirmed receipt and its seat accounting are unchanged.
            again = svc.get_receipt(idempotency_key="confirmed-deep-1")
            self.assertEqual(again.receipt_id, confirmed.receipt_id)
            avail = svc.availability("boat_palau_am_01")
            self.assertEqual(avail.booked_seats, 1)
            site_avail = avail.site_map()[deep_site]
            self.assertEqual((site_avail.total_seats, site_avail.booked_seats,
                              site_avail.remaining_seats), (3, 1, 2))
            # Re-running the rerank does not create extra bookings.
            pipe.run_rerank(_aow_query() | {"boat_trip_id": "boat_palau_am_01"})
            self.assertEqual(len(svc.list_bookings(trip_id="boat_palau_am_01")), 1)

    def test_inline_waitlist_seed_drives_hold_in_single_rerank(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            query = _aow_query()
            query["boat_trip"] = _boat_payload(query)
            query["boat_waitlist"] = [
                {"diver_id": "deep_waiter_seed", "diver_cert": "DEEP",
                 "depth_band": "deep_30_40m", "site_id": "site_siaes_tunnel_deep"}
            ]
            out = pipe.run_rerank(query).to_dict()
            self.assertEqual(out["boat"]["reallocation"]["decision"], "HOLD_FOR_WAITLIST")
            self.assertEqual(len(out["final_slate"]), 7)

    def test_embedded_booking_is_idempotent_across_rerank_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            query = _aow_query()
            query["run_id"] = "rerun-booking-idem-01"
            query["boat_trip"] = _boat_payload(query, seats_per_site=5, total_seats=50)
            query["booking"] = {"diver_id": "diver_retry", "diver_cert": "AOW"}

            first = pipe.run_rerank(query).to_dict()
            receipt1 = first["boat"]["booking_receipt"]
            self.assertIsNotNone(receipt1)
            self.assertEqual(receipt1["status"], "CONFIRMED")
            booked_after_first = pipe.boat_booking_service.availability("boat_palau_am_01").booked_seats

            # Simulate a timeout retry of the SAME rerank request (same run_id).
            second = pipe.run_rerank(json.loads(json.dumps(query))).to_dict()
            receipt2 = second["boat"]["booking_receipt"]
            self.assertEqual(receipt2["receipt_id"], receipt1["receipt_id"])
            booked_after_second = pipe.boat_booking_service.availability("boat_palau_am_01").booked_seats
            self.assertEqual(booked_after_first, booked_after_second, 1)
            self.assertEqual(
                len(pipe.boat_booking_service.list_bookings(trip_id="boat_palau_am_01")), 1
            )

    def test_sold_out_and_off_trip_sites_are_excluded_from_slate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            query = _aow_query()
            shallow_ids = [c["site_id"] for c in query["candidates"] if c["max_depth_m"] <= 18.0]
            # The trip serves every candidate site, but only the four shallow
            # sites carry seats; the eligible mid sites are registered with zero
            # seats and must be reported as sold-out and dropped from the slate.
            site_seats = []
            for c in query["candidates"]:
                seats = 1 if c["site_id"] in shallow_ids else 0
                site_seats.append({"site_id": c["site_id"], "seats": seats})
            query["boat_trip"] = {
                "trip_id": "boat-shallow-only",
                "total_seats": len(shallow_ids),
                "sites": site_seats,
            }
            out = pipe.run_rerank(query).to_dict()
            boat = out["boat"]
            slate_ids = {s["site_id"] for s in out["final_slate"]}
            self.assertTrue(slate_ids <= set(shallow_ids))
            self.assertEqual(boat["excluded_off_trip_site_ids"], [])
            # Four eligible mid-band sites had zero inventory.
            self.assertEqual(
                set(boat["excluded_sold_out_site_ids"]),
                {"site_blue_corner_wall", "site_iro_maru_wreck",
                 "site_german_channel", "site_big_drop_off"},
            )
            self.assertTrue(all(s["bookable"] for s in out["final_slate"]))
            self.assertEqual(len(out["final_slate"]), len(shallow_ids))

            # A trip that only lists shallow sites reports the rest as off-trip.
            query2 = _aow_query()
            query2["boat_trip"] = {
                "trip_id": "boat-shallow-list",
                "total_seats": len(shallow_ids),
                "sites": [{"site_id": sid, "seats": 1} for sid in shallow_ids],
            }
            out2 = pipe.run_rerank(query2).to_dict()
            self.assertTrue({s["site_id"] for s in out2["final_slate"]} <= set(shallow_ids))
            self.assertGreater(len(out2["boat"]["excluded_off_trip_site_ids"]), 0)


class TestReconcileSlate(unittest.TestCase):
    """High-level boat-aware quota reconciliation used by the reallocate API."""

    def test_reconcile_filters_trip_inventory_cert_and_waitlist(self) -> None:
        from diving_site_rank.boat_booking import QuotaCandidate

        with tempfile.TemporaryDirectory() as tmp:
            svc = BoatBookingService(state_dir=tmp)
            svc.register_trip({"trip_id": "t", "total_seats": 10, "sites": [
                {"site_id": "sh1", "seats": 3, "depth_band": "shallow_0_18m"},
                {"site_id": "sh2", "seats": 3, "depth_band": "shallow_0_18m"},
                {"site_id": "md1", "seats": 2, "depth_band": "mid_18_30m"},
                {"site_id": "dp1", "seats": 2, "depth_band": "deep_30_40m"},
            ]})
            svc.join_waitlist(trip_id="t", diver_id="deep_waiter",
                              diver_cert="DEEP", depth_band="deep_30_40m")
            candidates = [
                QuotaCandidate("sh1", "shallow_0_18m", "coral_reef", 0.95),
                QuotaCandidate("sh2", "shallow_0_18m", "coral_reef", 0.90),
                QuotaCandidate("md1", "mid_18_30m", "wall", 0.88),
                QuotaCandidate("dp1", "deep_30_40m", "wreck", 0.99),
                QuotaCandidate("off_trip", "shallow_0_18m", "coral_reef", 0.80),
            ]
            rec = svc.reconcile_slate(trip_id="t", diver_cert="AOW",
                                      candidates=candidates, top_k=6)
            self.assertEqual(rec.decision.decision, "HOLD_FOR_WAITLIST")
            self.assertEqual(rec.excluded_off_trip, ("off_trip",))
            # The cert-blocked deep candidate must not leak into the selection.
            self.assertNotIn("dp1", rec.selected_site_ids)
            self.assertTrue(set(rec.selected_site_ids) <= {"sh1", "sh2", "md1"})
            self.assertTrue(rec.decision.conservation_ok)

            # Without waitlist the blocked deep slice spills and the AOW slate
            # can absorb the extra shallow/mid slots.
            svc2 = BoatBookingService(state_dir=tmp)
            svc2.register_trip({"trip_id": "t2", "total_seats": 10, "sites": [
                {"site_id": "sh1", "seats": 3, "depth_band": "shallow_0_18m"},
                {"site_id": "sh2", "seats": 3, "depth_band": "shallow_0_18m"},
                {"site_id": "md1", "seats": 2, "depth_band": "mid_18_30m"},
                {"site_id": "dp1", "seats": 2, "depth_band": "deep_30_40m"},
            ]})
            rec2 = svc2.reconcile_slate(
                trip_id="t2", diver_cert="AOW", candidates=candidates, top_k=6
            )
            self.assertEqual(rec2.decision.decision, "REALLOCATE")
            self.assertNotIn("dp1", rec2.selected_site_ids)


class TestBoatHttpApi(unittest.TestCase):
    """HTTP surface: trip registration, booking race, idempotent retry, waitlist, decision."""

    def _start_server(self, tmp: str):
        server = create_server(host="127.0.0.1", port=0, state_dir=tmp)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, f"http://127.0.0.1:{port}"

    @staticmethod
    def _post(base: str, path: str, payload: dict):
        req = urllib.request.Request(
            f"{base}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_routes_catalog_lists_boat_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, base = self._start_server(tmp)
            try:
                routes = json.loads(urllib.request.urlopen(f"{base}/routes", timeout=3).read())
                paths = {r["path"] for r in routes["routes"]}
                for expected in (
                    "/api/v1/diving/boat/trips",
                    "/api/v1/diving/boat/bookings",
                    "/api/v1/diving/boat/waitlist",
                    "/api/v1/diving/boat/reallocate",
                ):
                    self.assertIn(expected, paths)
            finally:
                server.shutdown()
                server.server_close()

    def test_http_last_seat_race_and_idempotent_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, base = self._start_server(tmp)
            try:
                status, body = self._post(base, "/api/v1/diving/boat/trips", {
                    "trip_id": "http-race", "total_seats": 1,
                })
                self.assertEqual(status, 200)
                self.assertEqual(body["availability"]["remaining_seats"], 1)

                barrier = threading.Barrier(12)
                results: list[tuple[int, dict]] = []
                lock = threading.Lock()

                def race(i: int) -> None:
                    barrier.wait()
                    st, bd = self._post(base, "/api/v1/diving/boat/bookings", {
                        "idempotency_key": f"http-k-{i}", "trip_id": "http-race",
                        "diver_id": f"http_diver_{i}",
                    })
                    with lock:
                        results.append((st, bd))

                with ThreadPoolExecutor(max_workers=12) as pool:
                    list(pool.map(race, range(12)))

                confirmed = [r for r in results if r[0] == 200 and r[1].get("status") == "CONFIRMED"]
                sold = [r for r in results if r[0] == 409 and r[1].get("error") == "booking_sold_out"]
                self.assertEqual(len(confirmed), 1, results)
                self.assertEqual(len(sold), 11, results)
                winner_key = confirmed[0][1]["receipt"]["idempotency_key"]
                winner_receipt = confirmed[0][1]["receipt"]["receipt_id"]

                # Timeout retry of the winner's key returns the original receipt.
                st, replay = self._post(base, "/api/v1/diving/boat/bookings", {
                    "idempotency_key": winner_key, "trip_id": "http-race",
                    "diver_id": confirmed[0][1]["receipt"]["diver_id"],
                })
                self.assertEqual(st, 200)
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["receipt"]["receipt_id"], winner_receipt)

                avail = json.loads(
                    urllib.request.urlopen(f"{base}/api/v1/diving/boat/trips/http-race", timeout=3)
                    .read().decode("utf-8")
                )
                self.assertEqual(avail["booked_seats"], 1)
                self.assertEqual(avail["remaining_seats"], 0)

                # Unknown trip GET -> 404 structured error.
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base}/api/v1/diving/boat/trips/nope", timeout=3)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()

    def test_http_waitlist_and_reallocate_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            server, base = self._start_server(tmp)
            try:
                self._post(base, "/api/v1/diving/boat/trips", {
                    "trip_id": "http-quota", "total_seats": 12,
                    "sites": [
                        {"site_id": "shallow_a", "seats": 6, "depth_band": "shallow_0_18m"},
                        {"site_id": "mid_a", "seats": 4, "depth_band": "mid_18_30m"},
                        {"site_id": "deep_a", "seats": 2, "depth_band": "deep_30_40m"},
                    ],
                })
                st, wl = self._post(base, "/api/v1/diving/boat/waitlist", {
                    "trip_id": "http-quota", "diver_id": "cert-deep", "diver_cert": "DEEP",
                    "depth_band": "deep_30_40m",
                })
                self.assertEqual(st, 200)
                self.assertEqual(wl["entry"]["status"], "WAITING")

                st, decision = self._post(base, "/api/v1/diving/boat/reallocate", {
                    "trip_id": "http-quota", "diver_cert": "AOW",
                    "planned_quota": {"shallow_0_18m": 3, "mid_18_30m": 3,
                                      "deep_30_40m": 1, "tech_40m_plus": 1},
                    "candidate_bands": ["shallow_0_18m", "mid_18_30m", "deep_30_40m"],
                    "eligible_bands": ["shallow_0_18m", "mid_18_30m"],
                    "eligible_site_counts": {"shallow_0_18m": 1, "mid_18_30m": 1},
                })
                self.assertEqual(st, 200)
                self.assertEqual(decision["decision"], "HOLD_FOR_WAITLIST")
                self.assertEqual(decision["waitlist_demand"]["deep_30_40m"], 1)

                wl_get = json.loads(urllib.request.urlopen(
                    f"{base}/api/v1/diving/boat/waitlist?trip_id=http-quota", timeout=3).read())
                self.assertEqual(len(wl_get["entries"]), 1)
                self.assertEqual(wl_get["waitlist_demand"]["deep_30_40m"], 1)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
