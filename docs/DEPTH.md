# 工程深度与模块隔离登记（promo_slot_allocator）

- 领域：AI/ML - 搜索与推荐
- 运行形态：纯后端（CLI + Python 3.11 标准库 `ThreadingHTTPServer` HTTP API，无 Web 前端）
- 持久化引擎：SQLite WAL（`promo_policies`、`brand_slot_usage`、`slot_receipts`、`receipt_slot_items`、`receipt_guard_blocks`）
- 依赖约束：Python 3.11 纯标准库（零第三方包）

## 功能模块

| 编号 | 子包名称 | 职责说明 | 核心源码 | 独立单元测试 |
| --- | --- | --- | --- | --- |
| M1 | `campaign_intent_scorer` | 大促会场用户意图打分与 log-sum-exp 稳定化 softmax 权重映射 | `src/promo_slot_allocator/campaign_intent_scorer/contracts.py` `src/promo_slot_allocator/campaign_intent_scorer/intent_softmax.py` `src/promo_slot_allocator/campaign_intent_scorer/service.py` | `tests/test_campaign_intent_scorer.py` |
| M2 | `multitask_bid_ranker` | 自然 GMV 与广告 eCPM 异构精排融合及截断式 IPS 位置偏置纠偏 | `src/promo_slot_allocator/multitask_bid_ranker/contracts.py` `src/promo_slot_allocator/multitask_bid_ranker/ips_fusion_engine.py` `src/promo_slot_allocator/multitask_bid_ranker/service.py` | `tests/test_multitask_bid_ranker.py` |
| M3 | `margin_floor_guard` | 基于 `Decimal` 精确算术的毛利/佣金底线校验与多规则优先级仲裁 | `src/promo_slot_allocator/margin_floor_guard/contracts.py` `src/promo_slot_allocator/margin_floor_guard/commission_arbitrator.py` `src/promo_slot_allocator/margin_floor_guard/service.py` | `tests/test_margin_floor_guard.py` |
| M4 | `brand_freq_capper` | SQLite WAL 品牌/店铺坑位频控计数与大促策略版本注册（含生效窗重叠校验） | `src/promo_slot_allocator/brand_freq_capper/contracts.py` `src/promo_slot_allocator/brand_freq_capper/policy_cap_registry.py` `src/promo_slot_allocator/brand_freq_capper/service.py` | `tests/test_brand_freq_capper.py` |
| M5 | `countdown_urgency_decay` | 大促倒计时紧迫度分段加权、过期秒杀压制与策略哈希驱动缓存失效 | `src/promo_slot_allocator/countdown_urgency_decay/contracts.py` `src/promo_slot_allocator/countdown_urgency_decay/urgency_curve_cache.py` `src/promo_slot_allocator/countdown_urgency_decay/service.py` | `tests/test_countdown_urgency_decay.py` |
| M6 | `slot_constraint_solver` | Hamilton 最大余数法坑位整数守恒、广告间距约束与空候选安全降级指标 | `src/promo_slot_allocator/slot_constraint_solver/contracts.py` `src/promo_slot_allocator/slot_constraint_solver/quota_conserver.py` `src/promo_slot_allocator/slot_constraint_solver/service.py` | `tests/test_slot_constraint_solver.py` |
| M7 | `promo_receipt_store` | SQLite WAL 坑位分配回执账本、幂等重放与 7 模块全链路编排 | `src/promo_slot_allocator/promo_receipt_store/contracts.py` `src/promo_slot_allocator/promo_receipt_store/receipt_ledger.py` `src/promo_slot_allocator/promo_receipt_store/service.py` | `tests/test_promo_receipt_store.py` |
| M8 | `seckill_settlement` | 并发秒杀末位争抢裁定（等待确认/留空/AUTO 规则）、订单号幂等指纹、额度复式流水与崩溃恢复对账 | `src/promo_slot_allocator/seckill_settlement/contracts.py` `src/promo_slot_allocator/seckill_settlement/adjudication.py` `src/promo_slot_allocator/seckill_settlement/ledger.py` `src/promo_slot_allocator/seckill_settlement/service.py` | `tests/test_seckill_settlement.py` |

## 模块依赖图（DAG）

