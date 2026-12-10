"""支付模式清理（移除 mock）与最终交货环境变量开关单元测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.awards import orders as award_orders
from app.core import config
from app.domains.games import orders as game_orders
from app.core.database import Base
from app.core.domain_types import AwardOrderItemStatus, AwardOrderStatus, GameOrderStatus
from app.core.models import AwardOrder, AwardOrderItem, GameOrder, SteamAccount, User
from app.routers.payments import get_payment_config
from app.core.schemas import PaymentConfigOut
from app.integrations.steam.http import SteamServiceError


class DeliverySwitchTests(unittest.TestCase):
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

    def _seed_user_and_binding(self, db: Session) -> User:
        now = datetime.now(timezone.utc)
        user = User(username="sandbox_tester", password_hash="not-used")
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
        return user

    def test_payment_config_rejects_mock_and_exposes_delivery_switches(self) -> None:
        with self.assertRaises(ValidationError):
            PaymentConfigOut(
                payment_mode="mock",  # type: ignore[arg-type]
                alipay_enabled=False,
                alipay_sandbox=True,
            )

        with (
            patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
            patch.object(config, "ALIPAY_IS_SANDBOX", True),
            patch.object(config, "STEAM_GAME_DELIVERY_ENABLED", False),
            patch.object(config, "STEAM_AWARD_DELIVERY_ENABLED", False),
        ):
            out = get_payment_config()
            self.assertEqual(out.payment_mode, "alipay")
            self.assertTrue(out.alipay_sandbox)
            self.assertFalse(out.game_delivery_enabled)
            self.assertFalse(out.award_delivery_enabled)

    def test_game_delivery_disabled_confirms_payment_without_touching_steam(self) -> None:
        now = datetime.now(timezone.utc)
        with self.SessionLocal() as db:
            user = self._seed_user_and_binding(db)
            order = GameOrder(
                user_id=user.id,
                app_id=570,
                game_name="Test Game",
                recipient_steam_id="76561198000000002",
                service_steam_id="76561198000000001",
                price_cents=1200,
                currency="CNY",
                price_formatted="¥12.00",
                reserved_cents=1200,
                reserved_currency="CNY",
                status=GameOrderStatus.PENDING_PAYMENT.value,
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(minutes=15),
            )
            db.add(order)
            db.commit()
            db.refresh(order)

            with (
                patch.object(config, "STEAM_GAME_DELIVERY_ENABLED", False),
                patch.object(
                    game_orders.steam_checkout,
                    "purchase_gift_copy",
                    side_effect=AssertionError("purchase_gift_copy must not be called"),
                ),
            ):
                paid_order = game_orders.mark_paid(
                    db, order, "2026120522001400001", deliver=True
                )
                self.assertEqual(paid_order.status, GameOrderStatus.PAID.value)
                self.assertEqual(paid_order.payment_reference, "2026120522001400001")
                self.assertIsNotNone(paid_order.paid_at)
                self.assertEqual(paid_order.error, game_orders._DELIVERY_DISABLED_ERROR)

                self.assertEqual(game_orders.retry_paid_orders_once(), 0)

                with self.assertRaises(SteamServiceError) as ctx:
                    game_orders.retry_delivery(db, user.id, paid_order.id)
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "game_delivery_disabled")

    def test_award_delivery_disabled_confirms_payment_without_sending_awards(self) -> None:
        now = datetime.now(timezone.utc)
        with self.SessionLocal() as db:
            user = self._seed_user_and_binding(db)
            order = AwardOrder(
                user_id=user.id,
                provider_steam_id="76561198000000001",
                provider_nickname="Provider-1",
                target_steam_id="76561198000000002",
                target_personaname="Buyer",
                currency="CNY",
                price_cents=100,
                list_price_cents=100,
                price_formatted="¥1.00",
                required_points=1000,
                status=AwardOrderStatus.PENDING_PAYMENT.value,
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(minutes=15),
            )
            db.add(order)
            db.flush()
            db.add(
                AwardOrderItem(
                    order_id=order.id,
                    reactionid="1",
                    title="Take My Points",
                    points_cost=1000,
                    status=AwardOrderItemStatus.PENDING.value,
                )
            )
            db.commit()
            db.refresh(order)

            with (
                patch.object(config, "STEAM_AWARD_DELIVERY_ENABLED", False),
                patch.object(
                    award_orders,
                    "dispatch_delivery",
                    side_effect=AssertionError("dispatch_delivery must not be called"),
                ),
                patch.object(
                    award_orders.award_service,
                    "add_reaction",
                    side_effect=AssertionError("add_reaction must not be called"),
                ),
            ):
                paid_order = award_orders.mark_paid(db, order, "2026120522001400002")
                self.assertEqual(paid_order.status, AwardOrderStatus.PAID.value)
                self.assertEqual(paid_order.payment_reference, "2026120522001400002")
                self.assertIsNotNone(paid_order.paid_at)
                self.assertEqual(paid_order.error, award_orders._DELIVERY_DISABLED_ERROR)

                # 本地调试关闭最终交货时，后台补偿与再次下单均按预期工作。
                self.assertEqual(award_orders.recover_pending_deliveries(db), 0)
                self.assertFalse(award_orders._has_incomplete_order(db, user.id))

                with self.assertRaises(SteamServiceError) as ctx:
                    award_orders.retry_delivery(db, user.id, paid_order.id)
                self.assertEqual(ctx.exception.status_code, 409)
                self.assertEqual(ctx.exception.code, "award_delivery_disabled")

            # 沙箱模式下即使打开交付开关，默认仍受安全护栏阻止真实交付。
            with (
                patch.object(config, "STEAM_AWARD_DELIVERY_ENABLED", True),
                patch.object(config, "ALIPAY_IS_SANDBOX", True),
                patch.object(config, "STEAM_ALLOW_SANDBOX_REAL_DELIVERY", False),
            ):
                if award_orders.alipay_service.is_alipay_enabled():
                    self.assertFalse(award_orders.is_delivery_enabled())

            # 切换至非沙箱并开启交付开关后，该笔已支付未交货订单重新被识别为未完成订单。
            with (
                patch.object(config, "STEAM_AWARD_DELIVERY_ENABLED", True),
                patch.object(config, "ALIPAY_IS_SANDBOX", False),
            ):
                self.assertTrue(award_orders._has_incomplete_order(db, user.id))


if __name__ == "__main__":
    unittest.main()
