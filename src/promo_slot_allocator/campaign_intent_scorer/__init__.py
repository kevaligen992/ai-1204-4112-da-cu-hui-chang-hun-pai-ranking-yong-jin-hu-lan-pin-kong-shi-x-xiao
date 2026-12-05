"""Campaign intent scoring module for flash-sale vs organic traffic routing."""

from __future__ import annotations

from promo_slot_allocator.campaign_intent_scorer.contracts import (
    INTENT_CHANNELS,
    ChannelLogits,
    IntentBatchOutput,
    IntentProfile,
    PromoIntentFeature,
)
from promo_slot_allocator.campaign_intent_scorer.service import CampaignIntentService

__all__ = [
    "INTENT_CHANNELS",
    "CampaignIntentService",
    "ChannelLogits",
    "IntentBatchOutput",
    "IntentProfile",
    "PromoIntentFeature",
]
