# Specification · Diving Site Exploration Ranking & Reranking Engine

## 1. Data Contracts & Numerical Tolerances

| Module | Primary Input Contract | Primary Output Contract | Numerical Tolerance / Invariant |
|---|---|---|---|
| `dive_cert_scorer` | `DiveQueryBatchItem`, `DiveSiteCandidate`, `CertSafetyRule` | `CertBatchScore`, `ScoredDiveCandidate`, `OODAssessment` | `|logsumexp_f64 - Decimal_oracle| < 1e-6` for logits in `[-500, 500]`; Batch invariance `< 1e-6` |
| `slacktide_vis_decay` | `TideDecayRequest`, `TideWindowSpec` | `TideDecayResult` | Strict half-open membership `start_min <= t < end_min`; zero overlap |
| `reef_wreck_diversifier` | `TerrainCandidate` sequence, `top_k` | `DiversificationOutput`, `RankingQualityReport` | `NDCG@K = 0.0` with `EMPTY_RELEVANT_SET` when `IDCG == 0` |
| `depth_quota_allocator` | `weights`, `total_slots`, `QuotaRule` | `QuotaAllocationPlan`, `QuotaSelectionResult` | Exact conservation `sum(allocated_slots.values()) == total_slots` |
| `boat_fatigue_damper` | `DiveSequenceCandidate`, `DiverFatigueState`, `FatiguePolicy` | `DampedDiveCandidate` | `fatigue_multiplier in [0.05, 1.0]`; reverse profile blocked when `depth > prior + tol` |
| `dive_policy_versioner` | `PolicyUpdateRequest` | `PolicyPublishReport` | SHA-256 16-hex `config_hash`; WAL atomic commit + downstream cache clear |
| `diving_rerank_journal` | `RerankJournalEntry` | `JournalAggregateMetrics`, atomic run manifest JSON | Append-only SQLite WAL audit + JSON manifest parity |
| `boat_booking` | `BoatTripSpec`, `BookingRequest`, `QuotaReallocationRequest` | `BoatAvailability`, `BookingReceipt`, `QuotaReallocationDecision`, `BoatSlateReconciliation` | Trip/booked/remaining seats exact; idempotent key returns identical `receipt_id`; concurrent last-seat confirms exactly one; `sum(effective)+held+unabsorbed == sum(planned)` |

## 2. Core Mathematical Formulations

### 2.1 Stabilized LogSumExp and Temperature-Scaled Softmax
For active (non-masked, non-OOD, non-blocked) calibrated logits $z_i$:
$$m = \max_i (z_i / T), \quad \text{LSE}(z) = \max_i z_i + \ln \sum_i \exp(z_i - \max_j z_j)$$
$$p_i = \frac{\exp(z_i / T - m)}{\sum_j \exp(z_j / T - m)}$$
Masked positions (`valid_mask[i] == False`) receive probability $0.0$ and are excluded from $m$ and normalization sums, guaranteeing exact invariance between `batch=1` unpadded and `batch=N` padded evaluation.

### 2.2 OOD & Physical Plausibility Energy Gate
A candidate site is rejected with explicit `OOD_*` reason codes if:
- Any numeric feature is non-finite (`NaN` / `Inf`),
- Certification tier is unrecognized (`not in {OW, AOW, DEEP, RESCUE, TECH}`),
- Physical bounds fail (`max_depth_m <= 0` or `> 120`, `current_knots < 0` or `> 12`, `water_temp_c < -2` or `> 42`, `visibility_m < 0` or `> 80`),
- Standardized Euclidean energy exceeds threshold:
$$E(x) = \sqrt{\sum_{f} \left(\frac{x_f - \mu_f}{\sigma_f}\right)^2} > \tau_{\text{OOD}}$$

### 2.3 Slack-Tide Visibility & Current Decay Kernel
Given half-open tide window $[t_{\text{start}}, t_{\text{end}})$ containing dive minute $t$:
$$\Delta t = t - (t_{\text{start}} + t_{\text{opt}}), \quad K_{\text{slack}}(t) = \exp\left(-\frac{\Delta t^2}{2\sigma^2}\right), \quad D_{\text{cur}} = \exp(-k_{\text{decay}} \cdot r_{\text{terrain}} \cdot v_{\text{knots}})$$

### 2.4 Terrain Sliding-Window + MMR Score
$$\text{MMR}(c) = \lambda \cdot \text{rel}(c) - (1 - \lambda) \max_{s \in S} \cos(\phi(c), \phi(s)) - \text{win\_penalty}(c.\text{terrain}, S[-W:])$$

