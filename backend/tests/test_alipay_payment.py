"""支付宝支付服务（签名/验签/订单号/URL 构造/回调校验）单元测试。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.integrations import alipay as alipay_service
from app.core import config
from app import main
from app.domains.payments import lifecycle as payment_lifecycle
from app.core.database import Base
from app.core.domain_types import GameOrderStatus, GamePurchaseStatus
from app.framework.contracts import AppError
from app.framework.http_client import HttpResponse
from app.core.models import GameOrder, User
from app.domains.payments.checkout import _build_frontend_redirect, _resolve_checkout_flow
from app.integrations.alipay import (
    AlipayClient,
    AlipayRefundQueryResult,
    AlipayRefundResult,
    AlipaySettings,
    build_out_trade_no,
    build_refund_request_no,
    build_sign_content,
    extract_json_object_raw,
    format_amount_yuan,
    format_time_expire,
    parse_amount_to_cents,
    parse_out_trade_no,
    parse_refund_request_no,
    sanitize_subject,
)


def _generate_bare_keypair() -> tuple[str, str]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    pub_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    priv_bare = "".join(
        line.strip() for line in priv_pem.splitlines() if not line.startswith("-----")
    )
    pub_bare = "".join(
        line.strip() for line in pub_pem.splitlines() if not line.startswith("-----")
    )
    return priv_bare, pub_bare


class AlipayServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app_priv, self.app_pub = _generate_bare_keypair()
        self.alipay_priv, self.alipay_pub = _generate_bare_keypair()
        self.client = AlipayClient(
            AlipaySettings(
                app_id="9021000173671930",
                gateway_url="https://openapi-sandbox.dl.alipaydev.com/gateway.do",
                app_private_key=self.app_priv,
                alipay_public_key=self.alipay_pub,
                seller_id="2088721122473676",
                return_url="http://127.0.0.1:5173/payments/alipay/return",
                is_sandbox=True,
            )
        )
        self.alipay_signer = AlipayClient(
            AlipaySettings(
                app_id="9021000173671930",
                gateway_url="https://openapi-sandbox.dl.alipaydev.com/gateway.do",
                app_private_key=self.alipay_priv,
                alipay_public_key=self.app_pub,
            )
        )

    def test_amount_and_out_trade_no_helpers(self) -> None:
        self.assertEqual(format_amount_yuan(1), "0.01")
        self.assertEqual(format_amount_yuan(600), "6.00")
        self.assertEqual(parse_amount_to_cents("6.00"), 600)
        self.assertEqual(parse_amount_to_cents("19.99"), 1999)
        self.assertIsNone(parse_amount_to_cents("invalid"))

        created = datetime(2026, 12, 4, 12, 30, 0, tzinfo=timezone.utc)
        game_no = build_out_trade_no("game", 42, created)
        award_no = build_out_trade_no("award", 42, created)
        self.assertNotEqual(game_no, award_no)
        self.assertEqual(parse_out_trade_no(game_no), ("game", 42, int(created.timestamp())))
        self.assertEqual(parse_out_trade_no(award_no), ("award", 42, int(created.timestamp())))
        self.assertIsNone(parse_out_trade_no("INVALID_123"))

        self.assertEqual(sanitize_subject("Game & A=B\nTest"), "Game A B Test")

    def test_precreate_removed_and_page_embed_omits_return_url(self) -> None:
        self.assertFalse(hasattr(self.client, "precreate_trade"))
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        embed_res = self.client.build_page_pay(
            out_trade_no="SNG10T1796389400",
            total_amount_cents=12800,
            subject="SteamNest 游戏赠送 #10 Elden Ring",
            return_url="",
            notify_url="https://example.com/payments/alipay/notify",
            expires_at=expires,
            qr_pay_mode="4",
            qrcode_width=220,
        )
        self.assertEqual(embed_res.params["method"], "alipay.trade.page.pay")
        self.assertNotIn("return_url", embed_res.params)
        self.assertEqual(
            embed_res.params["notify_url"], "https://example.com/payments/alipay/notify"
        )
        biz = json.loads(embed_res.params["biz_content"])
        self.assertEqual(biz["product_code"], "FAST_INSTANT_TRADE_PAY")
        self.assertEqual(biz["qr_pay_mode"], "4")
        self.assertEqual(biz["qrcode_width"], 220)
        self.assertEqual(biz["total_amount"], "128.00")

        unsigned = build_sign_content(embed_res.params, exclude_sign_type=False)
        app_pub_key = alipay_service.load_public_key(self.app_pub)
        app_pub_key.verify(
            base64.b64decode(embed_res.params["sign"]),
            unsigned.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_callback_signature_verification(self) -> None:
        payload = {
            "app_id": "9021000173671930",
            "out_trade_no": "SNA7T1796389400",
            "trade_no": "2026120422001400001",
            "trade_status": "TRADE_SUCCESS",
            "total_amount": "6.00",
            "sign_type": "RSA2",
        }
        unsigned = build_sign_content(payload, exclude_sign_type=True)
        payload["sign"] = self.alipay_signer.sign_text(unsigned)

        self.assertTrue(self.client.verify_callback_params(payload))

        tampered = dict(payload, total_amount="0.01")
        self.assertFalse(self.client.verify_callback_params(tampered))

    def test_gateway_response_signature_verification(self) -> None:
        inner = (
            '{"code":"10000","msg":"Success","out_trade_no":"SNA7T1796389400",'
            '"trade_no":"2026120422001400001","trade_status":"TRADE_SUCCESS","total_amount":"6.00"}'
        )
        sign = self.alipay_signer.sign_text(inner)
        raw_body = f'{{"alipay_trade_query_response":{inner},"sign":"{sign}"}}'

        self.assertEqual(
            extract_json_object_raw(raw_body, "alipay_trade_query_response"),
            inner,
        )
        self.assertTrue(
            self.client.verify_gateway_response(raw_body, "alipay_trade_query_response", sign)
        )
        self.assertFalse(
            self.client.verify_gateway_response(
                raw_body.replace("6.00", "0.01"), "alipay_trade_query_response", sign
            )
        )

    def test_refund_response_signature_verification(self) -> None:
        inner = (
            '{"code":"10000","msg":"Success","out_trade_no":"SNG10T1796389400",'
            '"fund_change":"Y","refund_fee":"81.00"}'
        )
        sign = self.alipay_signer.sign_text(inner)
        raw_body = f'{{"alipay_trade_refund_response":{inner},"sign":"{sign}"}}'

        self.assertTrue(
            self.client.verify_gateway_response(
                raw_body, "alipay_trade_refund_response", sign
            )
        )

    def test_payment_routes_registered(self) -> None:
        paths = main.app.openapi()["paths"]
        self.assertIn("/payments/config", paths)
        self.assertIn("/payments/alipay/checkout", paths)
        self.assertIn("/payments/alipay/orders/{order_type}/{order_id}/sync", paths)
        self.assertIn("/payments/alipay/return", paths)
        self.assertIn("/payments/alipay/notify", paths)
        self.assertIn("/admin/orders/{order_type}/{order_id}/refund", paths)

        sync_op = paths["/payments/alipay/orders/{order_type}/{order_id}/sync"]["post"]
        self.assertIn(
            "sync_alipay_order",
            sync_op.get("operationId", ""),
            "sync 路由必须绑定到 sync_alipay_order，不能被相邻 helper 抢走",
        )
        self.assertEqual(
            {"order_type", "order_id"},
            {param["name"] for param in sync_op.get("parameters", [])},
            "sync 路由必须保留 order_type / order_id 路径参数",
        )
        self.assertTrue(
            sync_op.get("security"),
            "sync 路由必须要求用户鉴权",
        )

    def test_build_page_pay_and_wap_pay_signatures_and_forms(self) -> None:
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        page_res = self.client.build_page_pay(
            out_trade_no="SNG10T1796389400",
            total_amount_cents=8100,
            subject="SteamNest 游戏赠送 #10 Elden Ring",
            return_url="https://example.com/payments/alipay/return",
            notify_url="https://example.com/payments/alipay/notify",
            expires_at=expires,
        )
        self.assertEqual(page_res.flow, "page")
        self.assertEqual(page_res.params["method"], "alipay.trade.page.pay")
        self.assertEqual(
            page_res.params["return_url"], "https://example.com/payments/alipay/return"
        )
        self.assertEqual(
            page_res.params["notify_url"], "https://example.com/payments/alipay/notify"
        )
        page_biz = json.loads(page_res.params["biz_content"])
        self.assertEqual(page_biz["product_code"], "FAST_INSTANT_TRADE_PAY")
        self.assertEqual(page_biz["total_amount"], "81.00")
        self.assertIn("time_expire", page_biz)
        self.assertIn('id="alipay_submit"', page_res.form_html)
        self.assertIn("FAST_INSTANT_TRADE_PAY", page_res.form_html)
        self.assertTrue(
            page_res.pay_url.startswith(
                "https://openapi-sandbox.dl.alipaydev.com/gateway.do?"
            )
        )

        # 用应用公钥验签请求参数（含 sign_type）
        app_pub_key = alipay_service.load_public_key(self.app_pub)
        unsigned_page = build_sign_content(page_res.params, exclude_sign_type=False)
        app_pub_key.verify(
            base64.b64decode(page_res.params["sign"]),
            unsigned_page.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

        wap_res = self.client.build_wap_pay(
            out_trade_no="SNG10T1796389400",
            total_amount_cents=8100,
            subject="SteamNest 游戏赠送 #10 Elden Ring",
            return_url="https://example.com/payments/alipay/return",
            quit_url="https://example.com/account?orders=game&order_id=10",
            expires_at=expires,
        )
        self.assertEqual(wap_res.flow, "wap")
        self.assertEqual(wap_res.params["method"], "alipay.trade.wap.pay")
        wap_biz = json.loads(wap_res.params["biz_content"])
        self.assertEqual(wap_biz["product_code"], "QUICK_WAP_WAY")
        self.assertEqual(
            wap_biz["quit_url"], "https://example.com/account?orders=game&order_id=10"
        )
        unsigned_wap = build_sign_content(wap_res.params, exclude_sign_type=False)
        app_pub_key.verify(
            base64.b64decode(wap_res.params["sign"]),
            unsigned_wap.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )

    def test_refund_request_no_and_time_expire_helpers(self) -> None:
        created = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
        req_no = build_refund_request_no("game", 99, created)
        self.assertEqual(parse_refund_request_no(req_no), ("game", 99, int(created.timestamp())))
        self.assertIsNone(parse_refund_request_no("SNG99T123"))

        past = datetime.now(timezone.utc) - timedelta(minutes=5)
        formatted = format_time_expire(past)
        self.assertRegex(formatted, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_close_refund_and_refund_query_gateway_calls(self) -> None:
        def _signed_response(resp_key: str, body_dict: dict) -> HttpResponse:
            inner = json.dumps(body_dict, separators=(",", ":"), ensure_ascii=False)
            sign = self.alipay_signer.sign_text(inner)
            raw = f'{{"{resp_key}":{inner},"sign":"{sign}"}}'.encode("utf-8")
            return HttpResponse(
                status=200,
                headers={"content-type": "application/json;charset=utf-8"},
                body=raw,
                url=self.client.settings.gateway_url,
            )

        with patch.object(
            alipay_service.http_gateway,
            "request",
            return_value=_signed_response(
                "alipay_trade_close_response",
                {
                    "code": "10000",
                    "msg": "Success",
                    "out_trade_no": "SNG10T1796389400",
                    "trade_no": "2026120722001400001",
                },
            ),
        ):
            close_res = self.client.close_trade(out_trade_no="SNG10T1796389400")
            self.assertTrue(close_res.closed)

        with patch.object(
            alipay_service.http_gateway,
            "request",
            return_value=_signed_response(
                "alipay_trade_refund_response",
                {
                    "code": "10000",
                    "msg": "Success",
                    "out_trade_no": "SNG10T1796389400",
                    "trade_no": "2026120722001400001",
                    "fund_change": "Y",
                    "refund_fee": "81.00",
                },
            ),
        ):
            refund_res = self.client.refund_trade(
                out_trade_no="SNG10T1796389400",
                refund_amount_cents=8100,
                out_request_no="RFG10T1796389400",
                refund_reason="Steam price changed",
            )
            self.assertTrue(refund_res.accepted)
            self.assertTrue(refund_res.fund_change)
            self.assertEqual(refund_res.refund_fee_cents, 8100)

        with patch.object(
            alipay_service.http_gateway,
            "request",
            return_value=_signed_response(
                "alipay_trade_fastpay_refund_query_response",
                {
                    "code": "10000",
                    "msg": "Success",
                    "out_trade_no": "SNG10T1796389400",
                    "out_request_no": "RFG10T1796389400",
                    "refund_status": "REFUND_SUCCESS",
                    "refund_amount": "81.00",
                    "total_amount": "81.00",
                },
            ),
        ):
            query_res = self.client.query_refund(
                out_trade_no="SNG10T1796389400",
                out_request_no="RFG10T1796389400",
            )
            self.assertTrue(query_res.refunded)
            self.assertEqual(query_res.refund_amount_cents, 8100)

    def test_resolve_checkout_flow_auto_routing(self) -> None:
        with patch.object(config, "ALIPAY_WAP_ENABLED", True):
            self.assertEqual(
                _resolve_checkout_flow("auto", "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"),
                "page",
            )
            self.assertEqual(
                _resolve_checkout_flow("auto", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)"),
                "wap",
            )
            self.assertEqual(_resolve_checkout_flow("page", "Mozilla/5.0 (iPhone)"), "page")

        with patch.object(config, "ALIPAY_WAP_ENABLED", False):
            self.assertEqual(
                _resolve_checkout_flow("auto", "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"),
                "page",
            )
            self.assertEqual(_resolve_checkout_flow("wap", None), "page")

    def test_payment_lifecycle_auto_refund_releases_reservation_and_guards_purchased(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=engine)
        SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

        with SessionLocal() as db:
            user = User(username="buyer1", password_hash="x")
            db.add(user)
            db.commit()
            db.refresh(user)

            now = datetime.now(timezone.utc)
            order = GameOrder(
                user_id=user.id,
                app_id=1245620,
                game_name="ELDEN RING",
                recipient_steam_id="76561198000000001",
                service_steam_id="76561198000000002",
                price_cents=8100,
                steam_price_cents=10000,
                discount_rate_bps=8100,
                currency="CNY",
                reserved_cents=10000,
                reserved_currency="CNY",
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.FAILED.value,
                payment_reference="2026120722001499999",
                created_at=now,
                updated_at=now,
                paid_at=now,
            )
            db.add(order)
            db.commit()
            db.refresh(order)

            class FakeClient:
                def refund_trade(self, **kwargs):
                    return AlipayRefundResult(
                        accepted=True,
                        fund_change=False,
                        out_trade_no=kwargs["out_trade_no"],
                        trade_no=kwargs.get("trade_no"),
                        out_request_no=kwargs["out_request_no"],
                        refund_fee_cents=kwargs["refund_amount_cents"],
                        gmt_refund_pay=None,
                        code="10000",
                        msg="Success",
                    )

                def query_refund(self, **kwargs):
                    return AlipayRefundQueryResult(
                        refunded=True,
                        out_trade_no=kwargs["out_trade_no"],
                        trade_no=kwargs.get("trade_no"),
                        out_request_no=kwargs["out_request_no"],
                        refund_status="REFUND_SUCCESS",
                        refund_amount_cents=8100,
                        total_amount_cents=8100,
                        gmt_refund_pay=None,
                        code="10000",
                        msg="Success",
                    )

            with patch.object(
                alipay_service, "is_alipay_enabled", return_value=True
            ), patch.object(
                alipay_service, "get_alipay_client", return_value=FakeClient()
            ), patch.object(
                payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"
            ):
                outcome = payment_lifecycle.auto_refund_price_changed_game_order(db, order)
                self.assertIsNotNone(outcome)
                assert outcome is not None
                self.assertTrue(outcome.alipay_refunded)
                self.assertEqual(order.status, GameOrderStatus.REFUNDED.value)
                self.assertEqual(order.refunded_cents, 8100)
                self.assertIsNotNone(order.reservation_released_at)
                self.assertTrue((order.refund_reference or "").startswith("RFG"))

                # 幂等重复退款直接返回 already_refunded=True
                second = payment_lifecycle.refund_order(db, "game", order)
                self.assertTrue(second.already_refunded)

            # 已进入 purchasing / unconfirmed 的订单在非 force 下必须被护栏拦截
            order_unconfirmed = GameOrder(
                user_id=user.id,
                app_id=1245620,
                game_name="ELDEN RING",
                recipient_steam_id="76561198000000001",
                service_steam_id="76561198000000002",
                price_cents=8100,
                steam_price_cents=10000,
                currency="CNY",
                reserved_cents=10000,
                reserved_currency="CNY",
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.UNCONFIRMED.value,
                created_at=now,
                updated_at=now,
                paid_at=now,
            )
            db.add(order_unconfirmed)
            db.commit()
            db.refresh(order_unconfirmed)
            with self.assertRaises(AppError) as ctx:
                payment_lifecycle.refund_order(db, "game", order_unconfirmed, offline=True)
            self.assertEqual(ctx.exception.code, "purchase_not_refundable")

    def test_frontend_redirect_uses_clean_history_url(self) -> None:
        url = _build_frontend_redirect(
            "http://127.0.0.1:5173",
            order_type="game",
            order_id=42,
            payment="success",
        )
        parsed = urlparse(url)
        self.assertEqual(parsed.path, "/account")
        self.assertEqual(parsed.fragment, "")
        self.assertNotIn("#", url)
        self.assertEqual(
            parse_qs(parsed.query),
            {"payment": ["success"], "orders": ["game"], "order_id": ["42"]},
        )


if __name__ == "__main__":
    unittest.main()
