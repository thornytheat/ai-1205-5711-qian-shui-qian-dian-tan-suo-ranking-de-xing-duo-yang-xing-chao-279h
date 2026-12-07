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