### 2.5 Hamilton Largest-Remainder Quota Conservation
In 28-digit `Decimal` arithmetic:
$$q_k = \left\lfloor \frac{w_k}{\sum_j w_j} \cdot N \right\rfloor, \quad r_k = \frac{w_k}{\sum_j w_j} \cdot N - q_k$$
Remaining $N - \sum_k q_k$ slots are distributed one-by-one in descending order of $(r_k, -k)$ respecting `[min_slots, max_slots]`, asserting $\sum_k \text{alloc}_k = N$.

### 2.6 Boat-Trip Seat Reconciliation and Quota Spillover

A boat trip $T$ publishes site inventories $s_i^{total}$ and a whole-boat capacity $C_T$; each confirmed receipt atomically increments `booked_seats` via conditional updates `booked + q <= total`. For a rerank with Hamilton plan $q_b$ over depth bands, the diver's certification opens bands $A(c)=\{b:\text{cap}(c)\ge \underline d_b\}$ (`OW=18`, `AOW=30`, `DEEP/RESCUE=40`, `TECH=65`). A planned slice is blocked when $q_b>0$ and $b\notin A(c)$ (with raw candidates in $b$ and no surviving eligible candidate giving `CERT_GATED_BLOCKED`).

For each blocked band $b$:

- If certified waitlist demand $W_b>0$ (waiting divers whose own cert covers $b$), the slice is **held** (`HOLD_FOR_WAITLIST`): $q_b^{eff}=0$ for this diver's slate and $h_b=q_b$ is reserved, so a shallow diver cannot crowd out waiting certified deep divers.
- Otherwise the slice is **released** ($r_b=q_b$) and spilled to accessible bands with eligible bookable candidates and positive remaining seats, distributed by capped largest-remainder proportional to policy weights with per-destination absorption cap `eligible_site_count - effective_quota`.

Conservation invariant: $\sum_b q_b^{eff} + \sum_b h_b + \sum_b u_b = \sum_b q_b$, where $u_b$ is unabsorbed overflow. Confirmed receipts are never mutated by this planning step; slate selection additionally restricts to sites with `remaining_seats > 0`.

Concurrent confirmation uses a single `BEGIN IMMEDIATE` transaction with conditional capacity updates plus `UNIQUE(idempotency_key)`; a retry with a known key returns the stored receipt verbatim (`replayed=true`) with zero additional occupancy.

## 3. Degenerate & OOD Reason Codes

| Code | Meaning | Handling |
|---|---|---|
| `OOD_NON_FINITE_FEATURE` | `NaN` or `Inf` in candidate vector | Candidate excluded (`eligible=False`) |
| `OOD_IMPOSSIBLE_SITE_DEPTH` | Depth `<= 0m` or `> 120m` | Candidate rejected before scoring |
| `OOD_NON_AQUATIC_TEMP` | Water temp `< -2C` or `> 42C` | Candidate rejected before scoring |
| `OOD_HIGH_FEATURE_ENERGY` | Mahalanobis/z-energy exceeds cutoff | Candidate rejected before scoring |
| `REVERSE_PROFILE_EXCEEDS_PRIOR_DEPTH` | Subsequent dive deeper than prior + tolerance | Utility zeroed unless `is_tech_schedule` |
| `EMPTY_RELEVANT_SET` | `IDCG == 0` (zero relevant ground truth items) | Returns `ndcg_at_k=0.0`, `empty_relevant_count=1` |
| `MASKED_PADDING` | `valid_mask` entry is `False` | Zeroed without affecting active items |
| `CERT_GATED_BAND_EMPTY` | Diver's deep candidates all blocked by certification caps | Deep quota slice becomes a release candidate |
| `HOLD_QUOTA_FOR_CERTIFIED_WAITLIST` | A certified diver is waiting for the blocked depth band | Quota held; not spilled to shallow sites |
| `NO_CERTIFIED_WAITLIST_DEMAND` | No cert-eligible waiter for the band | Blocked quota may be reallocated |
| `booking_sold_out` / `site_seats_exhausted` | Conditional seat update matched zero rows under concurrency | HTTP 409 `SeatCapacityExhaustedError`; exactly one last-seat winner |
| `idempotency_key_payload_mismatch` | Same idempotency key reused with different booking fields | HTTP 409 `IdempotencyConflictError` |
| `boat_trip_not_found` / `boat_site_not_registered` | Reference to an unregistered trip/site | HTTP 404 / 422 typed domain error |
| `cert_not_eligible_for_site` | Booking a site deeper than the diver's cert cap | HTTP 422; seat increments rolled back |
