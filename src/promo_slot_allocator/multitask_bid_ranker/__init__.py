"""Multitask bid ranker fusing organic GMV and ad eCPM with IPS debiasing."""

from __future__ import annotations

from promo_slot_allocator.multitask_bid_ranker.contracts import (
    VALID_CHANNELS,
    CandidateListing,
    RankFusionSummary,
    RankWeights,
    ScoredListing,
)
from promo_slot_allocator.multitask_bid_ranker.service import MultitaskBidRankerService

__all__ = [
    "VALID_CHANNELS",
    "CandidateListing",
    "MultitaskBidRankerService",
    "RankFusionSummary",
    "RankWeights",
    "ScoredListing",
]
