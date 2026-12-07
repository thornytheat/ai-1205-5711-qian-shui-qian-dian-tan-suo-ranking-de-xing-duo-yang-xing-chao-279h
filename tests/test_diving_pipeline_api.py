"""End-to-end tests for DivingRankPipeline, CLI subcommands, and ThreadingHTTPServer API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from diving_site_rank.cli import main as cli_main
from diving_site_rank.pipeline import DivingRankPipeline
from diving_site_rank.server import create_server


class TestDivingPipelineAndApi(unittest.TestCase):
    """End-to-end integration tests across pipeline, CLI, sample_data, and HTTP API."""

    def test_sample_marine_candidates_end_to_end(self) -> None:
        """Pipeline executes sample_data/candidates_marine.json with conserved slots and journal entry."""
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            out = pipe.run_sample_file("candidates_marine.json")
            self.assertEqual(out["query_count"], 2)
            first = out["results"][0]
            self.assertTrue(first["slot_conserved"])
            self.assertGreater(len(first["final_slate"]), 0)
            self.assertGreater(first["quality"]["ndcg_at_k"], 0.0)
            self.assertGreater(first["journal_entry_id"], 0)

    def test_degraded_tide_queries_end_to_end(self) -> None:
        """Pipeline handles extreme logits, OOD sites, boundary tide 540, and empty-relevant query."""
        with tempfile.TemporaryDirectory() as tmp:
            pipe = DivingRankPipeline(state_dir=tmp)
            out = pipe.run_sample_file("degraded_tide_queries.json")
            self.assertEqual(out["query_count"], 2)
            q_ood, q_empty = out["results"]
            self.assertEqual(len(q_ood["ood_site_rejections"]), 2)
            self.assertEqual(q_ood["final_slate"][0]["matched_tide_window"], "midday_exchange")
            self.assertEqual(q_empty["quality"]["status"], "EMPTY_RELEVANT_SET")
            self.assertEqual(q_empty["quality"]["ndcg_at_k"], 0.0)

    def test_cli_demo_and_degraded_commands(self) -> None:
        """CLI demo and degraded commands exit 0 and emit valid JSON payloads."""
        with tempfile.TemporaryDirectory() as tmp:
            buf_demo = StringIO()
            with patch("sys.stdout", buf_demo):
                rc_demo = cli_main(["--state-dir", tmp, "demo"])
            self.assertEqual(rc_demo, 0)
            parsed_demo = json.loads(buf_demo.getvalue())
            self.assertEqual(parsed_demo["dataset"], "candidates_marine.json")

            buf_deg = StringIO()
            with patch("sys.stdout", buf_deg):
                rc_deg = cli_main(["--state-dir", tmp, "degraded"])
            self.assertEqual(rc_deg, 0)
            parsed_deg = json.loads(buf_deg.getvalue())
            self.assertEqual(parsed_deg["dataset"], "degraded_tide_queries.json")

    def test_cli_policy_update_and_journal_commands(self) -> None:
        """CLI policy-update applies sample_data/policy_update_payload.json and journal lists it."""
        with tempfile.TemporaryDirectory() as tmp:
            buf_upd = StringIO()
            with patch("sys.stdout", buf_upd):
                rc_upd = cli_main(["--state-dir", tmp, "policy-update"])
            self.assertEqual(rc_upd, 0)
            upd = json.loads(buf_upd.getvalue())
            self.assertEqual(upd["edition_id"], "2026.12.05-winter-spring-tide")

            buf_j = StringIO()
            with patch("sys.stdout", buf_j):
                rc_j = cli_main(["--state-dir", tmp, "journal", "--limit", "5"])
            self.assertEqual(rc_j, 0)
            entries = json.loads(buf_j.getvalue())["entries"]
            self.assertTrue(any(e["event_type"] == "POLICY_UPDATE" for e in entries))

    def test_http_server_health_routes_and_rerank_roundtrip(self) -> None:
        """Live ThreadingHTTPServer serves /healthz, /routes, /rerank, /policy/update, and /journal."""
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, state_dir=tmp)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                health = json.loads(urllib.request.urlopen(f"{base}/healthz", timeout=3).read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

                routes = json.loads(urllib.request.urlopen(f"{base}/routes", timeout=3).read().decode("utf-8"))
                paths = {r["path"] for r in routes["routes"]}
                self.assertIn("/api/v1/diving/rerank", paths)
                self.assertIn("/api/v1/diving/policy/update", paths)

                sample_path = Path(__file__).resolve().parents[1] / "sample_data" / "candidates_marine.json"
                query_payload = json.loads(sample_path.read_text(encoding="utf-8"))["queries"][0]
                req = urllib.request.Request(
                    f"{base}/api/v1/diving/rerank",
                    data=json.dumps(query_payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                rerank_resp = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
                self.assertTrue(rerank_resp["slot_conserved"])
                self.assertGreater(len(rerank_resp["final_slate"]), 0)

                journal_resp = json.loads(
                    urllib.request.urlopen(f"{base}/api/v1/diving/journal", timeout=3).read().decode("utf-8")
                )
                self.assertGreaterEqual(journal_resp["summary"]["rerank_runs"], 1)
            finally:
                server.shutdown()
                server.server_close()

    def test_http_server_returns_400_on_malformed_json(self) -> None:
        """Malformed JSON POST returns HTTP 400 structured error without traceback."""
        with tempfile.TemporaryDirectory() as tmp:
            server = create_server(host="127.0.0.1", port=0, state_dir=tmp)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/diving/rerank",
                    data=b"{bad json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
