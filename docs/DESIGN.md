# 系统设计文档 · 潜水潜点探索精排与地形多样性潮汐时效重排（`diving_site_rank`）

## 1. 系统定位与架构概览

- 领域：AI/ML - 搜索与推荐
- 核心机制：实现潜证深度门槛与 OOD 能量拒识、高精度 Decimal 对账的稳定 LogSumExp/Softmax 校准、半开区间平潮能见度衰减、珊瑚/沉船/峭壁/放流/洞穴滑窗 MMR 多样性重排、Hamilton 最大余额潜船配额分配，以及策略版本 WAL 持久化与跨模块缓存失效联动。
- 使用者与场景：潜店调度与潜点推荐系统工程师验证不同潜证等级（OW/AOW/DEEP/TECH）在极端流速、潮汐切换边界、OOD 异常潜点、全负样本查询与混长短拼批场景下的精排准确性与守恒性。
- **业务对象与输出**：对象：持证潜客海域潜点候选集与珊瑚/沉船地貌配额及潮汐能见度窗口；结果：受潜证等级门槛、地貌打散与平潮时效约束的潜点终排单
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| 潜证门槛与校准打分 | 校验潜证深度帽、执行规则仲裁与批不变性校准 | `POST /api/v1/diving/cert/score` | `src/diving_site_rank/dive_cert_scorer/cert_utility.py` `src/diving_site_rank/dive_cert_scorer/contracts.py` `src/diving_site_rank/dive_cert_scorer/service.py` | `tests/test_dive_cert_scorer.py` |
| 平潮能见度时效衰减 | 按半开潮汐窗计算流速指数衰减与缓存命中 | `POST /api/v1/diving/tide/decay` | `src/diving_site_rank/slacktide_vis_decay/tide_decay.py` `src/diving_site_rank/slacktide_vis_decay/contracts.py` `src/diving_site_rank/slacktide_vis_decay/service.py` | `tests/test_slacktide_vis_decay.py` |
| 地貌滑窗 MMR 重排 | 执行珊瑚/沉船地貌打散重排与安全 NDCG/ILD 评估 | `POST /api/v1/diving/terrain/diversify` | `src/diving_site_rank/reef_wreck_diversifier/terrain_mmr.py` `src/diving_site_rank/reef_wreck_diversifier/contracts.py` `src/diving_site_rank/reef_wreck_diversifier/service.py` | `tests/test_reef_wreck_diversifier.py` |
| 潜深船位配额分配 | 执行最大余额法深度分级名额守恒分配与冲突裁决 | `POST /api/v1/diving/quota/allocate` | `src/diving_site_rank/depth_quota_allocator/depth_quota.py` `src/diving_site_rank/depth_quota_allocator/contracts.py` `src/diving_site_rank/depth_quota_allocator/service.py` | `tests/test_depth_quota_allocator.py` |
| 船程疲劳与反深度护栏 | 执行水面休息时间惩罚、反深度剖面拦截与疲劳衰减 | `POST /api/v1/diving/fatigue/dampen` | `src/diving_site_rank/boat_fatigue_damper/fatigue_guard.py` `src/diving_site_rank/boat_fatigue_damper/contracts.py` `src/diving_site_rank/boat_fatigue_damper/service.py` | `tests/test_boat_fatigue_damper.py` |
| 策略版本 WAL 与失效传播 | 提交新版潮汐/配额策略并联动清空下游三模块缓存 | `POST /api/v1/diving/policy/update` | `src/diving_site_rank/dive_policy_versioner/dive_wal.py` `src/diving_site_rank/dive_policy_versioner/contracts.py` `src/diving_site_rank/dive_policy_versioner/service.py` | `tests/test_dive_policy_versioner.py` |
| 重排审计日志与对账 | 记录每次精排清单、OOD 拒识统计与守恒率汇总 | `GET /api/v1/diving/journal` | `src/diving_site_rank/diving_rerank_journal/dive_journal.py` `src/diving_site_rank/diving_rerank_journal/contracts.py` `src/diving_site_rank/diving_rerank_journal/service.py` | `tests/test_diving_rerank_journal.py` |
| 潜船约位与配额挪用 | 船期/潜点席位库存、幂等约位回执、最后一席并发确权、持证候位感知的深度配额挪用并回灌精排清单 | `POST /api/v1/diving/boat/trips` `GET /api/v1/diving/boat/trips/{trip_id}` `POST /api/v1/diving/boat/bookings` `POST /api/v1/diving/boat/waitlist` `POST /api/v1/diving/boat/reallocate`；`/rerank` 携带 `boat_trip`/`boat_trip_id` | `src/diving_site_rank/boat_booking/contracts.py` `src/diving_site_rank/boat_booking/booking_store.py` `src/diving_site_rank/boat_booking/quota_reallocation.py` `src/diving_site_rank/boat_booking/service.py` | `tests/test_boat_booking.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | 多条安全或配额规则同时命中同一潜点或深度段；直觉处理易导致：按注册顺序覆盖，调换规则列表顺序后决策翻转 | 显式按 `(-priority, rule_id)` 确定性排序裁决并输出冲突标记 | `src/diving_site_rank/dive_cert_scorer/cert_utility.py:204` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_rule_priority_arbitration_order_invariant` |
| 半开时间与数值区间边界 | 相邻潮汐窗口在交界分钟（如 `540`）重复归属或漏判；直觉处理易导致：使用闭区间 `[start, end]` 导致交界分钟命中两窗或覆盖 | 强制采用半开区间 `[start_min, end_min)` 并在加载时拦截重叠窗 | `src/diving_site_rank/slacktide_vis_decay/tide_decay.py:30` | `tests/test_slacktide_vis_decay.py::TestSlacktideVisDecay::test_half_open_boundary_assignment_no_overlap` |
| 离散配额舍入守恒分配 | 非整除深度权重分摊潜船名额时四舍五入后总额不守恒；直觉处理易导致：各深度段独立 `round()` 导致 `11` 个船位分出 `12` 或 `10` 个 | 使用 28 位精度 `Decimal` 的 Hamilton 最大余额法并断言总额守恒 | `src/diving_site_rank/depth_quota_allocator/depth_quota.py:23` | `tests/test_depth_quota_allocator.py::TestDepthQuotaAllocator::test_hamilton_largest_remainder_exact_conservation` |
| 极端得分数值溢出稳定性 | 候选潜点 Logit 出现 `±500` 极端值；直觉处理易导致：直接 `math.exp(logit)` 触发 `OverflowError` 或 `0/0` NaN | 减去局部最大值后在线缩放，并与 50 位 `Decimal` Oracle 对账误差 `<1e-6` | `src/diving_site_rank/dive_cert_scorer/cert_utility.py:36` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_extreme_logits_parity_against_decimal_oracle` |
| 空集与零正样本安全评测 | 查询下所有潜点均无相关标注（全零相关度）或候选为空；直觉处理易导致：计算 `NDCG@K` 时分母 `IDCG=0` 除零崩溃，或单候选 `ILD` 除零 | 显式返回 `EMPTY_RELEVANT_SET` / `EMPTY_SLATE` 状态码与 `ndcg_at_k=0.0` | `src/diving_site_rank/reef_wreck_diversifier/terrain_mmr.py:139` | `tests/test_reef_wreck_diversifier.py::TestReefWreckDiversifier::test_empty_relevant_sites_safe_ndcg_no_crash` |
| 置信度校准与分布外拒识 | 出现非水域高温、超 120 米不可能深度、NaN 或未知潜证的 OOD 查询；直觉处理易导致：未校准 Logits 直接当置信度放行异常样本进入终排单 | 执行物理边界 + 标准化特征能量门限拒识并做温度缩放 ECE 校准 | `src/diving_site_rank/dive_cert_scorer/cert_utility.py:119` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_ood_and_impossible_depth_rejection` |
| 单条与拼批推理结果一致性 | 长短潜点列表拼批推理时 Padding 假行污染有效潜点概率；直觉处理易导致：跨样本归约或未掩码填充位拉偏 `max` 与归一化分母 | 按单查询锁定统计量并在每步严格传递 `valid_mask`，`batch=1` 与 `batch=8` 误差 `<1e-6` | `src/diving_site_rank/dive_cert_scorer/service.py:208` | `tests/test_dive_cert_scorer.py::TestDiveCertScorer::test_batch_invariance_padded_vs_unpadded` |
| 版本与参数变更缓存自动失效 | 修改潮汐窗口或深度配额策略后，下游缓存仍返回旧版特征分；直觉处理易导致：使用裸 `site_id` 作缓存键导致策略升级后出现陈旧复用 | 缓存键绑定 `(edition_id, config_hash)`，策略更新时显式失效三模块缓存并写审计 | `src/diving_site_rank/dive_policy_versioner/service.py:96` | `tests/test_dive_policy_versioner.py::TestDivePolicyVersioner::test_policy_update_invalidates_all_three_downstream_caches` |
| 最后一席并发确权与超时重试幂等 | 不同潜客同时提交约位争抢最后一席；同一笔已确认约位超时重试可能重复占座；直觉处理易导致：先查后插产生超卖，或重试生成第二张回执 | 单事务 `BEGIN IMMEDIATE` + 条件更新 `booked_seats+?<=total_seats`（`rowcount` 判定）+ `UNIQUE(idempotency_key)`；同键回读原回执并标记 `replayed`，进程内 `RLock` 兜底 | `src/diving_site_rank/boat_booking/booking_store.py:confirm_booking_atomic` | `tests/test_boat_booking.py::TestConcurrentLastSeat`、`TestIdempotentRetry` |
| 配额挪用挤掉持证候位 / 波及已确认约位 | 深水候选被持证规则拦空后把深度配额让给浅水可减少空座，但若存在等深水位的持证潜客或已确认约位，挪用会造成挤出或超卖 | 按船期实时约位快照裁决：该深度带有持证候位则 `HOLD_FOR_WAITLIST` 保留配额；否则 `REALLOCATE` 并按可吸收容量守恒转移；终选限定在 `remaining_seats>0` 的在船潜点，确认回执只读保护 | `src/diving_site_rank/boat_booking/quota_reallocation.py:decide_quota_reallocation` | `tests/test_boat_booking.py::TestPipelineBoatIntegration` |

## 4. 核心不变式与一致性约束

- 数值对账不变量：`stable_logsumexp` 与 50 位 `Decimal` 参考基线误差 `< 1e-6`；`batch=1` 与 `batch=8` 含 Padding 掩码输出误差 `< 1e-6`。
- 槽位与区间不变量：Hamilton 分配后 `sum(allocated_slots.values()) == total_slots` 严格成立；潮汐窗严格满足 `[start_min, end_min)` 无重叠不漏分。
- 缓存与状态不变量：每次策略发布生成唯一 `config_hash` 并同步刷新 `slacktide_vis_decay`、`reef_wreck_diversifier`、`depth_quota_allocator` 缓存版本。

## 5. 运行边界与非目标范围

- 本引擎为纯 CPU 标准库离线精排与重排子系统，不含实时海洋遥感浮标硬件接入或水下计算机蓝牙固件通讯协议。
