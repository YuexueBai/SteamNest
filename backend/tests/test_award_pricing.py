"""社区奖励正常计费与全局免费模式关闭回归测试。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.awards import orders as award_orders
from app.core.database import Base
from app.core.models import AwardPricing, SteamAccount, User
from app.integrations.steam.accounts import ServiceAccount
from app.integrations.steam.http import SteamServiceError


class AwardPricingNormalChargeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite:///:memory:", connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine, class_=Session, autoflush=False, expire_on_commit=False
        )

    def tearDown(self) -> None:
        self.engine.dispose()

    def test_ensure_pricing_defaults_to_paid(self) -> None:
        with self.SessionLocal() as db:
            pricing = award_orders.ensure_pricing(db)
            self.assertEqual(pricing.currency, "CNY")
            self.assertEqual(pricing.price_cents_per_1000_points, 100)

    def test_update_pricing_allows_rate_change(self) -> None:
        with self.SessionLocal() as db:
            updated = award_orders.update_pricing(db, price_cents_per_1000_points=150)
            self.assertEqual(updated.price_cents_per_1000_points, 150)

            with self.assertRaises(SteamServiceError) as ctx:
                award_orders.update_pricing(db, price_cents_per_1000_points=-1)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_create_order_charges_normally_and_waits_for_payment(self) -> None:
        now = datetime.now(timezone.utc)
        provider = ServiceAccount(
            steam_id="76561198000000001",
            nickname="Provider-1",
            cookie=(),
        )
        catalog = [
            {"reactionid": "1", "title": "Take My Points", "points_cost": 500},
            {"reactionid": "2", "title": "Warm Blanket", "points_cost": 1000},
        ]

        with self.SessionLocal() as db:
            user = User(
                username="buyer1",
                password_hash="not-used",
            )
            db.add(user)
            db.flush()
            db.add(
                SteamAccount(
                    user_id=user.id,
                    steam_id="76561198000000002",
                    bound_at=now,
                )
            )
            db.commit()

            with (
                patch.object(
                    award_orders.service_accounts,
                    "find_account",
                    return_value=provider,
                ),
                patch.object(
                    award_orders.service_accounts,
                    "remember_steam_profile",
                    return_value=None,
                ),
                patch.object(
                    award_orders,
                    "_require_public_profile",
                    return_value={"personaname": "BuyerSteam"},
                ),
                patch.object(
                    award_orders.award_service,
                    "fetch_awards",
                    return_value=catalog,
                ),
                patch.object(
                    award_orders.award_service,
                    "fetch_target_reactions",
                    return_value=set(),
                ),
                patch.object(
                    award_orders.award_service,
                    "fetch_points",
                    return_value=10000,
                ),
                patch.object(award_orders, "dispatch_delivery") as mock_dispatch,
            ):
                order = award_orders.create_order(
                    db, user.id, provider.steam_id, ["1", "2"]
                )

            self.assertEqual(order.required_points, 1500)
            self.assertEqual(order.list_price_cents, 150)
            self.assertEqual(order.price_cents, 150)
            self.assertEqual(order.price_formatted, "¥1.50")
            self.assertEqual(order.status, award_orders.PENDING_PAYMENT)
            self.assertIsNone(order.paid_at)
            self.assertIsNotNone(order.expires_at)
            mock_dispatch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
