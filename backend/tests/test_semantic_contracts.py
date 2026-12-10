"""后端语义化重构后的契约与回归单元测试。

覆盖：
1. 路由拆分与重命名后，所有公开与管理 HTTP 端点路径与方法保持 100% 兼容
2. 领域枚举（StrEnum）与 Pydantic Schema 契约（含 AwardOrderOut 支持 delivering 状态）
3. service_accounts 权威归属与 award_service / award_orders 兼容别名一致性
4. domain_types 公共校验工具行为
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import unittest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.awards import orders as award_orders
from app.integrations.steam import awards as award_service
from app.core import domain_types
from app import main
from app.infra import maintenance
from app.integrations.steam import accounts as service_accounts
from app.core.domain_types import (
    AwardOrderItemStatus,
    AwardOrderStatus,
    GameOrderStatus,
    GamePurchaseStatus,
    WalletBalanceStatus,
    extract_steam_id_from_login_secure,
    is_valid_steam_id64,
    parse_optional_int,
    unknown_wallet_balance,
)
from app.core.schemas import AwardOrderOut, GameOrderOut


class SemanticContractTests(unittest.TestCase):
    def test_all_expected_api_routes_registered(self) -> None:
        openapi_paths = main.app.openapi()["paths"]
        registered: set[tuple[str, str]] = set()
        for path, operations in openapi_paths.items():
            for method in operations:
                upper = method.upper()
                if upper in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                    registered.add((upper, path))

        expected = {
            ("GET", "/health"),
            ("GET", "/features"),
            ("GET", "/system/status"),
            ("GET", "/system/metrics"),
            ("GET", "/auth/config"),
            ("POST", "/auth/register/email-code"),
            ("POST", "/auth/register"),
            ("POST", "/auth/login"),
            ("POST", "/auth/logout"),
            ("GET", "/auth/me"),
            ("GET", "/steam/binding"),
            ("GET", "/steam/binding/preview"),
            ("POST", "/steam/binding"),
            ("DELETE", "/steam/binding"),
            ("GET", "/steam/friend-requests"),
            ("POST", "/steam/friend-requests"),
            ("DELETE", "/steam/friend-requests"),
            ("GET", "/steam/gift-eligibility"),
            ("GET", "/steam/gift-providers"),
            ("GET", "/steam/games/featured"),
            ("GET", "/steam/games"),
            ("GET", "/steam/games/{app_id}"),
            ("GET", "/steam/orders"),
            ("POST", "/steam/orders"),
            ("POST", "/steam/orders/payment-callback"),
            ("POST", "/steam/orders/{order_id}/gift"),
            ("POST", "/steam/orders/{order_id}/cancel"),
            ("GET", "/steam/awards/catalog"),
            ("GET", "/steam/awards/offer"),
            ("GET", "/steam/awards/orders"),
            ("GET", "/steam/awards/orders/{order_id}"),
            ("POST", "/steam/awards/orders"),
            ("POST", "/steam/awards/orders/payment-callback"),
            ("POST", "/steam/awards/orders/{order_id}/retry"),
            ("POST", "/steam/awards/orders/{order_id}/cancel"),
            ("GET", "/payments/config"),
            ("POST", "/payments/alipay/checkout"),
            ("POST", "/payments/alipay/orders/{order_type}/{order_id}/sync"),
            ("GET", "/payments/alipay/return"),
            ("POST", "/payments/alipay/notify"),
            ("GET", "/admin/awards/pricing"),
            ("PUT", "/admin/awards/pricing"),
            ("POST", "/admin/login"),
            ("POST", "/admin/logout"),
            ("GET", "/admin/me"),
            ("GET", "/admin/features"),
            ("PATCH", "/admin/features/{key}"),
            ("GET", "/admin/events"),
            ("GET", "/admin/mail/status"),
        }

        missing = expected - registered
        self.assertEqual(missing, set(), f"Missing expected routes: {sorted(missing)}")
        self.assertNotIn(("POST", "/steam/orders/{order_id}/pay"), registered)
        self.assertNotIn(("POST", "/steam/awards/orders/{order_id}/pay"), registered)
        self.assertEqual(main.app.title, "SteamNest Backend API")

    def test_award_order_schema_accepts_delivering_status(self) -> None:
        now = datetime.now(timezone.utc)
        order = AwardOrderOut(
            id=1,
            provider_steam_id="76561198000000001",
            target_steam_id="76561198000000002",
            currency="CNY",
            price_cents=0,
            list_price_cents=300,
            required_points=3000,
            status=AwardOrderStatus.DELIVERING,
            created_at=now,
            updated_at=now,
            items=[],
        )
        self.assertEqual(order.status, "delivering")
        self.assertEqual(order.model_dump(mode="json")["status"], "delivering")

    def test_game_order_schema_validates_purchase_status_enum(self) -> None:
        now = datetime.now(timezone.utc)
        order = GameOrderOut(
            id=1,
            app_id=570,
            game_name="Dota 2",
            recipient_steam_id="76561198000000002",
            price_cents=1000,
            currency="CNY",
            status=GameOrderStatus.PAID,
            purchase_status=GamePurchaseStatus.UNCONFIRMED,
            created_at=now,
            updated_at=now,
        )
        self.assertEqual(order.status, "paid")
        self.assertEqual(order.purchase_status, "unconfirmed")

    def test_service_account_ownership(self) -> None:
        self.assertIs(
            award_orders.resolve_service_profile,
            service_accounts.resolve_service_profile,
        )
        self.assertTrue(callable(maintenance.run_steam_maintenance_once))
        self.assertTrue(callable(maintenance.steam_maintenance_loop))
        self.assertTrue(callable(maintenance.game_order_retry_loop))

    def test_domain_helper_primitives(self) -> None:
        self.assertTrue(is_valid_steam_id64("76561198000000001"))
        self.assertFalse(is_valid_steam_id64("12345"))
        self.assertFalse(is_valid_steam_id64(None))

        self.assertEqual(
            extract_steam_id_from_login_secure("76561198000000001||jwt.token.sig"),
            "76561198000000001",
        )
        self.assertIsNone(extract_steam_id_from_login_secure("invalid||jwt"))

        self.assertEqual(parse_optional_int("42"), 42)
        self.assertIsNone(parse_optional_int(True))
        self.assertIsNone(parse_optional_int("abc"))

        unknown = unknown_wallet_balance("test error")
        self.assertEqual(unknown["balance_status"], WalletBalanceStatus.UNKNOWN)
        self.assertEqual(unknown["balance_error"], "test error")
        self.assertEqual(AwardOrderItemStatus.SENT, "sent")
        self.assertIn("FeatureKey", domain_types.__all__)


if __name__ == "__main__":
    unittest.main()
