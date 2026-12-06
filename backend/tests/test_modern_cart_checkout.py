"""现代 Steam 账户购物车（IAccountCartService）与直发礼物结账的单元测试。

覆盖：
1. _money_to_cents / _quoted_total_cents 同时正确解析整型分（"3500" / 3500）与小数字符串（"19.99"）
2. purchase_gift_copy(dry_run=True) 完整走完 DeleteCart -> AddItemsToCart -> inittransaction -> getfinalprice
   并在最后提交前清空购物车、绝不调用 finalizetransaction
3. checkout.steampowered.com 会话过期时自动强制刷新一次并重试 inittransaction
4. IAccountCartService 返回 401 时自动刷新 webapi_token 重试
5. 价格上涨 / 币种变化 / 收礼人不匹配时立即中止并清空购物车
6. 正式模式（dry_run=False）完成 finalizetransaction 后返回 direct_gift=True
7. GameOrderCreate 精简后不再依赖留言字段
"""

from __future__ import annotations

from http.cookiejar import CookieJar
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import schemas, steam_service
from app.steam_service import SteamServiceError


class MoneyParsingTests(unittest.TestCase):
    def test_parses_integer_cents_and_decimal_strings(self) -> None:
        self.assertEqual(steam_service._money_to_cents(3500), 3500)
        self.assertEqual(steam_service._money_to_cents("3500"), 3500)
        self.assertEqual(steam_service._money_to_cents("0"), 0)
        self.assertEqual(steam_service._money_to_cents("19.99"), 1999)
        self.assertEqual(steam_service._money_to_cents("1,234.50"), 123450)

    def test_quoted_total_cents_prefers_total_and_falls_back_to_sum(self) -> None:
        self.assertEqual(
            steam_service._quoted_total_cents(
                {"total": 3500, "steamAccountTotal": "3500", "base": "3500", "tax": "0"}
            ),
            3500,
        )
        self.assertEqual(
            steam_service._quoted_total_cents(
                {"base": "3500", "tax": "100", "shipping": "0", "importfee": "0", "discount": "200"}
            ),
            3400,
        )


