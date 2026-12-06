"""支付宝支付服务（签名/验签/订单号/URL 构造/回调校验）单元测试。"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import unittest
from urllib.parse import parse_qs, urlparse

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import alipay_service, main
from app.routers.payments import _build_frontend_redirect
from app.alipay_service import (
    AlipayClient,
    AlipaySettings,
    build_out_trade_no,
    build_sign_content,
    extract_json_object_raw,
    format_amount_yuan,
    parse_amount_to_cents,
    parse_out_trade_no,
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

    def test_precreate_common_params_and_request_signature(self) -> None:
        expires = datetime.now(timezone.utc) + timedelta(minutes=15)
        biz_content = {
            "out_trade_no": "SNG10T1796389400",
            "total_amount": format_amount_yuan(12800),
            "subject": sanitize_subject("SteamNest 游戏赠送 #10 Elden Ring"),
            "time_expire": expires.strftime("%Y-%m-%d %H:%M:%S"),
        }
        params = self.client._common_params("alipay.trade.precreate", biz_content)
        params["sign"] = self.client.sign_params(params)

        self.assertEqual(params["app_id"], "9021000173671930")
        self.assertEqual(params["method"], "alipay.trade.precreate")
        self.assertEqual(params["sign_type"], "RSA2")

        biz = json.loads(params["biz_content"])
        self.assertEqual(biz["out_trade_no"], "SNG10T1796389400")
        self.assertEqual(biz["total_amount"], "128.00")

        # 用应用公钥验证请求签名（包含 sign_type）。
        unsigned = build_sign_content(params, exclude_sign_type=False)
        app_pub_key = alipay_service.load_public_key(self.app_pub)
        app_pub_key.verify(
            base64.b64decode(params["sign"]),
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

    def test_precreate_response_signature_verification(self) -> None:
        inner = (
            '{"code":"10000","msg":"Success","out_trade_no":"SNG10T1796389400",'
            '"qr_code":"https:\\/\\/qr.alipay.com\\/bax00638imxm0gue6apx0031"}'
        )
        sign = self.alipay_signer.sign_text(inner)
        raw_body = f'{{"alipay_trade_precreate_response":{inner},"sign":"{sign}"}}'

        self.assertTrue(
            self.client.verify_gateway_response(
                raw_body, "alipay_trade_precreate_response", sign
            )
        )

    def test_payment_routes_registered(self) -> None:
        paths = main.app.openapi()["paths"]
        self.assertIn("/payments/config", paths)
        self.assertIn("/payments/alipay/checkout", paths)
        self.assertIn("/payments/alipay/orders/{order_type}/{order_id}/sync", paths)
        self.assertIn("/payments/alipay/return", paths)
        self.assertIn("/payments/alipay/notify", paths)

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
