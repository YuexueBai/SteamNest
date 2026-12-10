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

from datetime import datetime, timezone
from http.cookiejar import CookieJar
import json
import sys
import tempfile
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.cli import game_cli
from app.domains.games import orders as game_orders
from app.core import schemas
from app.integrations.steam import http as steam_http
from app.integrations.steam import billing as steam_billing
from app.integrations.steam import checkout as steam_checkout
from app.core.database import Base
from app.core.domain_types import GameOrderStatus, GamePurchaseStatus
from app.core.models import GameOrder, PaymentAuditLog, ServiceFriend, SteamAccount, User
from app.integrations.steam.checkout import (
    SteamPurchaseNotCharged,
    SteamPurchaseUnconfirmed,
)
from app.integrations.steam.http import SteamServiceError


class MoneyParsingTests(unittest.TestCase):
    def test_parses_integer_cents_and_decimal_strings(self) -> None:
        self.assertEqual(steam_checkout._money_to_cents(3500), 3500)
        self.assertEqual(steam_checkout._money_to_cents("3500"), 3500)
        self.assertEqual(steam_checkout._money_to_cents("0"), 0)
        self.assertEqual(steam_checkout._money_to_cents("19.99"), 1999)
        self.assertEqual(steam_checkout._money_to_cents("1,234.50"), 123450)

    def test_quoted_total_cents_prefers_total_and_falls_back_to_sum(self) -> None:
        self.assertEqual(
            steam_checkout._quoted_total_cents(
                {"total": 3500, "steamAccountTotal": "3500", "base": "3500", "tax": "0"}
            ),
            3500,
        )
        self.assertEqual(
            steam_checkout._quoted_total_cents(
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
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            result = steam_checkout.purchase_gift_copy(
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
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            result = steam_checkout.purchase_gift_copy(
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
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            result = steam_checkout.purchase_gift_copy(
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
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            with self.assertRaises(SteamServiceError) as ctx:
                steam_checkout.purchase_gift_copy(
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

    def test_finalize_success_2_recovers_when_checkout_status_confirms_completed(self) -> None:
        seen_urls: list[str] = []
        pre_transids: list[tuple[str, int | None, str | None]] = []
        audit_events: list[dict[str, object]] = []

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            seen_urls.append(url)
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "392538996820904413"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            if "finalizetransaction" in url:
                # 复现 INC-2026-12-09-01 现场：已处理交易返回 success=2, purchaseresultdetail=0
                return {"success": 2, "purchaseresultdetail": 0}
            if "gettransactionstatus" in url:
                self.assertIn("checkout.steampowered.com/checkout/gettransactionstatus", url)
                return {"success": 1, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
            patch.object(
                steam_billing,
                "lookup_transaction_in_account_history",
                return_value={"state": "unavailable", "transid": "392538996820904413", "error": "network"},
            ),
        ):
            result = steam_checkout.purchase_gift_copy(
                2939790,
                515,
                recipient_steam_id=self.SERVICE_RECIPIENT,
                recipient_name="salmon",
                access_token="tok_ok",
                checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                expected_cents=3500,
                expected_currency="CNY",
                dry_run=False,
                on_transid_created=lambda tid, cents, cur: pre_transids.append((tid, cents, cur)),
                on_finalize_audit=lambda rec: audit_events.append(rec),
            )

        self.assertEqual(result["transid"], "392538996820904413")
        self.assertTrue(result["verified"])
        self.assertTrue(result["confirmed_via_status"])
        self.assertEqual(pre_transids, [("392538996820904413", 3500, "CNY")])
        self.assertEqual(len(audit_events), 1)
        self.assertEqual(audit_events[0]["outcome"], "confirmed_via_status")
        self.assertEqual(audit_events[0]["finalize_payload"], {"success": 2, "purchaseresultdetail": 0})
        self.assertTrue(any("checkout/gettransactionstatus" in u for u in seen_urls))

    def test_finalize_success_2_confirmed_authoritatively_by_steam_account_billing_history(self) -> None:
        """核心场景：无论 finalize 返回 success=2 还是超时，只要 Steam 账户账单确认已扣款即判成交。"""

        sample_history_html = """
        <table class="wallet_history_table">
        <tr class="wallet_table_row wallet_table_row_amt_change"
            onclick="location.href='https://help.steampowered.com/en/wizard/HelpWithTransaction?transid=392538996820925397'">
            <td class="wht_date">9 Dec, 2026</td>
            <td class="wht_items "">
                <div style="clear: both">Mortal Shell II: Devout Edition</div>
                <div class="wth_payment">
                    <div>Gift sent to <a href="https://steamcommunity.com/profiles/76561199852301118/">salmon</a></div>
                </div>
            </td>
            <td class="wht_type ">
                <div>Gift Purchase</div>
                <div class="wth_payment">Wallet</div>
            </td>
            <td class="wht_total ">¥ 228.00</td>
            <td class="wht_wallet_change wallet_column">-¥ 228.00</td>
            <td class="wht_wallet_balance wallet_column">¥ 1,308.18</td>
        </tr>
        </table>
        """

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response(cents=22800) if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "392538996820925397"}
            if "getfinalprice" in url:
                return self._valid_final_price(cents=22800)
            if "finalizetransaction" in url:
                return {"success": 2, "purchaseresultdetail": 0}
            raise AssertionError(f"Should not need fallback status query when billing confirms: {url}")

        audit_events: list[dict[str, object]] = []
        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
            patch.object(
                steam_http,
                "request_text_get_with_jar",
                return_value=(sample_history_html, "https://store.steampowered.com/account/history/?l=english"),
            ),
        ):
            result = steam_checkout.purchase_gift_copy(
                2939790,
                515,
                recipient_steam_id=self.SERVICE_RECIPIENT,
                recipient_name="salmon",
                access_token="tok_ok",
                checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                cookie_jar=CookieJar(),
                expected_cents=22800,
                expected_currency="CNY",
                dry_run=False,
                on_finalize_audit=lambda rec: audit_events.append(rec),
            )

        self.assertTrue(result["verified"])
        self.assertEqual(result["verification_source"], "account_history")
        self.assertEqual(result["billing_state"], "charged")
        self.assertEqual(result["total_cents"], 22800)
        self.assertEqual(audit_events[0]["outcome"], "confirmed_via_billing")

    def test_finalize_non_1_with_billing_not_found_raises_not_charged_after_double_check(self) -> None:
        """finalize 返回非 1 且两次读取有效 Steam 账单均无该 transid -> 确认未扣款。"""

        other_history_html = """
        <table class="wallet_history_table">
        <tr class="wallet_table_row wallet_table_row_amt_change"
            onclick="location.href='https://help.steampowered.com/en/wizard/HelpWithTransaction?transid=111111111111111111'">
            <td class="wht_date">9 Dec, 2026</td>
            <td class="wht_items "><div>Other Game</div></td>
            <td class="wht_type "><div>Gift Purchase</div><div class="wth_payment">Wallet</div></td>
            <td class="wht_total ">¥ 15.00</td>
            <td class="wht_wallet_change wallet_column">-¥ 15.00</td>
            <td class="wht_wallet_balance wallet_column">¥ 1,000.00</td>
        </tr>
        </table>
        """
        history_fetches = 0

        def fake_get_history(url, jar, **kwargs):
            nonlocal history_fetches
            history_fetches += 1
            return other_history_html, url

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "999999999999999999"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            if "finalizetransaction" in url:
                return {"success": 2, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
            patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get_history),
            patch.object(steam_checkout.time, "sleep"),
        ):
            with self.assertRaises(SteamPurchaseNotCharged) as ctx:
                steam_checkout.purchase_gift_copy(
                    2939790,
                    515,
                    recipient_steam_id=self.SERVICE_RECIPIENT,
                    recipient_name="salmon",
                    access_token="tok_ok",
                    checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                    cookie_jar=CookieJar(),
                    expected_cents=3500,
                    expected_currency="CNY",
                    dry_run=False,
                )

        # 初查 + 延迟复查共 2 次，避免账单延迟误判
        self.assertEqual(history_fetches, 2)
        self.assertEqual(ctx.exception.code, "purchase_not_charged")
        self.assertEqual(ctx.exception.transid, "999999999999999999")

    def test_finalize_success_1_contradicted_by_billing_not_found_raises_unconfirmed(self) -> None:
        """避免死规则：即使 finalize 返回 success=1，但有效账单复查均查无记录时也不盲信成功。"""

        empty_valid_history = '<table class="wallet_history_table"><tbody></tbody></table>'

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "777777777777777777"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            if "finalizetransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
            patch.object(
                steam_http,
                "request_text_get_with_jar",
                return_value=(empty_valid_history, "https://store.steampowered.com/account/history/?l=english"),
            ),
            patch.object(steam_checkout.time, "sleep"),
        ):
            with self.assertRaises(SteamPurchaseUnconfirmed) as ctx:
                steam_checkout.purchase_gift_copy(
                    2939790,
                    515,
                    recipient_steam_id=self.SERVICE_RECIPIENT,
                    recipient_name="salmon",
                    access_token="tok_ok",
                    checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                    cookie_jar=CookieJar(),
                    expected_cents=3500,
                    expected_currency="CNY",
                    dry_run=False,
                )

        self.assertEqual(ctx.exception.transid, "777777777777777777")
        self.assertIn("billing_state=not_found", ctx.exception.detail)

    def test_parse_account_purchase_history_handles_gift_refund_and_failed_rows(self) -> None:
        html = """
        <table class="wallet_history_table">
        <tr class="wallet_table_row wallet_table_row_amt_change"
            onclick="location.href='https://help.steampowered.com/en/wizard/HelpWithTransaction?transid=392538996820925199'">
            <td class="wht_date">9 Dec, 2026</td>
            <td class="wht_items "">
                <div style="clear: both">Mortal Shell II</div>
                <div class="wth_item_refunded">Refund</div>
            </td>
            <td class="wht_type "><div>Refund</div><div class="wth_payment">Wallet Credit</div></td>
            <td class="wht_total ">¥ 228.00</td>
            <td class="wht_wallet_change wallet_column">+¥ 228.00</td>
            <td class="wht_wallet_balance wallet_column">¥ 1,764.18</td>
        </tr>
        <tr class="wallet_table_row wallet_table_row_amt_change"
            onclick="location.href='https://help.steampowered.com/en/wizard/HelpWithTransaction?transid=392538996820925199'">
            <td class="wht_date">9 Dec, 2026</td>
            <td class="wht_items wht_item_refunded"">
                <div style="clear: both">Mortal Shell II</div>
                <div class="wth_payment"><div>Gift sent to <a href="https://steamcommunity.com/profiles/76561199440894905/">salmon</a></div></div>
            </td>
            <td class="wht_type wht_refunded"><div>Gift Purchase</div><div class="wth_payment">Wallet</div></td>
            <td class="wht_total wht_refunded">¥ 228.00</td>
            <td class="wht_wallet_change wallet_column">-¥ 228.00</td>
            <td class="wht_wallet_balance wallet_column">¥ 1,536.18</td>
        </tr>
        <tr class="wallet_table_row wallet_table_row_amt_change"
            onclick="location.href='https://help.steampowered.com/en/wizard/HelpWithTransaction?transid=392538996820925397'">
            <td class="wht_date">9 Dec, 2026</td>
            <td class="wht_items "">
                <div style="clear: both">Mortal Shell II</div>
                <div class="wth_payment"><div>Gift sent to <a href="https://steamcommunity.com/profiles/76561199440894905/">salmon</a></div></div>
            </td>
            <td class="wht_type "><div>Gift Purchase</div><div class="wth_payment">Wallet</div></td>
            <td class="wht_total ">¥ 228.00</td>
            <td class="wht_wallet_change wallet_column">-¥ 228.00</td>
            <td class="wht_wallet_balance wallet_column">¥ 1,308.18</td>
        </tr>
        <tr class="wallet_table_row"
            onclick="location.href='https://help.steampowered.com/en/wizard/HelpWithTransaction?transid=392538996820999999'">
            <td class="wht_date">9 Dec, 2026</td>
            <td class="wht_items "><div>Some Game</div></td>
            <td class="wht_type "><div>Gift Purchase</div><div class="wth_status">Failed</div></td>
            <td class="wht_total ">¥ 15.00</td>
            <td class="wht_wallet_change wallet_column"></td>
            <td class="wht_wallet_balance wallet_column"></td>
        </tr>
        </table>
        """
        entries, table_found = steam_billing.parse_account_purchase_history(html)
        self.assertTrue(table_found)
        self.assertEqual(len(entries), 4)

        with patch.object(
            steam_http,
            "request_text_get_with_jar",
            return_value=(html, "https://store.steampowered.com/account/history/?l=english"),
        ):
            refunded = steam_billing.lookup_transaction_in_account_history(
                "392538996820925199", cookie_jar=CookieJar()
            )
            charged = steam_billing.lookup_transaction_in_account_history(
                "392538996820925397", cookie_jar=CookieJar()
            )
            failed = steam_billing.lookup_transaction_in_account_history(
                "392538996820999999", cookie_jar=CookieJar()
            )
            missing = steam_billing.lookup_transaction_in_account_history(
                "392538996820000000", cookie_jar=CookieJar()
            )

        self.assertEqual(refunded["state"], "refunded")
        self.assertEqual(charged["state"], "charged")
        self.assertEqual(charged["entry"]["recipient_steam_id"], "76561199440894905")
        self.assertEqual(charged["entry"]["wallet_change_cents"], -22800)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(missing["state"], "not_found")

    def test_finalize_success_2_without_status_confirmation_raises_unconfirmed_not_failed(self) -> None:
        audit_events: list[dict[str, object]] = []

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "tx_unconfirmed_2"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            if "finalizetransaction" in url:
                return {"success": 2, "purchaseresultdetail": 0}
            if "gettransactionstatus" in url:
                raise SteamServiceError("Steam returned HTTP 403", status_code=502, upstream_status=403)
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            with self.assertRaises(SteamPurchaseUnconfirmed) as ctx:
                steam_checkout.purchase_gift_copy(
                    2939790,
                    515,
                    recipient_steam_id=self.SERVICE_RECIPIENT,
                    recipient_name="salmon",
                    access_token="tok_ok",
                    checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                    expected_cents=3500,
                    expected_currency="CNY",
                    dry_run=False,
                    on_finalize_audit=lambda rec: audit_events.append(rec),
                )

        # 绝不能再落入 purchase_finalize_failed 触发重复扣款！
        self.assertEqual(ctx.exception.code, "purchase_unconfirmed")
        self.assertEqual(ctx.exception.transid, "tx_unconfirmed_2")
        self.assertEqual(ctx.exception.finalize_payload, {"success": 2, "purchaseresultdetail": 0})
        self.assertEqual(len(audit_events), 1)
        self.assertEqual(audit_events[0]["outcome"], "unconfirmed")

    def test_finalize_timeout_and_connection_reset_raise_unconfirmed_when_status_unavailable(self) -> None:
        for transport_exc in (
            SteamServiceError("Steam request timed out", status_code=504),
            SteamServiceError("Unable to reach Steam: ConnectionResetError", status_code=502),
        ):
            with self.subTest(exc=transport_exc.detail):
                def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
                    return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

                def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
                    if "inittransaction" in url:
                        return {"success": 1, "purchaseresultdetail": 0, "transid": "tx_transport_err"}
                    if "getfinalprice" in url:
                        return self._valid_final_price()
                    if "finalizetransaction" in url:
                        raise transport_exc
                    if "gettransactionstatus" in url:
                        return {"success": 2, "purchaseresultdetail": 0}
                    raise AssertionError(f"Unexpected url: {url}")

                with (
                    patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
                    patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
                ):
                    with self.assertRaises(SteamPurchaseUnconfirmed) as ctx:
                        steam_checkout.purchase_gift_copy(
                            2939790,
                            515,
                            recipient_steam_id=self.SERVICE_RECIPIENT,
                            recipient_name="salmon",
                            access_token="tok_ok",
                            checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                            expected_cents=3500,
                            expected_currency="CNY",
                            dry_run=False,
                        )
                self.assertEqual(ctx.exception.transid, "tx_transport_err")

    def test_finalize_pending_22_polls_status_and_confirms(self) -> None:
        status_calls = 0

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            return self._valid_cart_response() if endpoint == "AddItemsToCart" else {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            nonlocal status_calls
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "tx_pending_22"}
            if "getfinalprice" in url:
                return self._valid_final_price()
            if "finalizetransaction" in url:
                return {"success": 22, "purchaseresultdetail": 0}
            if "gettransactionstatus" in url:
                status_calls += 1
                if status_calls == 1:
                    return {"success": 22, "purchaseresultdetail": 0}
                return {"success": 1, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
            patch.object(steam_checkout.time, "sleep"),
        ):
            result = steam_checkout.purchase_gift_copy(
                2939790,
                515,
                recipient_steam_id=self.SERVICE_RECIPIENT,
                recipient_name="salmon",
                access_token="tok_ok",
                checkout_session_loader=lambda force: (CookieJar(), "sid_1"),
                expected_cents=3500,
                expected_currency="CNY",
                dry_run=False,
            )

        self.assertEqual(status_calls, 2)
        self.assertTrue(result["verified"])
        self.assertTrue(result["confirmed_via_status"])

    def test_purchase_and_cart_post_requests_pass_idempotent_false(self) -> None:
        seen_idempotent: list[tuple[str, bool | None]] = []

        def fake_request(req, *, timeout=None, opener=None, cookie_jar=None, idempotent=None):
            seen_idempotent.append((req.get_method(), idempotent))
            return b'{"success": 1, "response": {}}', req.full_url

        with patch.object(steam_http, "_request", side_effect=fake_request):
            steam_checkout._purchase_request_json(
                "https://checkout.steampowered.com/checkout/finalizetransaction",
                method="POST",
                form={"sessionid": "s", "transid": "1"},
                jar=CookieJar(),
            )
            steam_checkout._purchase_request_json(
                "https://checkout.steampowered.com/checkout/gettransactionstatus/",
                method="GET",
                params={"transid": "1"},
                jar=CookieJar(),
            )
            steam_checkout._account_cart_post("AddItemsToCart", "tok", {"items": []})

        self.assertEqual(
            seen_idempotent,
            [("POST", False), ("GET", True), ("POST", False)],
        )

    def test_classify_checkout_error_maps_result_53_to_rate_limited(self) -> None:
        exc = steam_checkout._classify_checkout_error(
            {"success": 2, "purchaseresultdetail": 53},
            "Steam could not initialize the wallet transaction",
        )
        self.assertEqual(exc.status_code, 429)
        self.assertEqual(exc.code, "steam_purchase_rate_limited")
        self.assertIn("rate-limited", exc.detail)


class WalletPurchaseSafetyTests(unittest.TestCase):
    """覆盖 INC-2026-12-09-01 的端到端防重复扣款护栏。"""

    SERVICE_STEAM_ID = "76561199852301118"
    RECIPIENT_STEAM_ID = "76561199440894905"

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "safety.db"
        self.engine = create_engine(
            f"sqlite:///{db_path}", connect_args={"check_same_thread": False}
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionFactory = sessionmaker(
            bind=self.engine, class_=Session, autoflush=False, expire_on_commit=False
        )
        self.db = self.SessionFactory()
        now = datetime.now(timezone.utc)
        user = User(id=1, username="salmon", password_hash="x")
        self.db.add(user)
        self.db.add(
            SteamAccount(user_id=1, steam_id=self.RECIPIENT_STEAM_ID, bound_at=now)
        )
        self.db.add(
            ServiceFriend(
                service_steam_id=self.SERVICE_STEAM_ID,
                friend_steam_id=self.RECIPIENT_STEAM_ID,
                personaname="salmon",
                synced_at=now,
            )
        )
        self.db.commit()
        self.fake_account = SimpleNamespace(steam_id=self.SERVICE_STEAM_ID, nickname="日富美")
        game_orders._last_purchase_at.clear()

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()
        self.tmpdir.cleanup()

    def _seed_paid_order(
        self,
        *,
        purchase_status: str = GamePurchaseStatus.NONE.value,
        purchase_reference: str | None = None,
    ) -> GameOrder:
        now = datetime.now(timezone.utc)
        order = GameOrder(
            user_id=1,
            app_id=2939790,
            game_name="Lunarium",
            item_type="package",
            package_id=515,
            recipient_steam_id=self.RECIPIENT_STEAM_ID,
            service_steam_id=self.SERVICE_STEAM_ID,
            price_cents=5589,
            steam_price_cents=6900,
            discount_rate_bps=8100,
            currency="CNY",
            reserved_cents=6900,
            reserved_currency="CNY",
            status=GameOrderStatus.PAID.value,
            purchase_status=purchase_status,
            purchase_reference=purchase_reference,
            created_at=now,
            updated_at=now,
            paid_at=now,
        )
        self.db.add(order)
        self.db.commit()
        self.db.refresh(order)
        return order

    def test_finalize_success_2_unconfirmed_persists_transid_audit_and_blocks_all_retries(self) -> None:
        order = self._seed_paid_order()
        finalize_calls = 0

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            if endpoint == "AddItemsToCart":
                return {
                    "cart": {
                        "subtotal": {"amount_in_cents": "6900", "currency_code": 23},
                        "line_items": [
                            {
                                "packageid": 515,
                                "is_valid": True,
                                "price_when_added": {"amount_in_cents": "6900", "currency_code": 23},
                                "flags": {"is_gift": True},
                            }
                        ],
                    }
                }
            return {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            nonlocal finalize_calls
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "392538996820904413"}
            if "getfinalprice" in url:
                return {
                    "success": 1,
                    "purchaseresultdetail": 0,
                    "base": "6900",
                    "total": 6900,
                    "currencycode": 23,
                    "requirecvv": 0,
                    "useexternalredirect": 0,
                    "hitminprovideramount": 0,
                    "priceOfASubChanged": False,
                    "lineitems": [
                        {
                            "packageid": 515,
                            "accountidgiftee": int(self.RECIPIENT_STEAM_ID) - 76561197960265728,
                        }
                    ],
                }
            if "finalizetransaction" in url:
                finalize_calls += 1
                return {"success": 2, "purchaseresultdetail": 0}
            if "gettransactionstatus" in url:
                raise SteamServiceError("Steam returned HTTP 403", status_code=502, upstream_status=403)
            raise AssertionError(f"Unexpected url: {url}")

        with (
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE", True),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", False),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS", 3),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS", 0),
            patch.object(game_orders, "SessionLocal", self.SessionFactory),
            patch.object(game_orders, "is_delivery_enabled", return_value=True),
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(game_orders.service_accounts, "store_webapi_token", return_value="tok"),
            patch.object(game_orders.service_accounts, "checkout_session", return_value=(CookieJar(), "csid")),
            patch.object(game_orders.service_accounts, "cookie_jar", return_value=CookieJar()),
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
        ):
            with self.assertRaises(SteamServiceError) as ctx:
                game_orders.deliver_order(self.db, order)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(ctx.exception.code, "purchase_unconfirmed")

            # 手动再次重试和后台补偿都绝不能再次调用 finalizetransaction！
            with self.assertRaises(SteamServiceError) as retry_ctx:
                game_orders.deliver_order(self.db, order)
            self.assertEqual(retry_ctx.exception.code, "purchase_unconfirmed")

            processed = game_orders.retry_paid_orders_once()
            self.assertEqual(processed, 0)

        self.db.refresh(order)
        self.assertEqual(finalize_calls, 1)
        self.assertEqual(order.purchase_attempts, 1)
        self.assertEqual(order.purchase_status, GamePurchaseStatus.UNCONFIRMED.value)
        self.assertEqual(order.purchase_reference, "392538996820904413")
        self.assertIn("success=2", order.purchase_error or "")

        audits = list(
            self.db.scalars(
                select(PaymentAuditLog)
                .where(PaymentAuditLog.order_id == order.id)
                .order_by(PaymentAuditLog.id)
            ).all()
        )
        self.assertEqual(
            [a.event_type for a in audits],
            ["steam_purchase_finalize_begin", "steam_purchase_finalize_result"],
        )
        self.assertEqual(audits[0].voucher, "392538996820904413")
        result_detail = json.loads(audits[1].detail or "{}")
        self.assertEqual(result_detail["outcome"], "unconfirmed")
        self.assertEqual(
            result_detail["finalize_payload"],
            {"success": 2, "purchaseresultdetail": 0},
        )

    def test_unexpected_exception_after_transid_persisted_marks_unconfirmed_not_failed(self) -> None:
        order = self._seed_paid_order()

        def crash_after_transid(*args, on_transid_created=None, **kwargs):
            assert on_transid_created is not None
            on_transid_created("tx_crashed_after_begin", 6900, "CNY")
            raise RuntimeError("boom after finalize")

        with (
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE", True),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", False),
            patch.object(game_orders, "is_delivery_enabled", return_value=True),
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(game_orders.service_accounts, "store_webapi_token", return_value="tok"),
            patch.object(game_orders.service_accounts, "cookie_jar", return_value=CookieJar()),
            patch.object(steam_checkout, "purchase_gift_copy", side_effect=crash_after_transid),
        ):
            with self.assertRaises(SteamServiceError) as ctx:
                game_orders.deliver_order(self.db, order)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(ctx.exception.code, "purchase_unconfirmed")

        self.db.refresh(order)
        self.assertEqual(order.purchase_status, GamePurchaseStatus.UNCONFIRMED.value)
        self.assertEqual(order.purchase_reference, "tx_crashed_after_begin")

    def test_existing_purchase_reference_blocks_duplicate_purchase_until_cli_cleared(self) -> None:
        order = self._seed_paid_order(
            purchase_status=GamePurchaseStatus.FAILED.value,
            purchase_reference="tx_existing_123",
        )

        with (
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE", True),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", False),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS", 0),
            patch.object(game_orders, "SessionLocal", self.SessionFactory),
            patch.object(game_orders, "is_delivery_enabled", return_value=True),
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(
                steam_checkout,
                "purchase_gift_copy",
                side_effect=AssertionError("must not initiate another purchase when transid exists"),
            ),
        ):
            self.assertEqual(game_orders.retry_paid_orders_once(), 0)
            with self.assertRaises(SteamServiceError) as ctx:
                game_orders.deliver_order(self.db, order)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(ctx.exception.code, "purchase_unconfirmed")

        # 运维确认未扣款后通过 CLI 重置，旧 transid 记入审计表并清空，才允许重新购买。
        order.purchase_status = GamePurchaseStatus.UNCONFIRMED.value
        self.db.commit()
        with patch.object(game_cli, "SessionLocal", self.SessionFactory):
            self.assertEqual(
                game_cli.clear_unconfirmed(order.id, confirm_not_charged=True),
                0,
            )

        self.db.refresh(order)
        self.assertEqual(order.purchase_status, GamePurchaseStatus.FAILED.value)
        self.assertIsNone(order.purchase_reference)
        audit = self.db.scalar(
            select(PaymentAuditLog).where(
                PaymentAuditLog.order_id == order.id,
                PaymentAuditLog.event_type == "cli:clear-unconfirmed",
            )
        )
        self.assertIsNotNone(audit)
        assert audit is not None
        self.assertEqual(audit.voucher, "tx_existing_123")

    def test_billing_not_charged_marks_failed_keeps_transid_and_blocks_auto_retry(self) -> None:
        order = self._seed_paid_order()
        finalize_calls = 0

        def fake_cart_post(endpoint: str, token: str, input_obj=None, *, timeout=None):
            if endpoint == "AddItemsToCart":
                return {
                    "cart": {
                        "subtotal": {"amount_in_cents": "6900", "currency_code": 23},
                        "line_items": [
                            {
                                "packageid": 515,
                                "is_valid": True,
                                "price_when_added": {"amount_in_cents": "6900", "currency_code": 23},
                                "flags": {"is_gift": True},
                            }
                        ],
                    }
                }
            return {}

        def fake_purchase_json(url: str, *, method="POST", form=None, params=None, jar=None, timeout=None):
            nonlocal finalize_calls
            if "inittransaction" in url:
                return {"success": 1, "purchaseresultdetail": 0, "transid": "392538996820999001"}
            if "getfinalprice" in url:
                return {
                    "success": 1,
                    "purchaseresultdetail": 0,
                    "base": "6900",
                    "total": 6900,
                    "currencycode": 23,
                    "requirecvv": 0,
                    "useexternalredirect": 0,
                    "hitminprovideramount": 0,
                    "priceOfASubChanged": False,
                    "lineitems": [
                        {
                            "packageid": 515,
                            "accountidgiftee": int(self.RECIPIENT_STEAM_ID) - 76561197960265728,
                        }
                    ],
                }
            if "finalizetransaction" in url:
                finalize_calls += 1
                return {"success": 2, "purchaseresultdetail": 0}
            raise AssertionError(f"Unexpected url: {url}")

        empty_history = '<table class="wallet_history_table"><tbody></tbody></table>'
        with (
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE", True),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_DRY_RUN", False),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_MAX_ATTEMPTS", 3),
            patch.object(game_orders, "STEAM_GAME_AUTO_PURCHASE_MIN_INTERVAL_SECONDS", 0),
            patch.object(game_orders, "SessionLocal", self.SessionFactory),
            patch.object(game_orders, "is_delivery_enabled", return_value=True),
            patch.object(game_orders, "_require_service_account", return_value=self.fake_account),
            patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
            patch.object(game_orders.gift_eligibility, "ensure_service_gift_eligibility"),
            patch.object(game_orders.service_accounts, "store_webapi_token", return_value="tok"),
            patch.object(game_orders.service_accounts, "checkout_session", return_value=(CookieJar(), "csid")),
            patch.object(game_orders.service_accounts, "cookie_jar", return_value=CookieJar()),
            patch.object(steam_checkout, "_account_cart_post", side_effect=fake_cart_post),
            patch.object(steam_checkout, "_purchase_request_json", side_effect=fake_purchase_json),
            patch.object(
                steam_http,
                "request_text_get_with_jar",
                return_value=(empty_history, "https://store.steampowered.com/account/history/?l=english"),
            ),
            patch.object(steam_checkout.time, "sleep"),
        ):
            with self.assertRaises(SteamPurchaseNotCharged):
                game_orders.deliver_order(self.db, order)

            # 即使 MAX_ATTEMPTS=3，因为已落库 purchase_reference，后台补偿也绝不会再次扣款！
            self.assertEqual(game_orders.retry_paid_orders_once(), 0)

        self.db.refresh(order)
        self.assertEqual(finalize_calls, 1)
        self.assertEqual(order.purchase_status, GamePurchaseStatus.FAILED.value)
        self.assertEqual(order.purchase_reference, "392538996820999001")
        self.assertIn("not charged", order.purchase_error or "")


if __name__ == "__main__":
    unittest.main()