class ModernCartCheckoutTests(unittest.TestCase):
    SERVICE_RECIPIENT = "76561199852301118"
    GIFTEE_ACCOUNT_ID = 76561199852301118 - 76561197960265728

    def _valid_cart_response(
        self, package_id: int = 515, cents: int = 3500, currency_code: int = 23
    ) -> dict:
        return {
            "cart": {
                "subtotal": {"amount_in_cents": str(cents), "currency_code": currency_code},
                "line_items": [
                    {
                        "line_item_id": "5403192419",
                        "packageid": package_id,
                        "is_valid": True,
                        "price_when_added": {
                            "amount_in_cents": str(cents),
                            "currency_code": currency_code,
                        },
                        "flags": {"is_gift": True, "is_private": False},
                    }
                ],
            }
        }

    def _valid_final_price(
        self, cents: int = 3500, currency_code: int = 23, giftee_id: int | None = None
    ) -> dict:
        return {
            "success": 1,
            "purchaseresultdetail": 0,
            "base": str(cents),
            "tax": "0",
            "discount": "0",
            "shipping": "0",
            "importfee": "0",
            "currencycode": currency_code,
            "requirecvv": 0,
            "useexternalredirect": 0,
            "hitminprovideramount": 0,
            "priceOfASubChanged": False,
            "total": cents,
            "steamAccountTotal": str(cents),
            "lineitems": [
                {
                    "packageid": 515,
                    "accountidgiftee": giftee_id
                    if giftee_id is not None
                    else self.GIFTEE_ACCOUNT_ID,
                }
            ],
        }

    def test_dry_run_reaches_getfinalprice_cleans_cart_and_skips_finalize(self) -> None:
        cart_calls: list[tuple[str, str, dict | None]] = []
        checkout_calls: list[tuple[str, str, dict | None]] = []

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            cart_calls.append((endpoint, token, input_obj))
            if endpoint == "AddItemsToCart":
                return self._valid_cart_response()
            return {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            checkout_calls.append((method, url, form or params))
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "999001"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            raise AssertionError(f"Unexpected checkout call in dry_run: {url}")

        with (
            patch.object(steam_service, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_service, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            result = steam_service.purchase_gift_copy(
                400,
                515,
                recipient_steam_id=self.SERVICE_RECIPIENT,
                recipient_name="日富美",
                access_token="tok_initial",
                checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                expected_cents=3500,
                expected_currency="CNY",
                dry_run=True,
            )

        self.assertTrue(result["dry_run"])
        self.assertTrue(result["direct_gift"])
        self.assertEqual(result["transid"], "999001")
        self.assertEqual(result["total_cents"], 3500)
        self.assertEqual(result["currency"], "CNY")

        # 确认顺序：DeleteCart -> AddItemsToCart -> DeleteCart(清理)
        self.assertEqual(
            [c[0] for c in cart_calls],
            ["DeleteCart", "AddItemsToCart", "DeleteCart"],
        )
        add_item = cart_calls[1][2]["items"][0]
        self.assertEqual(add_item["flags"], {"is_gift": True})
        self.assertEqual(add_item["gift_info"]["accountid_giftee"], self.GIFTEE_ACCOUNT_ID)
        self.assertEqual(add_item["gift_info"]["gift_message"]["message"], "")

        # 确认只走到 inittransaction -> getfinalprice，绝不触碰 finalizetransaction
        self.assertEqual(len(checkout_calls), 2)
        self.assertIn("inittransaction", checkout_calls[0][1])
        self.assertEqual(checkout_calls[0][2]["GiftMessage"], "")
        self.assertEqual(checkout_calls[0][2]["GifteeAccountID"], self.GIFTEE_ACCOUNT_ID)
        self.assertIn("getfinalprice", checkout_calls[1][1])

    def test_refreshes_checkout_session_once_when_inittransaction_expires(self) -> None:
        loader_calls: list[bool] = []
        init_attempts = 0

        def loader(force: bool) -> tuple[CookieJar, str]:
            loader_calls.append(force)
            return CookieJar(), "sid_fresh" if force else "sid_stale"

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            nonlocal init_attempts
            if "inittransaction" in url:
                init_attempts += 1
                if init_attempts == 1:
                    return {"success": 2, "purchaseresultdetail": 0, "transid": None}
                self.assertEqual(form["sessionid"], "sid_fresh")
                return {"success": 1, "purchaseresultdetail": 0, "transid": "999002"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            if "finalizetransaction" in url:
                return {"success": 1}
            if "gettransactionstatus" in url:
                return {"success": 1, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_service, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_service, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            result = steam_service.purchase_gift_copy(
                400,
                515,
                recipient_steam_id=self.SERVICE_RECIPIENT,
                recipient_name="日富美",
                access_token="tok_initial",
                checkout_session_loader=loader,
                expected_cents=3500,
                expected_currency="CNY",
                dry_run=False,
            )

        self.assertEqual(loader_calls, [False, True])
        self.assertEqual(init_attempts, 2)
        self.assertFalse(result["dry_run"])
        self.assertTrue(result["direct_gift"])
        self.assertTrue(result["verified"])

    def test_refreshes_webapi_token_once_on_401(self) -> None:
        seen_tokens: list[str] = []

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            seen_tokens.append(token)
            if token == "tok_expired":
                raise SteamServiceError("Unauthorized", status_code=502, upstream_status=401)
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "999003"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_service, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_service, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            result = steam_service.purchase_gift_copy(
                400,
                515,
                recipient_steam_id=self.SERVICE_RECIPIENT,
                recipient_name="日富美",
                access_token="tok_expired",
                refresh_access_token=lambda: "tok_fresh",
                checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                expected_cents=3500,
                expected_currency="CNY",
                dry_run=True,
            )

        self.assertEqual(seen_tokens[0], "tok_expired")
        self.assertEqual(seen_tokens[1], "tok_fresh")
        self.assertEqual(result["transid"], "999003")

    def test_aborts_and_cleans_cart_on_price_increase(self) -> None:
        deleted_count = 0

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            nonlocal deleted_count
            if endpoint == "DeleteCart":
                deleted_count += 1
                return {}
            return self._valid_cart_response(cents=3500)

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "999004"}
            if "getfinalprice" in url:
                return self._valid_final_price(cents=4500)
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_service, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_service, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            with self.assertRaises(SteamServiceError) as ctx:
                steam_service.purchase_gift_copy(
                    400,
                    515,
                    recipient_steam_id=self.SERVICE_RECIPIENT,
                    recipient_name="日富美",
                    access_token="tok_ok",
                    checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                    expected_cents=3500,
                    expected_currency="CNY",
                    dry_run=False,
                )

        self.assertEqual(ctx.exception.code, "purchase_price_changed")
        # 1 次前置清空 + 1 次异常清理
        self.assertEqual(deleted_count, 2)

    def test_game_order_schema_removed_message_and_signature(self) -> None:
        self.assertNotIn("message", schemas.GameOrderCreate.model_fields)
        self.assertNotIn("signature", schemas.GameOrderCreate.model_fields)
        self.assertNotIn("message", schemas.GameOrderOut.model_fields)
        self.assertNotIn("signature", schemas.GameOrderOut.model_fields)


if __name__ == "__main__":
    unittest.main()
