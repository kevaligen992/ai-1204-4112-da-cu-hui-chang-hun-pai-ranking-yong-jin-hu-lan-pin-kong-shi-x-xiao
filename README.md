> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# promo_slot_allocator

大促会场混排多目标精排、坑位佣金护栏、品牌频控时效重排与并发秒杀末位裁定落账服务（纯 Python 3.11 标准库实现，无第三方依赖）。

## 业务定位

- **领域**：AI/ML - 搜索与推荐
- **核心业务对象**：大促会场混排商品 / 广告候选与坑位频控策略
- **核心交付结果**：受毛利与佣金护栏、品牌/店铺频控窗及活动倒计时约束的终排坑位单与 SQLite WAL 审计回执；并发秒杀末位争抢的可复核裁定、幂等指纹与崩溃恢复对账

## 架构概览

项目采用 8 个物理隔离的业务子包（严格 DAG 无环，跨模块仅经由公开 `contracts` / `service` 门面衔接）：

1. `campaign_intent_scorer`：基于 log-sum-exp 数值稳定化 softmax 的大促秒杀 vs 自然逛街意图打分。
2. `multitask_bid_ranker`：自然商品预期 GMV 与商业广告 eCPM 异构混排融合，结合截断式 IPS 位置偏置纠偏。
3. `margin_floor_guard`：基于 `Decimal` 精确算术的毛利、补贴、网关费、广告抵扣核算与多级规则优先级仲裁。
4. `brand_freq_capper`：SQLite WAL 品牌 / 店铺坑位频控计数器与大促策略版本注册中心（含生效窗重叠校验）。
5. `countdown_urgency_decay`：大促倒计时分段紧迫度加权、过期秒杀强制压制与按策略哈希自动失效的曲线缓存。
6. `slot_constraint_solver`：Hamilton 最大余数法整坑配额守恒、广告最小间距约束与空候选安全降级指标计算。
7. `promo_receipt_store`：贯穿全链路的 SQLite WAL 坑位分配回执账本（支持幂等重放、版本筛选与原子 JSON 导出）。
8. `seckill_settlement`：并发秒杀末位争抢裁定（WAIT_CONFIRM / LEAVE_EMPTY / AUTO 规则留痕）、订单号幂等指纹、额度复式流水与 PROCESSING 崩溃恢复对账。

## 本地运行（零依赖）

运行全量单元测试：

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

运行 CLI 正常与降级演练：

```bash
PYTHONPATH=src python3 -m promo_slot_allocator.cli demo
PYTHONPATH=src python3 -m promo_slot_allocator.cli degraded
PYTHONPATH=src python3 -m promo_slot_allocator.cli seckill-demo
```

启动标准库 HTTP API 服务：

```bash
PYTHONPATH=src python3 -m promo_slot_allocator.api --host 0.0.0.0 --port 8000
```

## Docker Compose 启动

```bash
docker compose up --build
```

服务默认映射宿主机端口 `18212` 至容器 `8000`（可通过 `PORT` 环境变量覆盖）。

## HTTP API 端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 服务存活状态与 SQLite WAL 模式检查 |
| `GET` | `/routes` | 查看已注册的全部 HTTP 路由 |
| `POST` | `/api/allocate` | 执行 7 模块混排精排、护栏、频控与回执落库 |
| `POST` | `/api/policy/publish` | 发布新版本大促策略（校验时间窗重叠并刷新下游缓存） |
| `GET` | `/api/policy/current` | 查询当前生效策略及历史版本 |
| `GET` | `/api/receipts` | 按会场、活动、策略版本或 `receipt_id` 查询回执 |
| `POST` | `/api/seckill/settle` | 秒杀订单末位裁定与频控额度落账（幂等指纹 + 回执） |
| `POST` | `/api/seckill/resume` | 恢复单笔中断在 `PROCESSING` 的秒杀订单并对齐额度与回执 |
| `POST` | `/api/seckill/recover` | 进程重启后批量恢复全部中断秒杀订单 |
| `GET` | `/api/seckill/reconcile` | 额度复式流水、订单状态与回执三方对账 |
| `GET` | `/api/seckill/decisions` | 查询末位争抢裁定留痕（业务指标、命中规则、选择侧与理由） |

详细契约与深度算法说明见 [docs/SPEC.md](docs/SPEC.md) 与 [docs/DEPTH.md](docs/DEPTH.md)。
