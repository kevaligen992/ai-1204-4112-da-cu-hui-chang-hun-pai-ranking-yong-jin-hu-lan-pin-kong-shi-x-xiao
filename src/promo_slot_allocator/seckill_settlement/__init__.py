"""M8 秒杀末位裁定与频控落账（seckill_settlement）。

职责边界（与 M1..M7 严格隔离，仅依赖 ``core.promo_store`` 与 M4 的小时桶工具）：

1. 同品牌/店铺本小时秒杀坑位的并发争抢裁定（末位等待确认 vs 末位留空）；
2. 以订单号为幂等键的请求指纹识别（同号改内容拒绝、同参重试不重复扣减）；
3. 额度复式流水 + 回执同事务原子落账，支持 PROCESSING 中断后恢复与对账。
"""

from __future__ import annotations

from promo_slot_allocator.seckill_settlement.contracts import (
    LastSlotAdjudication,
    LastSlotContext,
    QuotaReconciliationReport,
    SeckillOrderRequest,
    SeckillReceipt,
    SeckillSettlementResult,
)
from promo_slot_allocator.seckill_settlement.service import SeckillSettlementService

__all__ = [
    "LastSlotAdjudication",
    "LastSlotContext",
    "QuotaReconciliationReport",
    "SeckillOrderRequest",
    "SeckillReceipt",
    "SeckillSettlementResult",
    "SeckillSettlementService",
]
