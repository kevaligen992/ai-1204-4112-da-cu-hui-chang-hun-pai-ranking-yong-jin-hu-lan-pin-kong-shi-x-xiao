# 接口契约与数据字典（promo_slot_allocator）

## 1. 核心数据对象

### 1.1 用户意图特征（`PromoIntentFeature`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `user_id` | `str` | 非空 | 用户标识 |
| `campaign_stage` | `str` | `preheat` / `peak` / `encore` | 大促阶段先验 |
| `flash_clicks_1h` | `int` | `>= 0` | 近 1 小时秒杀坑位点击数 |
| `coupon_claims_24h` | `int` | `>= 0` | 近 24 小时领券次数 |
| `brand_repeat_orders` | `int` | `>= 0` | 历史复购品牌单数 |
| `organic_browse_depth` | `int` | `>= 0` | 自然浏览深度 |
| `cart_value_cny` | `float` | `>= 0` | 购物车商品总额（元） |
| `channel_logits` | `object` | 4 通道有限实数 | `flash_burst`、`coupon_hunter`、`brand_loyal`、`organic_browse` 原始 logit |

### 1.2 混排候选条目（`CandidateListing`）

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `sku_id` / `brand_id` / `shop_id` | `str` | 非空 | SKU、品牌与店铺主键 |
| `category` / `tier` | `str` | 非空 | 类目与商家层级（用于毛利规则匹配） |
| `channel` | `str` | `organic` / `sponsored_ad` / `flash_deal` | 候选来源通道 |
| `list_price` / `platform_subsidy` / `landed_cost` | `Decimal` 字符串 | 价格 > 0，其余 >= 0 | 吊牌价、平台补贴与到仓成本 |
| `commission_rate` / `ad_bid_cpm` | `Decimal` 字符串 | `>= 0` | 平台抽佣率与广告千次曝光出价 |
| `predicted_ctr` / `predicted_cvr` | `float` | `[0, 1]` | 模型预估点击率与转化率 |
| `historical_position` / `logged_propensity` | `int` / `float` | `>= 1` / `(0, 1]` | 历史曝光位次与日志采样倾向度 |
| `stock_remaining` / `stock_initial` | `int` | `>= 0` / `>= 1` | 剩余库存与初始活动库存 |
| `countdown_end_iso` | `str` | ISO-8601 UTC | 活动倒计时截止时刻 |

### 1.3 大促坑位策略（`CampaignPolicySpec`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `campaign_id` / `venue_id` | `str` | 活动 ID 与会场 ID |
| `version` | `int` | 单调递增策略版本号 |
| `effective_from` / `effective_to` | `str` | 半开生效时间窗 `[effective_from, effective_to)` |
| `ad_ratio_cap` / `flash_ratio_target` | `float` | 广告占比硬上限与秒杀目标占比 |
| `brand_window_cap` / `shop_window_cap` | `int` | 滚动时间桶内单品牌 / 单店铺最大坑位曝光数 |
| `min_ad_gap` | `int` | 两条商业广告之间的最小非广告间隔坑位数 |
| `urgency_gamma` / `post_deadline_penalty` | `float` | 倒计时紧迫度增益系数与过期后惩罚系数 |
| `policy_hash` | `str` | 策略全字段规范化 SHA-256 前 24 位指纹 |

## 2. SQLite WAL 表结构

- `promo_policies`：按 `(venue_id, campaign_id, version)` 唯一约束存储策略版本、`status`（`active` / `superseded`）与 `policy_hash`。
- `brand_slot_usage`：按 `(venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)` 累加实时品牌与店铺坑位曝光数。
- `slot_receipts`：按 `receipt_id` 主键与 `request_id` 唯一索引存储每次坑位分配的策略版本、哈希、降级原因、审计摘要与指标 JSON。
- `receipt_slot_items`：外键关联 `slot_receipts`，逐条记录终排坑位单的 SKU、通道、净毛利率与紧迫度倍率。
- `receipt_guard_blocks`：外键关联 `slot_receipts`，记录被毛利 / 佣金护栏拦截的候选及命中规则 ID。

### 2.1 M8 秒杀末位裁定与频控落账表

- `seckill_hourly_plans`：按 `(venue_id, campaign_id, window_bucket, brand_id, shop_id)` 唯一登记品牌 / 店铺本小时秒杀坑位容量（容量来源为请求显式参数或 `seckill_settlement` 配置）。
- `seckill_order_entries`：以 `order_no` 为主键的幂等订单表，保存请求指纹 `request_fingerprint`、生命周期 `state`（`PROCESSING` / `SETTLED` / `REJECTED` / `FAILED`）、预留额度、末位标记、回执 ID 与失败原因。
- `seckill_quota_journal`：额度复式流水，`RESERVE`（预留，正 delta）、`SETTLE`（确认，零 delta 并绑定回执）、`RELEASE`（末位留空释放，负 delta 并绑定回执），每条流水带 `balance_after` 运行余额，负余额即异常。
- `seckill_receipts`：以 `receipt_id` 主键、`order_no` 唯一索引存储秒杀落账回执，含结算额度、末位裁定 ID 与绑定订单全部要素的 `audit_digest`（SHA-256）。
- `last_slot_decisions`：末位争抢裁定留痕，保存裁定时刻品牌 / 店铺剩余额度、队列深度、在途请求、桶剩余分钟、策略模式、命中规则 ID（`LSR-00..04`）、选择侧（`HOLD_LAST_SLOT` / `LEAVE_EMPTY`）与中文理由。

