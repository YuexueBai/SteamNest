"""游戏折扣定价（固定 8.1 折 + 按 0.01 向下取整）与订单拆价回归测试。"""

from __future__ import annotations

from pathlib import Path
import sys
import unittest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.games import orders as game_orders
from app.domains.games import pricing as game_pricing
from app import main
from app.core.models import GameOrder
from app.routers import steam_games


class GamePricingTests(unittest.TestCase):
    def test_compute_payable_cents_floors_to_one_cent(self) -> None:
        # 100.00 * 0.81 = 81.00
        self.assertEqual(game_pricing.compute_payable_cents(10000, 8100), 8100)
        # 19.99 * 0.81 = 16.1919 -> 向下取整为 16.19（1619 分）
        self.assertEqual(game_pricing.compute_payable_cents(1999, 8100), 1619)
        # 298.00 * 0.81 = 241.38
        self.assertEqual(game_pricing.compute_payable_cents(29800, 8100), 24138)
        # 1.00 * 0.81 = 0.81
        self.assertEqual(game_pricing.compute_payable_cents(100, 8100), 81)
        # 0.02 * 0.81 = 0.0162 -> 0.01（1 分）
        self.assertEqual(game_pricing.compute_payable_cents(2, 8100), 1)
        # 0.01 * 0.81 = 0.0081 -> 保底 1 分，避免付费商品出现 0 元单
        self.assertEqual(game_pricing.compute_payable_cents(1, 8100), 1)
        # 免费商品保持 0
        self.assertEqual(game_pricing.compute_payable_cents(0, 8100), 0)

    def test_format_discount_label(self) -> None:
        self.assertEqual(game_pricing.format_discount_label(8100), "81.00%")
        self.assertEqual(game_pricing.format_discount_label(8000), "80.00%")
        self.assertEqual(game_pricing.format_discount_label(8150), "81.50%")
        self.assertEqual(game_pricing.format_discount_label(8125), "81.25%")
        self.assertEqual(game_pricing.format_discount_label(10000), "100.00%")

    def test_enrich_game_price_preserves_steam_price_and_adds_payable(self) -> None:
        raw = {
            "currency": "CNY",
            "initial_cents": 20000,
            "final_cents": 10000,
            "discount_percent": 50,
            "initial_formatted": "¥200.00",
            "final_formatted": "¥100.00",
        }
        enriched = game_pricing.enrich_game_price(raw, rate_bps=8100)
        assert enriched is not None
        self.assertNotIn("payable_cents", raw)
        self.assertEqual(enriched["final_cents"], 10000)
        self.assertEqual(enriched["payable_cents"], 8100)
        self.assertEqual(enriched["payable_formatted"], "¥81.00")
        self.assertEqual(enriched["discount_rate_bps"], 8100)

    def test_package_matching_uses_steam_price_not_discounted_payable(self) -> None:
        order = GameOrder(
            user_id=1,
            app_id=570,
            game_name="Test Game",
            recipient_steam_id="76561199000000001",
            price_cents=8100,
            steam_price_cents=10000,
            discount_rate_bps=8100,
            currency="CNY",
            reserved_cents=10000,
        )
        details = {
            "price": {"final_cents": 10000, "currency": "CNY"},
            "packages": [{"package_id": 515, "final_cents": 10000}],
        }
        self.assertEqual(game_orders._select_matching_store_package_id(details, order), 515)

    def test_legacy_order_falls_back_to_reserved_or_price_cents(self) -> None:
        legacy_with_reserved = GameOrder(
            user_id=1,
            app_id=570,
            game_name="Legacy",
            recipient_steam_id="76561199000000001",
            price_cents=10000,
            steam_price_cents=None,
            currency="CNY",
            reserved_cents=10000,
        )
        self.assertEqual(game_orders._order_steam_price_cents(legacy_with_reserved), 10000)

        legacy_no_reserved = GameOrder(
            user_id=1,
            app_id=570,
            game_name="Legacy2",
            recipient_steam_id="76561199000000001",
            price_cents=5000,
            steam_price_cents=None,
            currency="CNY",
            reserved_cents=0,
        )
        self.assertEqual(game_orders._order_steam_price_cents(legacy_no_reserved), 5000)

    def test_public_pricing_route_and_payload(self) -> None:
        paths = main.app.openapi()["paths"]
        self.assertIn("/steam/games/pricing", paths)
        res = steam_games.get_game_pricing()
        self.assertEqual(res.rate_bps, 8100)
        self.assertEqual(res.rate, 0.81)
        self.assertEqual(res.label, "81.00%")
        self.assertEqual(res.mode, "fixed")


if __name__ == "__main__":
    unittest.main()
