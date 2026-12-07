"""Command-line interface for diving site ranking, degraded demos, and policy updates."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .pipeline import DivingRankPipeline, _project_root
from .server import serve_forever


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="diving-site-rank",
        description="Dive site certification gating, slack-tide decay, and terrain MMR reranking CLI.",
    )
    parser.add_argument("--state-dir", default=None, help="Optional state directory for SQLite WAL & manifests")
    parser.add_argument("--config", default=None, help="Optional policy JSON config path")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run standard sample_data/candidates_marine.json rerank pipeline")
    sub.add_parser("degraded", help="Run degraded & OOD edge-case dataset sample_data/degraded_tide_queries.json")

    p_update = sub.add_parser("policy-update", help="Apply a policy update JSON file and invalidate caches")
    p_update.add_argument(
        "--file",
        default=str(_project_root() / "sample_data" / "policy_update_payload.json"),
        help="Path to policy update JSON payload",
    )

    p_journal = sub.add_parser("journal", help="Inspect recent rerank journal entries")
    p_journal.add_argument("--limit", type=int, default=10, help="Maximum entries to return")

    p_serve = sub.add_parser("serve", help="Start ThreadingHTTPServer API")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Execute CLI command and emit structured JSON output."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "serve":
        serve_forever(host=args.host, port=args.port, state_dir=args.state_dir, config_path=args.config)
        return 0

    pipeline = DivingRankPipeline(state_dir=args.state_dir, config_path=args.config)

    if args.command == "demo":
        output = pipeline.run_sample_file("candidates_marine.json")
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0

    if args.command == "degraded":
        output = pipeline.run_sample_file("degraded_tide_queries.json")
        print(json.dumps(output, indent=2, ensure_ascii=False))
        return 0

    if args.command == "policy-update":
        payload_path = Path(args.file)
        payload = json.loads(payload_path.read_text(encoding="utf-8"))
        report = pipeline.apply_policy_update(payload)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    if args.command == "journal":
        entries = pipeline.journal_service.list_entries(limit=args.limit)
        print(json.dumps({"entries": entries}, indent=2, ensure_ascii=False))
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
