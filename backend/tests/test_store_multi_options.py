"""Steam 商店单页全内容发现、URL 解析、实时试算与多购买项下单/履约单元测试。

覆盖：
1. parse_store_input 解析 /app/、/sub/、/bundle/ 链接、前缀标识与普通关键词
2. fetch_store_page_options 聚合 editions / bundles (CTS vs MPT) / dlcs，严格排除主版本 packageid 混入 DLC
3. _enrich_store_page_options 按购买项独立判定服务账号余额（本体不足但 DLC 可购）
4. purchase_gift_copy 同时支持 package_id 与 bundle_id，Bundle 正确校验 alllineitems[].accountidgiftee
5. quote_gift_item 正确识别 detail=24（missing_base_game + required_app_id + HTML 剥离）与 detail=70（recipient_already_owns），异常必清空购物车
6. create_order 支持 DLC package_id、多版本 package_id、CTS/MPT bundle_id（含 quote_id 与过期拦截）及旧版仅传 app_id 兼容
7. deliver_order 对带显式 package_id / bundle_id 的订单跳过旧 753/1 库存匹配，直接按锁定标的调用现代购物车直发
8. 同一 service_steam_id 的并发试算与自动购买受 _cart_lock_for 严格串行保护
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.cookiejar import CookieJar
from pathlib import Path
import sys
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.games import orders as game_orders
from app.core import schemas
from app.integrations.steam import store as steam_store
from app.integrations.steam import checkout as steam_checkout
from app.core.database import Base
from app.core.domain_types import GameOrderStatus, GamePurchaseStatus, WalletBalanceStatus
from app.core.models import GameOrder, ServiceFriend, SteamAccount, User
from app.domains.payments import checkout as payment_checkout
from app.routers import steam_games
from app.integrations.steam.http import SteamServiceError


class StoreInputAndOptionsTests(unittest.TestCase):
    def test_parse_store_input_urls_prefixes_and_keywords(self) -> None:
        self.assertEqual(
            steam_store.parse_store_input(
                "https://store.steampowered.com/app/2054970/Dragons_Dogma_2/"
            ),
            ("app", 2054970),
        )
        self.assertEqual(
            steam_store.parse_store_input("https://store.steampowered.com/sub/1686532/"),
            ("package", 1686532),
        )
        self.assertEqual(
            steam_store.parse_store_input(
                "https://store.steampowered.com/bundle/234/Portal_Bundle/?snr=1_5_9"
            ),
            ("bundle", 234),
        )
        self.assertEqual(steam_store.parse_store_input("app:2054970"), ("app", 2054970))
        self.assertEqual(steam_store.parse_store_input("sub/1686532"), ("package", 1686532))
        self.assertEqual(steam_store.parse_store_input("bundle 234"), ("bundle", 234))

        self.assertIsNone(steam_store.parse_store_input("Dragon's Dogma 2"))
        self.assertIsNone(steam_store.parse_store_input("2077"))
        self.assertIsNone(steam_store.parse_store_input(""))

    def test_fetch_store_page_options_groups_and_dedupes_dlc_parent_packages(self) -> None:
        def fake_browse(ids, **kwargs):
            first = ids[0]
            if "appid" in first and first["appid"] == 2054970:
                return [
                    {
                        "appid": 2054970,
                        "name": "Dragon's Dogma 2",
                        "type": 0,
                        "assets": {
                            "asset_url_format": "steam/apps/2054970/${FILENAME}",
                            "header": "header.jpg",
                        },
                        "purchase_options": [
                            {
                                "packageid": 747958,
                                "purchase_option_name": "Dragon's Dogma 2",
                                "final_price_in_cents": "34800",
                                "original_price_in_cents": "34800",
                                "formatted_final_price": "¥ 348.00",
                                "user_can_purchase_as_gift": True,
                            },
                            {
                                "packageid": 1686532,
                                "purchase_option_name": "Dragon's Dogma 2: Dark Arisen",
                                "final_price_in_cents": "39800",
                                "original_price_in_cents": "39800",
                                "formatted_final_price": "¥ 398.00",
                                "user_can_purchase_as_gift": True,
                            },
                            {
                                "bundleid": 5001,
                                "purchase_option_name": "Capcom Complete Pack",
                                "final_price_in_cents": "50000",
                                "price_before_bundle_discount": "60000",
                                "bundle_discount_pct": 17,
                                "must_purchase_as_set": False,
                                "user_can_purchase_as_gift": True,
                            },
                            {
                                "bundleid": 5002,
                                "purchase_option_name": "Special Fixed Bundle",
                                "final_price_in_cents": "42000",
                                "original_price_in_cents": "48000",
                                "must_purchase_as_set": True,
                                "user_can_purchase_as_gift": True,
                            },
                        ],
                    }
                ]
            if "bundleid" in first:
                return [
                    {
                        "id": 5001,
                        "name": "Capcom Complete Pack",
                        "included_items": {
                            "included_apps": [
                                {"appid": 2054970, "name": "Dragon's Dogma 2"},
                                {"appid": 367500, "name": "Dragon's Dogma: Dark Arisen"},
                            ]
                        },
                    },
                    {
                        "id": 5002,
                        "name": "Special Fixed Bundle",
                        "included_items": {
                            "included_apps": [
                                {"appid": 2054970, "name": "Dragon's Dogma 2"},
                            ]
                        },
                    },
                ]
            # DLC batch query
            return [
                {
                    "appid": 2593290,
                    "name": "露营套装",
                    "is_free": False,
                    # best_purchase_option 指向主游戏版本包（陷阱），应被过滤并回落到独立 DLC 包 930779。
                    "best_purchase_option": {
                        "packageid": 1686532,
                        "purchase_option_name": "Dragon's Dogma 2: Dark Arisen",
                        "final_price_in_cents": "39800",
                        "user_can_purchase_as_gift": True,
                    },
                    "purchase_options": [
                        {
                            "packageid": 1686532,
                            "purchase_option_name": "Dragon's Dogma 2: Dark Arisen",
                            "final_price_in_cents": "39800",
                            "user_can_purchase_as_gift": True,
                        },
                        {
                            "packageid": 930779,
                            "purchase_option_name": "露营套装",
                            "final_price_in_cents": "1200",
                            "original_price_in_cents": "1200",
                            "user_can_purchase_as_gift": True,
                        },
                    ],
                },
                {
                    "appid": 2593291,
                    "name": "仅含主游戏豪华包的联动项",
                    "is_free": False,
                    "purchase_options": [
                        {
                            "packageid": 1686532,
                            "purchase_option_name": "Dragon's Dogma 2: Dark Arisen",
                            "final_price_in_cents": "39800",
                            "user_can_purchase_as_gift": True,
                        }
                    ],
                },
                {
                    "appid": 2593292,
                    "name": "免费语言包",
                    "is_free": True,
                    "purchase_options": [],
                },
            ]

        fake_details = {
            "app_id": 2054970,
            "name": "Dragon's Dogma 2",
            "header_image": "https://cdn.example/header.jpg",
            "short_description": "Action RPG",
            "dlc": [2593290, 2593291, 2593292],
        }

        with (
            patch.object(steam_store, "fetch_store_browse_items", side_effect=fake_browse),
            patch.object(steam_store, "fetch_game_details", return_value=fake_details),
        ):
            page = steam_store.fetch_store_page_options(2054970)

        self.assertTrue(page["is_multi_option"])
        self.assertEqual(page["default_option_key"], "package:747958")
        self.assertEqual(len(page["groups"]["editions"]), 2)
        self.assertEqual(len(page["groups"]["bundles"]), 2)
        self.assertEqual(page["groups"]["bundles"][0]["bundle_type"], "complete_the_set")
        self.assertEqual(page["groups"]["bundles"][0]["option_kind"], "bundle_cts")
        self.assertEqual(len(page["groups"]["bundles"][0]["included_items"]), 2)
        self.assertEqual(page["groups"]["bundles"][1]["bundle_type"], "must_purchase_together")
        self.assertEqual(page["groups"]["bundles"][1]["option_kind"], "bundle_mpt")

        # 仅保留真正拥有独立 packageid 的付费 DLC，且不混入 1686532
        self.assertEqual(len(page["groups"]["dlcs"]), 1)
        dlc = page["groups"]["dlcs"][0]
        self.assertEqual(dlc["package_id"], 930779)
        self.assertEqual(dlc["target_app_id"], 2593290)
        self.assertTrue(dlc["requires_base_game"])

        # 按独立选项评估余额：钱包余额 ¥50.00 -> 本体不可购、¥12.00 DLC 可购
        low_balance = {
            "balance_status": WalletBalanceStatus.READY,
            "balance_cents": 5000,
            "available_cents": 5000,
            "balance_currency": "CNY",
        }
        enriched = steam_games._enrich_store_page_options(page, low_balance)
        self.assertFalse(enriched.groups.editions[0].purchasable)
        self.assertEqual(enriched.groups.editions[0].purchase_block_reason, "insufficient_balance")
        self.assertTrue(enriched.groups.dlcs[0].purchasable)
        self.assertIsNone(enriched.groups.dlcs[0].purchase_block_reason)


class BundleAndQuoteCartTests(unittest.TestCase):
    RECIPIENT = "76561199852301118"
    GIFTEE_ACCOUNT_ID = 76561199852301118 - 76561197960265728

    def _bundle_cart_response(self, bundle_id: int = 234, cents: int = 2625) -> dict:
        return {
            "cart": {
                "subtotal": {"amount_in_cents": str(cents), "currency_code": 23},
                "line_items": [
                    {
                        "line_item_id": "9001",
                        "type": 2,
                        "bundleid": bundle_id,
                        "is_valid": True,
                        "price_when_added": {"amount_in_cents": str(cents), "currency_code": 23},
                        "flags": {"is_gift": True},
                    }
                ],
            }
        }

    def _bundle_final_price(
        self, bundle_id: int = 234, cents: int = 2625, giftee_id: int | None = None
    ) -> dict:
        gid = giftee_id if giftee_id is not None else self.GIFTEE_ACCOUNT_ID
        return {
            "success": 1,
            "purchaseresultdetail": 0,
            "base": "3500",
            "discount": "875",
            "tax": "0",
            "currencycode": 23,
            "requirecvv": 0,
            "useexternalredirect": 0,
            "hitminprovideramount": 0,
            "priceOfASubChanged": False,
            "total": cents,
            "steamAccountTotal": str(cents),
            "lineitems": None,
            "alllineitems": [
                {
                    "parentbundleid": bundle_id,
                    "packageid": 1001,
                    "base": "3500",
                    "discount": "875",
                    "accountidgiftee": gid,
                },
                {
                    "bundleid": bundle_id,
                    "base": "3500",
                    "discount": "875",
                    "accountidgiftee": gid,
                },
            ],
        }

    def test_purchase_gift_copy_supports_bundle_alllineitems_and_dry_run_and_finalize(self) -> None:
        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            if endpoint == "AddItemsToCart":
                self.assertEqual(input_obj["items"][0]["bundleid"], 234)
                self.assertNotIn("packageid", input_obj["items"][0])
                return self._bundle_cart_response(234, 2625)
            return {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "88001"}
            if "getfinalprice" in url:
                return self._bundle_final_price(234, 2625)
            if "finalizetransaction" in url:
                return {"success": 1}
            if "gettransactionstatus" in url:
                return {"success": 1, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            # 1) dry_run 模式
            dry = steam_checkout.purchase_gift_copy(
                400,
                bundle_id=234,
                recipient_steam_id=self.RECIPIENT,
                access_token="tok",
                checkout_session_loader=lambda force: (CookieJar(), "sid"),
                expected_cents=2625,
                expected_currency="CNY",
                dry_run=True,
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["total_cents"], 2625)
            self.assertEqual(len(dry["quoted_packages"]), 1)
            self.assertEqual(dry["quoted_packages"][0]["package_id"], 1001)

            # 2) 正式模式（含 CTS 降价宽容：预期 3000，实付 2625）
            live = steam_checkout.purchase_gift_copy(
                400,
                bundle_id=234,
                recipient_steam_id=self.RECIPIENT,
                access_token="tok",
                checkout_session_loader=lambda force: (CookieJar(), "sid"),
                expected_cents=3000,
                expected_currency="CNY",
                dry_run=False,
            )
            self.assertFalse(live["dry_run"])
            self.assertTrue(live["verified"])
            self.assertEqual(live["total_cents"], 2625)

    def test_quote_gift_item_handles_detail_24_and_detail_70_and_cleans_cart(self) -> None:
        deleted = 0

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            nonlocal deleted
            if endpoint == "DeleteCart":
                deleted += 1
                return {}
            return {
                "cart": {
                    "subtotal": {"amount_in_cents": "1200", "currency_code": 23},
                    "line_items": [
                        {
                            "packageid": 930779,
                            "is_valid": True,
                            "price_when_added": {"amount_in_cents": "1200", "currency_code": 23},
                            "flags": {"is_gift": True},
                        }
                    ],
                }
            }

        # 1) detail=24（DLC 缺主游戏本体）
        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(
                steam_checkout,
                "_purchase_request_json",
                return_value={
                    "success": 2,
                    "purchaseresultdetail": 24,
                    "appcausingerror": 2054970,
                    "specificerrortext": 'Requires <a href="https://store.steampowered.com/app/2054970">DD2</a>',
                },
            ),
        ):
            with self.assertRaises(SteamServiceError) as ctx24:
                steam_checkout.quote_gift_item(
                    app_id=2054970,
                    package_id=930779,
                    recipient_steam_id=self.RECIPIENT,
                    access_token="tok",
                    checkout_session_loader=lambda force: (CookieJar(), "sid"),
                )
        self.assertEqual(ctx24.exception.code, "missing_base_game")
        self.assertEqual(ctx24.exception.status_code, 409)
        self.assertEqual(ctx24.exception.params, {"required_app_id": 2054970})
        self.assertEqual(deleted, 2)  # 前置清空 + finally 清空

        # _purchase_detail 剥离 HTML 标签
        cleaned = steam_checkout._purchase_detail(
            {"specificerrortext": 'Requires <a href="https://x">DD2</a> now'},
            "fallback",
        )
        self.assertEqual(cleaned, "Requires DD2 now")

        # 2) detail=70（已拥有），specificerrortext 为空
        deleted = 0
        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(
                steam_checkout,
                "_purchase_request_json",
                return_value={
                    "success": 2,
                    "purchaseresultdetail": 70,
                    "specificerrortext": None,
                },
            ),
        ):
            with self.assertRaises(SteamServiceError) as ctx70:
                steam_checkout.quote_gift_item(
                    app_id=2054970,
                    package_id=930779,
                    recipient_steam_id=self.RECIPIENT,
                    access_token="tok",
                    checkout_session_loader=lambda force: (CookieJar(), "sid"),
                )
        self.assertEqual(ctx70.exception.code, "recipient_already_owns")
        self.assertEqual(ctx70.exception.status_code, 409)
        self.assertEqual(deleted, 2)


class MultiOptionOrderAndDeliveryTests(unittest.TestCase):
    SERVICE_STEAM_ID = "76561198000000001"
    RECIPIENT_STEAM_ID = "76561198000000002"

    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
            future=True,
        )
        Base.metadata.create_all(self.engine)
        self.SessionFactory = sessionmaker(
            bind=self.engine, class_=Session, autoflush=False, expire_on_commit=False
        )
        self.db = self.SessionFactory()
        now = datetime.now(timezone.utc)
        user = User(
            id=1,
            username="alice",
            email="alice@example.com",
            password_hash="hash",
        )
        binding = SteamAccount(
            user_id=1,
            steam_id=self.RECIPIENT_STEAM_ID,
            bound_at=now,
        )
        friend = ServiceFriend(
            service_steam_id=self.SERVICE_STEAM_ID,
            friend_steam_id=self.RECIPIENT_STEAM_ID,
            personaname="Alice",
            synced_at=now,
        )
        self.db.add_all([user, binding, friend])
        self.db.commit()

        self.fake_account = SimpleNamespace(steam_id=self.SERVICE_STEAM_ID)
        game_orders._clear_quote_memory_for_tests()
        game_orders._last_purchase_at.clear()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        game_orders._clear_quote_memory_for_tests()
        game_orders._last_purchase_at.clear()

    def _ready_balance(self, cents: int = 50000) -> dict:
        return {
            "balance_status": WalletBalanceStatus.READY,
            "balance_cents": cents,
            "balance_currency": "CNY",
            "balance_formatted": f"¥{cents / 100:.2f}",
        }

    def test_create_order_dlc_edition_bundle_quote_and_legacy_compat(self) -> None:
        with (
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(game_orders.service_accounts, "cached_wallet_balance", return_value=self._ready_balance(50000)),
            patch.object(game_orders.service_accounts, "store_webapi_token", return_value="tok"),
            patch.object(game_orders.service_accounts, "cookie_jar", return_value=CookieJar()),
        ):
            # 1) CTS Bundle 先试算拿 quote_id，再带 quote_id 下单
            with patch.object(
                steam_checkout,
                "quote_gift_item",
                return_value={
                    "item_type": "bundle",
                    "package_id": None,
                    "bundle_id": 234,
                    "total_cents": 2625,
                    "base_cents": 3500,
                    "discount_cents": 875,
                    "currency": "CNY",
                    "formatted_total": "¥ 26.25",
                    "quoted_packages": [{"package_id": 1001, "base_cents": 3500, "discount_cents": 875, "final_cents": 2625}],
                    "cart_subtotal_cents": 2625,
                },
            ):
                quoted = game_orders.quote_gift_option(
                    self.db,
                    1,
                    item_type="bundle",
                    bundle_id=234,
                    app_id=400,
                    option_name="Portal Bundle",
                    list_price_cents=5250,
                    service_steam_id=self.SERVICE_STEAM_ID,
                )
            self.assertTrue(quoted["giftable"])
            self.assertEqual(quoted["deducted_cents"], 2625)
            self.assertIsNotNone(quoted["quote_id"])

            bundle_order = game_orders.create_order(
                self.db,
                1,
                app_id=400,
                service_steam_id=self.SERVICE_STEAM_ID,
                item_type="bundle",
                bundle_id=234,
                option_name="Portal Bundle",
                quote_id=quoted["quote_id"],
            )
            self.assertEqual(bundle_order.item_type, "bundle")
            self.assertEqual(bundle_order.bundle_id, 234)
            self.assertIsNone(bundle_order.package_id)
            self.assertEqual(bundle_order.option_name, "Portal Bundle")
            self.assertEqual(bundle_order.steam_price_cents, 2625)
            self.assertIn("Portal Bundle", payment_checkout._order_subject("game", bundle_order))

            # 2) 无效/过期 quote_id 抛 409 quote_expired
            with self.assertRaises(SteamServiceError) as expired_ctx:
                game_orders.create_order(
                    self.db,
                    1,
                    app_id=400,
                    service_steam_id=self.SERVICE_STEAM_ID,
                    item_type="bundle",
                    bundle_id=234,
                    quote_id="nonexistent_quote",
                )
            self.assertEqual(expired_ctx.exception.code, "quote_expired")

            # 3) DLC package_id 下单（不走 type != "game" 拦截）
            with (
                patch.object(
                    steam_store,
                    "fetch_store_browse_items",
                    return_value=[
                        {
                            "name": "露营套装",
                            "is_free": False,
                            "best_purchase_option": {
                                "packageid": 930779,
                                "purchase_option_name": "露营套装",
                                "final_price_in_cents": "1200",
                                "user_can_purchase_as_gift": True,
                            },
                            "included_items": {"included_apps": [{"appid": 2593290, "name": "露营套装"}]},
                        }
                    ],
                ),
                patch.object(
                    steam_checkout,
                    "quote_gift_item",
                    return_value={
                        "item_type": "package",
                        "package_id": 930779,
                        "bundle_id": None,
                        "total_cents": 1200,
                        "base_cents": 1200,
                        "discount_cents": 0,
                        "currency": "CNY",
                        "formatted_total": "¥ 12.00",
                        "quoted_packages": [{"package_id": 930779, "base_cents": 1200, "discount_cents": 0, "final_cents": 1200}],
                        "cart_subtotal_cents": 1200,
                    },
                ),
            ):
                dlc_order = game_orders.create_order(
                    self.db,
                    1,
                    app_id=2054970,
                    service_steam_id=self.SERVICE_STEAM_ID,
                    item_type="package",
                    package_id=930779,
                    target_app_id=2593290,
                    option_name="露营套装",
                )
            self.assertEqual(dlc_order.item_type, "package")
            self.assertEqual(dlc_order.package_id, 930779)
            self.assertEqual(dlc_order.target_app_id, 2593290)
            self.assertEqual(dlc_order.game_name, "露营套装")

            # 4) 兼容旧版仅传 app_id
            with patch.object(
                steam_store,
                "fetch_game_details",
                return_value={
                    "app_id": 400,
                    "name": "Portal",
                    "type": "game",
                    "is_free": False,
                    "price": {"currency": "CNY", "initial_cents": 3500, "final_cents": 3500},
                    "packages": [{"package_id": 515, "final_cents": 3500, "currency": "CNY"}],
                },
            ):
                legacy_order = game_orders.create_order(
                    self.db, 1, 400, self.SERVICE_STEAM_ID
                )
            self.assertEqual(legacy_order.app_id, 400)
            self.assertEqual(legacy_order.package_id, 515)
            self.assertEqual(legacy_order.option_name, "Portal")

    def test_deliver_order_uses_direct_gift_purchase_for_explicit_package(self) -> None:
        now = datetime.now(timezone.utc)
        order = GameOrder(
            user_id=1,
            app_id=2054970,
            game_name="Dragon's Dogma 2: Dark Arisen",
            item_type="package",
            package_id=1686532,
            bundle_id=None,
            target_app_id=2054970,
            option_name="Dragon's Dogma 2: Dark Arisen",
            recipient_steam_id=self.RECIPIENT_STEAM_ID,
            service_steam_id=self.SERVICE_STEAM_ID,
            price_cents=32238,
            steam_price_cents=39800,
            currency="CNY",
            reserved_cents=39800,
            reserved_currency="CNY",
            status=GameOrderStatus.PAID.value,
            purchase_status=GamePurchaseStatus.NONE.value,
            created_at=now,
            updated_at=now,
            paid_at=now,
        )
        self.db.add(order)
        self.db.commit()

        captured: dict[str, object] = {}

        def fake_purchase(app_id, package_id=None, *, bundle_id=None, **kwargs):
            captured["app_id"] = app_id
            captured["package_id"] = package_id
            captured["bundle_id"] = bundle_id
            return {
                "transid": "tx_explicit_1",
                "total_cents": 39800,
                "currency": "CNY",
                "verified": True,
                "dry_run": False,
                "direct_gift": True,
            }

        with (
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE", True),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", False),
            patch.object(game_orders, "is_delivery_enabled", return_value=True),
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(game_orders.service_accounts, "store_webapi_token", return_value="tok"),
            patch.object(game_orders.service_accounts, "cookie_jar", return_value=CookieJar()),
            patch.object(steam_checkout, "purchase_gift_copy", side_effect=fake_purchase),
        ):
            delivered = game_orders.deliver_order(self.db, order)

        self.assertEqual(delivered.status, GameOrderStatus.GIFTED.value)
        self.assertEqual(captured["package_id"], 1686532)
        self.assertIsNone(captured["bundle_id"])

    def test_cart_lock_serializes_concurrent_quote_and_auto_purchase(self) -> None:
        in_flight = 0
        max_concurrent = 0
        guard = threading.Lock()
        entered_first = threading.Event()

        def track_enter() -> None:
            nonlocal in_flight, max_concurrent
            with guard:
                in_flight += 1
                max_concurrent = max(max_concurrent, in_flight)
            entered_first.set()
            time.sleep(0.08)

        def track_exit() -> None:
            nonlocal in_flight
            with guard:
                in_flight -= 1

        def slow_quote(**kwargs):
            track_enter()
            try:
                return {
                    "item_type": "bundle",
                    "package_id": None,
                    "bundle_id": 234,
                    "total_cents": 2625,
                    "base_cents": 3500,
                    "discount_cents": 875,
                    "currency": "CNY",
                    "formatted_total": "¥ 26.25",
                    "quoted_packages": [],
                    "cart_subtotal_cents": 2625,
                }
            finally:
                track_exit()

        def slow_purchase(*args, **kwargs):
            track_enter()
            try:
                return {
                    "transid": "tx_lock_1",
                    "total_cents": 1200,
                    "currency": "CNY",
                    "verified": True,
                    "dry_run": False,
                    "direct_gift": True,
                }
            finally:
                track_exit()

        now = datetime.now(timezone.utc)
        order = GameOrder(
            user_id=1,
            app_id=2054970,
            game_name="露营套装",
            item_type="package",
            package_id=930779,
            option_name="露营套装",
            recipient_steam_id=self.RECIPIENT_STEAM_ID,
            service_steam_id=self.SERVICE_STEAM_ID,
            price_cents=972,
            steam_price_cents=1200,
            currency="CNY",
            reserved_cents=1200,
            reserved_currency="CNY",
            status=GameOrderStatus.PAID.value,
            purchase_status=GamePurchaseStatus.NONE.value,
            created_at=now,
            updated_at=now,
            paid_at=now,
        )
        self.db.add(order)
        self.db.commit()
        order_id = order.id

        errors: list[BaseException] = []

        def run_quote_thread() -> None:
            db_local = self.SessionFactory()
            try:
                game_orders.quote_gift_option(
                    db_local,
                    1,
                    item_type="bundle",
                    bundle_id=234,
                    service_steam_id=self.SERVICE_STEAM_ID,
                    refresh=True,
                )
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                db_local.close()

        def run_deliver_thread() -> None:
            entered_first.wait(timeout=2.0)
            db_local = self.SessionFactory()
            try:
                ord_local = db_local.get(GameOrder, order_id)
                assert ord_local is not None
                game_orders.deliver_order(db_local, ord_local)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                db_local.close()

        with (
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE", True),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", False),
            patch.object(game_orders, "is_delivery_enabled", return_value=True),
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(game_orders.service_accounts, "cached_wallet_balance", return_value=self._ready_balance(50000)),
            patch.object(game_orders.service_accounts, "store_webapi_token", return_value="tok"),
            patch.object(game_orders.service_accounts, "cookie_jar", return_value=CookieJar()),
            patch.object(steam_checkout, "quote_gift_item", side_effect=slow_quote),
            patch.object(steam_checkout, "purchase_gift_copy", side_effect=slow_purchase),
        ):
            t1 = threading.Thread(target=run_quote_thread)
            t2 = threading.Thread(target=run_deliver_thread)
            t1.start()
            t2.start()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(max_concurrent, 1)

    def test_new_routes_registered_and_legacy_order_out_compatible(self) -> None:
        from app import main

        paths = main.app.openapi()["paths"]
        self.assertIn("get", paths.get("/steam/games/{app_id}/options", {}))
        self.assertIn("post", paths.get("/steam/games/resolve", {}))
        self.assertIn("post", paths.get("/steam/games/quote", {}))

        now = datetime.now(timezone.utc)
        legacy = GameOrder(
            user_id=1,
            app_id=400,
            game_name="Portal",
            recipient_steam_id=self.RECIPIENT_STEAM_ID,
            service_steam_id=self.SERVICE_STEAM_ID,
            price_cents=2835,
            currency="CNY",
            status=GameOrderStatus.GIFTED.value,
            purchase_status=GamePurchaseStatus.PURCHASED.value,
            created_at=now,
            updated_at=now,
        )
        self.db.add(legacy)
        self.db.commit()
        self.db.refresh(legacy)
        out = schemas.GameOrderOut.model_validate(legacy)
        self.assertEqual(out.item_type, "package")
        self.assertIsNone(out.package_id)
        self.assertIsNone(out.bundle_id)
        self.assertIsNone(out.option_name)
        self.assertIn("Portal", payment_checkout._order_subject("game", legacy))


if __name__ == "__main__":
    unittest.main()