## 3. 错误码规范

| HTTP 状态码 | 错误码 | 触发场景 |
| --- | --- | --- |
| `400` | `INVALID_CANDIDATE` | 候选特征缺失、NaN/Inf、概率越界或非法通道 |
| `400` | `MARGIN_VIOLATION` | 毛利规则配置非法或非有限 Decimal |
| `400` | `SLOT_BUDGET_ERROR` | 坑位预算越界或通道占比和为 0 |
| `400` | `INVALID_SECKILL_ORDER` | 秒杀订单必填字段缺失、数量越界或非法末位策略模式 |
| `404` | `POLICY_NOT_FOUND` | 请求时刻无匹配生效策略 |
| `404` | `RECEIPT_NOT_FOUND` | 指定 `receipt_id` 不存在 |
| `409` | `POLICY_WINDOW_OVERLAP` | 新发布策略与同会场生效策略时间窗重叠 |
| `409` | `IDEMPOTENCY_CONTENT_MISMATCH` | 同一 `order_no` 重试时业务参数指纹与首次请求不一致 |
| `409` | `SECKILL_ORDER_STATE_CONFLICT` | 秒杀订单在不兼容的生命周期状态下被恢复 / 确认 |
| `409` | `SECKILL_QUOTA_EXHAUSTED` | 品牌 / 店铺本小时秒杀额度在预留阶段已耗尽 |

## 4. CLI 命令规范

- `python3 -m promo_slot_allocator.cli demo [--db PATH]`：执行峰值会场分配、发布返场 v2 策略并输出全链路 JSON。
- `python3 -m promo_slot_allocator.cli degraded [--db PATH]`：注入极端 logits、重叠策略、负毛利商品与过期秒杀，输出安全降级 JSON。
- `python3 -m promo_slot_allocator.cli seckill-demo [--db PATH]`：演练 M8 末位裁定、幂等重放与额度对账。
- `python3 -m promo_slot_allocator.cli seckill-settle --input FILE [--db PATH]`：提交单笔秒杀订单落账。
- `python3 -m promo_slot_allocator.cli seckill-reconcile [--db PATH]`：输出秒杀额度复式流水与订单 / 回执对账报告。
- `python3 -m promo_slot_allocator.cli seckill-decisions [--brand-id ID] [--limit N] [--db PATH]`：查询末位裁定留痕。
- `python3 -m promo_slot_allocator.cli publish-policy --input FILE [--supersede] [--db PATH]`：发布策略。
- `python3 -m promo_slot_allocator.cli allocate --input FILE [--db PATH]`：执行单次坑位分配。
- `python3 -m promo_slot_allocator.cli receipts [--venue-id ID] [--limit N] [--db PATH]`：查询落库回执。

## 5. M8 秒杀落账语义

### 5.1 幂等与同号改内容识别

- 幂等键为 `order_no`；请求指纹 `request_fingerprint` 为剔除 `order_no` 后业务字段的规范化 SHA-256。
- 同号同参重试：终态订单直接回放原回执（`idempotent_replay=true`），不新增任何 `RESERVE` 流水；`PROCESSING` 订单走恢复路径。
- 同号改内容重试：指纹不一致即返回 `409 IDEMPOTENCY_CONTENT_MISMATCH`，拒绝以同一单号承载不同业务内容，且不产生任何额度变更。

### 5.2 末位争抢裁定（可复核）

- 所有容量检查与流水写入都在 `BEGIN IMMEDIATE` 写事务内完成，SQLite WAL 文件锁将同库并发写串行化，品牌 / 店铺额度不可能超发。
- `WAIT_CONFIRM`：末位请求经可注入确认钩子阻塞后成交，保证不超发，峰值响应可观测变慢（结果体 `waited_ms`）。
- `LEAVE_EMPTY`：末位留空立即返回，先 `RESERVE` 再同事务 `RELEASE`，额度归零、坑位可被后续小时重新售卖，订单状态 `REJECTED` 且回执留痕。
- `AUTO`：按有序规则 `LSR-01`（临近整点强制等待）→ `LSR-02`（在途与队列双拥堵留空）→ `LSR-03`（深队列留空）→ `LSR-04`（默认等待）裁定，全部输入指标与理由持久化到 `last_slot_decisions`。

### 5.3 中途失败恢复与对账

- 预留事务提交后、回执确认前进程崩溃，订单停留在 `PROCESSING`；重启后 `POST /api/seckill/recover` 或 `resume(order_no)` 依据已落库预留继续确认，不重复扣减。
- 对账报告比对流水合计余额与 `SETTLED` 订单结算量，并检查负余额事件、无回执的结算订单与遗留 `PROCESSING`，全部一致才 `balanced=true`，杜绝“只扣额度却查不到回执”。