- `M1` (`campaign_intent_scorer`) -> 无跨模块依赖
- `M4` (`brand_freq_capper`) -> 无跨模块依赖（仅依赖 `core.promo_store`）
- `M2` (`multitask_bid_ranker`) -> `M1`（仅经由 `contracts`）
- `M3` (`margin_floor_guard`) -> `M2`（仅经由 `contracts`）
- `M5` (`countdown_urgency_decay`) -> `M3`, `M4`（仅经由 `contracts` / `service`）
- `M6` (`slot_constraint_solver`) -> `M4`, `M5`（仅经由 `contracts` / `service`）
- `M7` (`promo_receipt_store`) -> `M1..M6`（仅经由 `contracts` / `service`）
- `M8` (`seckill_settlement`) -> 仅依赖 `core.promo_store` 与 `M4` 的小时桶工具 `compute_window_bucket`，与 M1..M7 无环、物理隔离

## 跨模块状态传播验证

在 `M4` (`brand_freq_capper`) 发布新版本大促策略后：
1. 新策略连同规范化 `policy_hash` 原子写入 SQLite WAL `promo_policies` 表；
2. `M5` (`countdown_urgency_decay`) 检测到 `policy_hash` 变更后自动驱逐旧版本倒计时曲线缓存，按新 `urgency_gamma` 重算紧迫度倍率；
3. `M6` (`slot_constraint_solver`) 读取新策略的 `ad_ratio_cap`、`flash_ratio_target`、`brand_window_cap` 与 `min_ad_gap` 重新计算通道坑位配额；
4. `M4` 持久化本次曝光导致的品牌 / 店铺计数增量至 `brand_slot_usage` 表；
5. `M7` (`promo_receipt_store`) 将新策略版本号、策略哈希、终排坑位单及毛利护栏拦截明细写入 `slot_receipts`、`receipt_slot_items` 与 `receipt_guard_blocks`。

## 深度陷阱登记表

