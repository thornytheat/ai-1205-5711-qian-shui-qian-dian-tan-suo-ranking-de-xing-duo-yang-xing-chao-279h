> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# diving_site_rank

Pure Python 3.11 standard-library engine for dive site exploration ranking, certification-tier gating, half-open slack-tide visibility decay, terrain sliding-window MMR diversification, Hamilton boat/depth-tier quota allocation, and multi-dive fatigue damping.

## Architecture

- `src/diving_site_rank/core/marine_store.py`: SQLite WAL persistence, atomic JSON writes, canonical SHA-256 config digest, and read-only mount writable-directory fallback.
- `src/diving_site_rank/dive_cert_scorer/`: Certification depth caps (`OW 18m`, `AOW 30m`, `DEEP/RESCUE 40m`, `TECH 65m+`), priority rule conflict arbitration, OOD energy rejection, Decimal-verified LogSumExp/Softmax, and batch-invariant padded-mask evaluation.
- `src/diving_site_rank/slacktide_vis_decay/`: Half-open slack-tide windows `[start_min, end_min)`, current-knot exponential decay, and `(edition_id, config_hash)` cache keying.
- `src/diving_site_rank/reef_wreck_diversifier/`: Terrain sliding-window penalty + MMR reranking across `coral_reef`, `wreck`, `wall`, `drift`, `cave_cenote`, and empty-relevant-set safe NDCG/ILD.
- `src/diving_site_rank/depth_quota_allocator/`: Decimal Hamilton largest-remainder integer slot allocation with exact sum conservation and priority quota rule resolution.
- `src/diving_site_rank/boat_booking/`: Same-trip dive-boat seat inventory, SQLite WAL atomic idempotent receipts with `BEGIN IMMEDIATE` last-seat concurrency guarantee, certified waitlist demand, and booking-aware depth-quota spillover decisions (`REALLOCATE` vs `HOLD_FOR_WAITLIST`) that never displace confirmed bookings.
- `src/diving_site_rank/boat_fatigue_damper/`: Reverse-profile safety guard, surface-interval recovery, and cumulative boat transit fatigue damping.
- `src/diving_site_rank/dive_policy_versioner/`: Policy edition WAL versioning, rollback, and cross-module cache invalidation propagation.
- `src/diving_site_rank/diving_rerank_journal/`: Append-only SQLite WAL rerank audit journal and atomic JSON manifest export.
- `src/diving_site_rank/pipeline.py`, `cli.py`, `server.py`: End-to-end orchestration, CLI subcommands, and `ThreadingHTTPServer` JSON API.

## Quick Start

Run the full unit test suite (zero external dependencies):

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Run CLI demos:

```bash
PYTHONPATH=src python3 -m diving_site_rank.cli demo
PYTHONPATH=src python3 -m diving_site_rank.cli degraded
PYTHONPATH=src python3 -m diving_site_rank.cli policy-update
```

Start the HTTP API server (port `8000` inside container, `${PORT:-18611}` via `compose.yaml`):

```bash
PYTHONPATH=src python3 -m diving_site_rank.cli serve --host 127.0.0.1 --port 8000
```

## API Endpoints

- `GET /healthz`: Liveness and active `(edition_id, config_hash)` stamp
- `GET /routes`: Registered endpoint catalog
- `POST /api/v1/diving/rerank`: Full multi-stage reranking pipeline
- `POST /api/v1/diving/cert/score`: Batch-invariant certification & OOD scoring
- `POST /api/v1/diving/tide/decay`: Half-open slack-tide visibility decay
- `POST /api/v1/diving/terrain/diversify`: Terrain MMR & safe NDCG/ILD
- `POST /api/v1/diving/quota/allocate`: Hamilton conserved depth/terrain quota allocation
- `POST /api/v1/diving/fatigue/dampen`: Boat transit & reverse-profile fatigue damping
- `POST /api/v1/diving/policy/update`: Policy edition publish + downstream cache invalidation
- `GET /api/v1/diving/journal`: Audit journal query & aggregate summary
- `POST /api/v1/diving/boat/trips`: Register/upsert a boat trip with per-site seat inventory
- `GET /api/v1/diving/boat/trips`: List trips with live availability
- `GET /api/v1/diving/boat/trips/{trip_id}`: Same-trip bookable sites, seats, and waitlist demand
- `POST /api/v1/diving/boat/bookings`: Atomic idempotent seat confirmation (last-seat safe; retries return the original receipt; aliases `/boat/book`, `/boat/reserve`, `/boat/reservations`)
- `GET /api/v1/diving/boat/bookings`: Receipts for a trip/diver
- `POST /api/v1/diving/boat/waitlist`: Join the certified depth-band waitlist
- `GET /api/v1/diving/boat/waitlist?trip_id=...`: Waitlist entries and certified demand per depth band
- `POST /api/v1/diving/boat/reallocate`: Booking-aware depth-quota reallocation decision

The `/api/v1/diving/rerank` payload accepts an optional `boat_trip` inline spec or `boat_trip_id`
reference (plus `boat_waitlist` seeds). When present, the final slate is intersected with the same
boat trip's served sites and positive remaining seats, and the depth quota is spilled from
certificate-blocked bands to shallower bands only when the trip has no certified waiting demand
for the released band; confirmed receipts are always protected.
