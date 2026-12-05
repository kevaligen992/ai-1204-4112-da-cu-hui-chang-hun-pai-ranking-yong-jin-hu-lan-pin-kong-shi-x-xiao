"""SQLite WAL campaign policy registry with window overlap detection (TRAP-25) & cap counter."""

from __future__ import annotations

from datetime import datetime, timezone
import sqlite3

from promo_slot_allocator.brand_freq_capper.contracts import (
    BrandCapSnapshot,
    CampaignPolicySpec,
    PolicyPublishResult,
    parse_utc_iso,
)
from promo_slot_allocator.core.promo_store import PolicyOverlapError, PromoSQLiteStore


def intervals_overlap_half_open(
    start_a: datetime,
    end_a: datetime,
    start_b: datetime,
    end_b: datetime,
) -> bool:
    """Check whether half-open intervals [start_a, end_a) and [start_b, end_b) intersect (TRAP-25).

    Adjacent windows where end_a == start_b or end_b == start_a are strictly non-overlapping
    so midnight rollovers (e.g. [00:00, 24:00) -> [24:00, 48:00)) publish cleanly.
    """
    return start_a < end_b and start_b < end_a


def compute_window_bucket(now_iso: str, bucket_hours: int = 1) -> str:
    """Map a UTC timestamp onto its hourly/multi-hour frequency-cap bucket key."""
    dt = parse_utc_iso(now_iso)
    floored_hour = (dt.hour // max(1, bucket_hours)) * max(1, bucket_hours)
    return f"{dt.strftime('%Y-%m-%d')}T{floored_hour:02d}"


def _row_to_policy(row: sqlite3.Row) -> CampaignPolicySpec:
    return CampaignPolicySpec(
        campaign_id=str(row["campaign_id"]),
        venue_id=str(row["venue_id"]),
        version=int(row["version"]),
        effective_from=str(row["effective_from"]),
        effective_to=str(row["effective_to"]),
        ad_ratio_cap=float(row["ad_ratio_cap"]),
        flash_ratio_target=float(row["flash_ratio_target"]),
        brand_window_cap=int(row["brand_window_cap"]),
        shop_window_cap=int(row["shop_window_cap"]),
        min_ad_gap=int(row["min_ad_gap"]),
        urgency_gamma=float(row["urgency_gamma"]),
        post_deadline_penalty=float(row["post_deadline_penalty"]),
        gateway_fee_rate=str(row["gateway_fee_rate"]),
        status=str(row["status"]),
        policy_hash=str(row["policy_hash"]),
    )


class SQLitePolicyCapRegistry:
    """Transactional SQLite WAL store for campaign policies and brand/shop frequency caps."""

    def __init__(self, store: PromoSQLiteStore) -> None:
        self.store = store

    def publish_policy(
        self,
        spec: CampaignPolicySpec,
        *,
        supersede_same_campaign: bool = False,
        published_at: str | None = None,
    ) -> PolicyPublishResult:
        """Persist a new policy version after enforcing window non-overlap (TRAP-25)."""
        spec.validate()
        new_start = parse_utc_iso(spec.effective_from)
        new_end = parse_utc_iso(spec.effective_to)
        policy_hash = spec.compute_hash()
        ts_now = published_at or datetime.now(timezone.utc).isoformat()
        superseded: list[int] = []

        with self.store.transaction() as conn:
            rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ? AND status = 'active'
                ORDER BY version ASC
                """,
                (spec.venue_id,),
            ).fetchall()

            for row in rows:
                ex_start = parse_utc_iso(str(row["effective_from"]))
                ex_end = parse_utc_iso(str(row["effective_to"]))
                if not intervals_overlap_half_open(new_start, new_end, ex_start, ex_end):
                    continue
                same_campaign = str(row["campaign_id"]) == spec.campaign_id
                if supersede_same_campaign and same_campaign and int(row["version"]) < spec.version:
                    conn.execute(
                        "UPDATE promo_policies SET status = 'superseded' WHERE id = ?",
                        (int(row["id"]),),
                    )
                    superseded.append(int(row["version"]))
                else:
                    raise PolicyOverlapError(
                        f"Policy {spec.campaign_id}:v{spec.version} "
                        f"[{spec.effective_from}, {spec.effective_to}) overlaps active "
                        f"{row['campaign_id']}:v{row['version']} "
                        f"[{row['effective_from']}, {row['effective_to']}) on venue {spec.venue_id}"
                    )

            conn.execute(
                """
                INSERT INTO promo_policies (
                    campaign_id, venue_id, version, effective_from, effective_to,
                    ad_ratio_cap, flash_ratio_target, brand_window_cap, shop_window_cap,
                    min_ad_gap, urgency_gamma, post_deadline_penalty, gateway_fee_rate,
                    policy_hash, status, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                """,
                (
                    spec.campaign_id,
                    spec.venue_id,
                    spec.version,
                    new_start.isoformat(),
                    new_end.isoformat(),
                    spec.ad_ratio_cap,
                    spec.flash_ratio_target,
                    spec.brand_window_cap,
                    spec.shop_window_cap,
                    spec.min_ad_gap,
                    spec.urgency_gamma,
                    spec.post_deadline_penalty,
                    spec.gateway_fee_rate,
                    policy_hash,
                    ts_now,
                ),
            )

        stored = CampaignPolicySpec(
            **{
                **spec.to_dict(),
                "effective_from": new_start.isoformat(),
                "effective_to": new_end.isoformat(),
                "policy_hash": policy_hash,
                "status": "active",
            }
        )
        return PolicyPublishResult(
            policy=stored,
            superseded_versions=tuple(superseded),
            published_at=ts_now,
        )

    def fetch_active_policy(self, venue_id: str, now_iso: str) -> CampaignPolicySpec | None:
        """Look up the active policy whose half-open effective window contains now_iso."""
        target = parse_utc_iso(now_iso)
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ? AND status = 'active'
                ORDER BY version DESC, id DESC
                """,
                (venue_id,),
            ).fetchall()
        for row in rows:
            start_dt = parse_utc_iso(str(row["effective_from"]))
            end_dt = parse_utc_iso(str(row["effective_to"]))
            if start_dt <= target < end_dt:
                return _row_to_policy(row)
        return None

    def list_policies(self, venue_id: str) -> list[CampaignPolicySpec]:
        """List all policy versions for a venue ordered newest first."""
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM promo_policies
                WHERE venue_id = ?
                ORDER BY version DESC, id DESC
                """,
                (venue_id,),
            ).fetchall()
        return [_row_to_policy(row) for row in rows]

    def load_cap_snapshot(
        self,
        venue_id: str,
        campaign_id: str,
        policy_version: int,
        window_bucket: str,
    ) -> BrandCapSnapshot:
        """Read current brand and shop exposure counters from SQLite WAL."""
        brand_counts: dict[str, int] = {}
        shop_counts: dict[str, int] = {}
        with self.store.read_session() as conn:
            rows = conn.execute(
                """
                SELECT entity_type, entity_id, exposure_count
                FROM brand_slot_usage
                WHERE venue_id = ? AND campaign_id = ? AND policy_version = ? AND window_bucket = ?
                """,
                (venue_id, campaign_id, policy_version, window_bucket),
            ).fetchall()
        for row in rows:
            if row["entity_type"] == "brand":
                brand_counts[str(row["entity_id"])] = int(row["exposure_count"])
            elif row["entity_type"] == "shop":
                shop_counts[str(row["entity_id"])] = int(row["exposure_count"])
        return BrandCapSnapshot(
            venue_id=venue_id,
            campaign_id=campaign_id,
            policy_version=policy_version,
            window_bucket=window_bucket,
            brand_counts=brand_counts,
            shop_counts=shop_counts,
        )

    def increment_exposures(
        self,
        venue_id: str,
        campaign_id: str,
        policy_version: int,
        window_bucket: str,
        brand_increments: dict[str, int],
        shop_increments: dict[str, int],
    ) -> BrandCapSnapshot:
        """Atomically increment brand and shop exposure counters in SQLite WAL."""
        ts_now = datetime.now(timezone.utc).isoformat()
        with self.store.transaction() as conn:
            for entity_type, inc_map in (("brand", brand_increments), ("shop", shop_increments)):
                for entity_id, delta in inc_map.items():
                    if delta <= 0:
                        continue
                    conn.execute(
                        """
                        INSERT INTO brand_slot_usage (
                            venue_id, campaign_id, policy_version, window_bucket,
                            entity_type, entity_id, exposure_count, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(venue_id, campaign_id, policy_version, window_bucket, entity_type, entity_id)
                        DO UPDATE SET
                            exposure_count = exposure_count + excluded.exposure_count,
                            updated_at = excluded.updated_at
                        """,
                        (
                            venue_id,
                            campaign_id,
                            policy_version,
                            window_bucket,
                            entity_type,
                            entity_id,
                            int(delta),
                            ts_now,
                        ),
                    )
        return self.load_cap_snapshot(venue_id, campaign_id, policy_version, window_bucket)
