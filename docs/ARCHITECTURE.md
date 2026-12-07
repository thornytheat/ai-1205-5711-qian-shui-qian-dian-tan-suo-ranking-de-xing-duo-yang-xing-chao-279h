# 架构与核心设计 · diving_site_rank

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：实现潜证深度门槛与 OOD 能量拒识、高精度 Decimal 对账的稳定 LogSumExp/Softmax 校准、半开区间平潮能见度衰减、珊瑚/沉船/峭壁/放流/洞穴滑窗 MMR 多样性重排、Hamilton 最大余额潜船配额分配、潜船约位的原子幂等确权与持证候位感知配额挪用，以及策略版本 WAL 持久化与跨模块缓存失效联动。
- **业务场景**：潜店调度与潜点推荐系统工程师验证不同潜证等级（OW/AOW/DEEP/TECH）在极端流速、潮汐切换边界、OOD 异常潜点、全负样本查询与混长短拼批场景下的精排准确性与守恒性。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `潜证门槛与校准打分` | 校验潜证深度帽、执行规则仲裁与批不变性校准 | `src/diving_site_rank/dive_cert_scorer/cert_utility.py` `src/diving_site_rank/dive_cert_scorer/contracts.py` `src/diving_site_rank/dive_cert_scorer/service.py` | `tests/test_dive_cert_scorer.py` |
| `平潮能见度时效衰减` | 按半开潮汐窗计算流速指数衰减与缓存命中 | `src/diving_site_rank/slacktide_vis_decay/tide_decay.py` `src/diving_site_rank/slacktide_vis_decay/contracts.py` `src/diving_site_rank/slacktide_vis_decay/service.py` | `tests/test_slacktide_vis_decay.py` |
| `地貌滑窗 MMR 重排` | 执行珊瑚/沉船地貌打散重排与安全 NDCG/ILD 评估 | `src/diving_site_rank/reef_wreck_diversifier/terrain_mmr.py` `src/diving_site_rank/reef_wreck_diversifier/contracts.py` `src/diving_site_rank/reef_wreck_diversifier/service.py` | `tests/test_reef_wreck_diversifier.py` |
| `潜深船位配额分配` | 执行最大余额法深度分级名额守恒分配与冲突裁决 | `src/diving_site_rank/depth_quota_allocator/depth_quota.py` `src/diving_site_rank/depth_quota_allocator/contracts.py` `src/diving_site_rank/depth_quota_allocator/service.py` | `tests/test_depth_quota_allocator.py` |
| `船程疲劳与反深度护栏` | 执行水面休息时间惩罚、反深度剖面拦截与疲劳衰减 | `src/diving_site_rank/boat_fatigue_damper/fatigue_guard.py` `src/diving_site_rank/boat_fatigue_damper/contracts.py` `src/diving_site_rank/boat_fatigue_damper/service.py` | `tests/test_boat_fatigue_damper.py` |
| `策略版本 WAL 与失效传播` | 提交新版潮汐/配额策略并联动清空下游三模块缓存 | `src/diving_site_rank/dive_policy_versioner/dive_wal.py` `src/diving_site_rank/dive_policy_versioner/contracts.py` `src/diving_site_rank/dive_policy_versioner/service.py` | `tests/test_dive_policy_versioner.py` |
| `重排审计日志与对账` | 记录每次精排清单、OOD 拒识统计与守恒率汇总 | `src/diving_site_rank/diving_rerank_journal/dive_journal.py` `src/diving_site_rank/diving_rerank_journal/contracts.py` `src/diving_site_rank/diving_rerank_journal/service.py` | `tests/test_diving_rerank_journal.py` |
| `潜船约位与配额挪用` | 同一趟船的潜点/席位库存、幂等回执、最后一席并发确权、持证候位驱动的深度配额挪用裁决 | `src/diving_site_rank/boat_booking/contracts.py` `src/diving_site_rank/boat_booking/booking_store.py` `src/diving_site_rank/boat_booking/quota_reallocation.py` `src/diving_site_rank/boat_booking/service.py` | `tests/test_boat_booking.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 多条安全或配额规则同时命中同一潜点或深度段：显式按 `(-priority, rule_id)` 确定性排序裁决并输出冲突标记 | `src/diving_site_rank/dive_cert_scorer/cert_utility.py:204` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_rule_priority_arbitration_order_invariant` |
| INV-02 | 相邻潮汐窗口在交界分钟（如 `540`）重复归属或漏判：强制采用半开区间 `[start_min, end_min)` 并在加载时拦截重叠窗 | `src/diving_site_rank/slacktide_vis_decay/tide_decay.py:30` | `tests/test_slacktide_vis_decay.py::TestSlacktideVisDecay::test_half_open_boundary_assignment_no_overlap` |
| INV-03 | 非整除深度权重分摊潜船名额时四舍五入后总额不守恒：使用 28 位精度 `Decimal` 的 Hamilton 最大余额法并断言总额守恒 | `src/diving_site_rank/depth_quota_allocator/depth_quota.py:23` | `tests/test_depth_quota_allocator.py::TestDepthQuotaAllocator::test_hamilton_largest_remainder_exact_conservation` |
| INV-04 | 候选潜点 Logit 出现 `±500` 极端值：减去局部最大值后在线缩放，并与 50 位 `Decimal` Oracle 对账误差 `<1e-6` | `src/diving_site_rank/dive_cert_scorer/cert_utility.py:36` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_extreme_logits_parity_against_decimal_oracle` |
| INV-05 | 查询下所有潜点均无相关标注（全零相关度）或候选为空：显式返回 `EMPTY_RELEVANT_SET` / `EMPTY_SLATE` 状态码与 `ndcg_at_k=0.0` | `src/diving_site_rank/reef_wreck_diversifier/terrain_mmr.py:139` | `tests/test_reef_wreck_diversifier.py::TestReefWreckDiversifier::test_empty_relevant_sites_safe_ndcg_no_crash` |
| INV-06 | 出现非水域高温、超 120 米不可能深度、NaN 或未知潜证的 OOD 查询：执行物理边界 + 标准化特征能量门限拒识并做温度缩放 ECE 校准 | `src/diving_site_rank/dive_cert_scorer/cert_utility.py:119` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_ood_and_impossible_depth_rejection` |
| INV-07 | 长短潜点列表拼批推理时 Padding 假行污染有效潜点概率：按单查询锁定统计量并在每步严格传递 `valid_mask`，`batch=1` 与 `batch=8` 误差 `<1e-6` | `src/diving_site_rank/dive_cert_scorer/service.py:208` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_batch_invariance_padded_vs_unpadded` |
| INV-08 | 修改潮汐窗口或深度配额策略后，下游缓存仍返回旧版特征分：缓存键绑定 `(edition_id, config_hash)`，策略更新时显式失效三模块缓存并写审计 | `src/diving_site_rank/dive_policy_versioner/service.py:96` | `tests/test_dive_policy_versioner.py::TestDivePolicyVersioner::test_policy_update_invalidates_all_three_downstream_caches` |
| INV-09 | 多名潜客同时提交约位争抢最后一席，或同一笔已确认约位超时重试：裸 `count` 后插入会超卖/重复占座；直觉处理无法同时保证并发确权与幂等 | 单事务 `BEGIN IMMEDIATE` + `UPDATE ... WHERE booked+?<=total` 条件更新 + `UNIQUE(idempotency_key)`；进程内 `RLock` 串行化，冲突键回读原回执 | `src/diving_site_rank/boat_booking/booking_store.py:confirm_booking_atomic` | `tests/test_boat_booking.py::TestConcurrentLastSeat`、`TestIdempotentRetry` |
| INV-10 | 深水候选被持证规则拦空后把深度配额让给浅水，可能挤掉正在等深水位的持证潜客，且配额调整不得波及已确认约位 | 按船期实时约位情况裁决：该深度带存在持证候位则 `HOLD_FOR_WAITLIST` 保留配额，否则 `REALLOCATE` 守恒挪用；终选只取 `remaining_seats>0` 的在船潜点，确认回执只增不改 | `src/diving_site_rank/boat_booking/quota_reallocation.py:decide_quota_reallocation`、`src/diving_site_rank/pipeline.py:run_rerank` | `tests/test_boat_booking.py::TestPipelineBoatIntegration` |