| 编号 | 类别 | 触发风险与处理策略 | 处理位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| TRAP-31 | AI/ML 数值稳定 | 极端意图 logits（如 ±480 或全负 -950）直接 `exp` 会导致 `OverflowError` 或 `0/0` NaN；采用 max-shift `log-sum-exp` 稳定化 softmax | `src/promo_slot_allocator/campaign_intent_scorer/intent_softmax.py:58` | `tests/test_campaign_intent_scorer.py::TestCampaignIntentScorer::test_trap31_extreme_logits_no_overflow_or_nan` `tests/test_campaign_intent_scorer.py::TestCampaignIntentScorer::test_trap31_all_deep_negative_logits_still_sum_to_one` |
| TRAP-50 | AI/ML 位置偏置 | 深坑位历史曝光 propensity 极小（如 0.001）时朴素 1/p IPS 方差爆炸劫持首屏；通过 propensity 下限截断 + 权重上限 + SNIPS 归一化约束纠偏幅度 | `src/promo_slot_allocator/multitask_bid_ranker/ips_fusion_engine.py:30` | `tests/test_multitask_bid_ranker.py::TestMultitaskBidRanker::test_trap50_clipped_ips_prevents_deep_slot_variance_explosion` |
| TRAP-19 | 金额精度与规则仲裁 | 浮点毛利率在阈值边界易发生二进制舍入漂移，且全局/类目/层级多规则并存时易产生冲突判决；采用 `Decimal` 精确四舍五入与确定性优先级/粒度仲裁 | `src/promo_slot_allocator/margin_floor_guard/commission_arbitrator.py:52` `src/promo_slot_allocator/margin_floor_guard/commission_arbitrator.py:92` | `tests/test_margin_floor_guard.py::TestMarginFloorGuard::test_trap19_exact_decimal_boundary_avoids_float_drift` `tests/test_margin_floor_guard.py::TestMarginFloorGuard::test_trap19_priority_arbitration_picks_tier_override_over_category_and_global` |
| TRAP-25 | 策略时间窗重叠 | 同一会场多个生效中策略时间区间重叠会导致线上路由歧义；在 SQLite 事务内执行半开区间 `[effective_from, effective_to)` 冲突检测并拒绝重叠发布，同时允许零点零间隔衔接滚动 | `src/promo_slot_allocator/brand_freq_capper/policy_cap_registry.py:23` `src/promo_slot_allocator/brand_freq_capper/policy_cap_registry.py:71` | `tests/test_brand_freq_capper.py::TestBrandFreqCapper::test_trap25_overlapping_effective_window_rejected` `tests/test_brand_freq_capper.py::TestBrandFreqCapper::test_trap25_adjacent_half_open_windows_allowed` |
| TRAP-54 | 策略更新缓存陈旧 | 策略发布修改 `urgency_gamma` 后若倒计时曲线缓存仅按 `(campaign_id, minute)` 索引将持续返回旧倍率；改用 `(venue_id, policy_hash, bucket_minute)` 并在哈希变化时自动驱逐旧条目 | `src/promo_slot_allocator/countdown_urgency_decay/urgency_curve_cache.py:126` | `tests/test_countdown_urgency_decay.py::TestCountdownUrgencyDecay::test_trap54_policy_publish_invalidates_stale_urgency_curve_cache` |
| TRAP-24 | 整数坑位守恒 | 浮点通道占比直接取整或四舍五入会导致分配坑位总和漂移（如 10 坑三等分 3+3+3=9）；采用 Hamilton 最大余数法在满足广告上限前提下严格保证 `sum(quotas) == total_slots` | `src/promo_slot_allocator/slot_constraint_solver/quota_conserver.py:28` | `tests/test_slot_constraint_solver.py::TestSlotConstraintSolver::test_trap24_largest_remainder_strictly_conserves_total_slots` |
| TRAP-43 | 空候选指标安全 | 当所有候选被护栏拦截或过期压制导致可用候选为 0 时，均值/NDCG 计算易触发 `ZeroDivisionError` 或 NaN；返回 `degraded_reason="NO_ELIGIBLE_CANDIDATES"` 与有限/空安全指标 | `src/promo_slot_allocator/slot_constraint_solver/quota_conserver.py:85` | `tests/test_slot_constraint_solver.py::TestSlotConstraintSolver::test_trap43_empty_eligible_pool_returns_safe_bounded_metrics` |
| TRAP-61 | 并发末位超发 | 并发秒杀请求按“先读后写”检查额度会同时读到相同剩余量而双双成交，导致品牌/店铺本小时超发；将容量检查、`RESERVE` 流水与订单插入放进同一个 `BEGIN IMMEDIATE` 写事务，由 SQLite WAL 锁串行化，败者在锁内看到更新后余额并失败 | `src/promo_slot_allocator/seckill_settlement/service.py` `src/promo_slot_allocator/seckill_settlement/ledger.py` | `tests/test_seckill_settlement.py::TestConcurrentLastSlotContention::test_wait_confirm_never_over_issues_brand_capacity_under_race` |
| TRAP-62 | 幂等键复用与重复扣减 | 仅以订单号判重无法识别“同号改内容”，而同参重试又可能重复落额度；对剔除单号的业务字段计算 SHA-256 指纹，指纹不一致返回 `409 IDEMPOTENCY_CONTENT_MISMATCH`，一致则回放原回执且不新增 `RESERVE` 流水 | `src/promo_slot_allocator/seckill_settlement/contracts.py` `src/promo_slot_allocator/seckill_settlement/service.py` | `tests/test_seckill_settlement.py::TestSeckillSettlementService::test_same_order_changed_content_is_rejected` `tests/test_seckill_settlement.py::TestSeckillSettlementService::test_same_order_same_params_replay_does_not_double_deduct` |
| TRAP-63 | 预留与回执非原子 | 额度预留提交后、回执写入前崩溃会留下“只扣额度查不到回执”的悬挂订单；引入 `PROCESSING` 两阶段状态、可注入崩溃钩子与 `recover_pending()` 启动扫描，恢复时复用已落库预留继续确认，对账报告同时校验流水余额、负余额事件与无回执结算单 | `src/promo_slot_allocator/seckill_settlement/service.py` | `tests/test_seckill_settlement.py::TestSeckillSettlementService::test_crash_after_reserve_resume_repairs_quota_and_receipt` `tests/test_seckill_settlement.py::TestSeckillSettlementService::test_reconcile_detects_receiptless_settled_order` |
| TRAP-64 | 末位裁定留痕撞键 | 裁定 ID 若只按业务指标做确定性哈希，多个订单在相同拥堵指标下会生成相同 `decision_id` 撞唯一约束并回滚成悬挂事务；将 `order_no` 纳入哈希，既保持同单复算稳定又保证跨单唯一 | `src/promo_slot_allocator/seckill_settlement/adjudication.py` | `tests/test_seckill_settlement.py::TestConcurrentLastSlotContention::test_leave_empty_never_over_issues_and_records_each_adjudication` |
