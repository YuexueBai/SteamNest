"""支付链路中危修复专项测试（覆盖 M1–M5, M6 后端过期, M10 结构化表单, M12–M18）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import BackgroundTasks
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.integrations import alipay as alipay_service
from app.domains.awards import orders as award_orders
from app.core import config
from app.domains.games import orders as game_orders
from app.domains.payments import lifecycle as payment_lifecycle
from app.integrations.alipay import (
    AlipayBillDownloadResult,
    AlipayClient,
    AlipayCloseResult,
    AlipayRefundQueryResult,
    AlipayRefundResult,
    AlipaySettings,
    AlipayTradeQueryResult,
    build_out_trade_no,
    build_sign_content,
    parse_alipay_bill_csv_bytes,
)
from app.core.database import Base
from app.core.domain_types import (
    AwardOrderItemStatus,
    AwardOrderStatus,
    GameOrderStatus,
    GamePurchaseStatus,
    RefundTaskStatus,
)
from app.framework.contracts import AppError
from app.framework.metrics import metrics_registry
from app.core.models import (
    AwardOrder,
    AwardOrderItem,
    GameOrder,
    PaymentAuditLog,
    RefundTask,
    SteamAccount,
    User,
)
from app.domains.payments import checkout as payment_checkout_mod
from app.routers import payments as payments_router_mod
from app.core.schemas import AlipayCheckoutRequest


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


def _make_file_sqlite_engine(db_path: Path):
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(eng, "connect")
    def _configure(dbapi_connection, _record):
        cur = dbapi_connection.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.close()

    Base.metadata.create_all(bind=eng)
    return eng


def _make_request(
    *,
    scheme: str = "http",
    headers: dict[str, str] | None = None,
    query_string: str = "",
    client_host: str = "198.51.100.10",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": scheme,
        "path": "/payments/alipay/return",
        "raw_path": b"/payments/alipay/return",
        "query_string": query_string.encode("latin-1"),
        "headers": raw_headers,
        "client": (client_host, 12345),
        "server": ("steamnest.example.com", 443 if scheme == "https" else 80),
    }
    return Request(scope)


class PaymentMediumHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_medium.db"
        self.engine = _make_file_sqlite_engine(self.db_path)
        self.SessionLocal = sessionmaker(
            bind=self.engine, class_=Session, autoflush=False, expire_on_commit=False
        )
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
                is_sandbox=True,
            )
        )
        payment_checkout_mod.reset_payment_rate_limits()
        metrics_registry.reset()

    def tearDown(self) -> None:
        payment_lifecycle.shutdown()
        self.engine.dispose()
        self.tmpdir.cleanup()

    def _seed_user(self, db: Session, username: str = "u1") -> User:
        now = datetime.now(timezone.utc)
        user = User(username=username, password_hash="x")
        db.add(user)
        db.flush()
        db.add(
            SteamAccount(user_id=user.id, steam_id="76561198000000002", bound_at=now)
        )
        db.commit()
        db.refresh(user)
        return user

    def _seed_game_order(
        self,
        db: Session,
        user: User,
        *,
        status: str = GameOrderStatus.PENDING_PAYMENT.value,
        purchase_status: str = GamePurchaseStatus.NONE.value,
        price_cents: int = 8100,
        expires_at: datetime | None = None,
        created_at: datetime | None = None,
        paid_at: datetime | None = None,
        payment_reference: str | None = None,
        error: str | None = None,
    ) -> GameOrder:
        now = created_at or datetime.now(timezone.utc)
        eff_paid_at = paid_at
        if eff_paid_at is None and status in (
            GameOrderStatus.PAID.value,
            GameOrderStatus.GIFTED.value,
        ):
            eff_paid_at = now
        order = GameOrder(
            user_id=user.id,
            app_id=1245620,
            game_name="ELDEN RING",
            recipient_steam_id="76561198000000002",
            service_steam_id="76561198000000001",
            price_cents=price_cents,
            steam_price_cents=10000,
            discount_rate_bps=8100,
            currency="CNY",
            reserved_cents=10000,
            reserved_currency="CNY",
            status=status,
            purchase_status=purchase_status,
            payment_reference=payment_reference,
            error=error,
            created_at=now,
            updated_at=now,
            expires_at=expires_at
            if expires_at is not None
            else (
                now + timedelta(minutes=15)
                if status == GameOrderStatus.PENDING_PAYMENT.value
                else None
            ),
            paid_at=eff_paid_at,
        )
        db.add(order)
        db.commit()
        db.refresh(order)
        return order

    def _seed_award_order(
        self,
        db: Session,
        user: User,
        *,
        status: str = AwardOrderStatus.PENDING_PAYMENT.value,
        price_cents: int = 300,
        item_statuses: tuple[tuple[str, int, str], ...] = (
            ("1", 1000, AwardOrderItemStatus.PENDING.value),
            ("2", 2000, AwardOrderItemStatus.PENDING.value),
        ),
        paid_at: datetime | None = None,
        payment_reference: str | None = None,
        error: str | None = None,
    ) -> AwardOrder:
        now = datetime.now(timezone.utc)
        eff_paid_at = paid_at
        if eff_paid_at is None and status in (
            AwardOrderStatus.PAID.value,
            AwardOrderStatus.DELIVERING.value,
            AwardOrderStatus.DELIVERED.value,
            AwardOrderStatus.PARTIALLY_DELIVERED.value,
            AwardOrderStatus.FAILED.value,
        ):
            eff_paid_at = now
        order = AwardOrder(
            user_id=user.id,
            provider_steam_id="76561198000000001",
            provider_nickname="Provider",
            target_steam_id="76561198000000002",
            target_personaname="Buyer",
            currency="CNY",
            price_cents=price_cents,
            list_price_cents=price_cents,
            required_points=sum(p for _, p, _ in item_statuses),
            status=status,
            payment_reference=payment_reference,
            error=error,
            created_at=now,
            updated_at=now,
            expires_at=now + timedelta(minutes=15)
            if status == AwardOrderStatus.PENDING_PAYMENT.value
            else None,
            paid_at=eff_paid_at,
        )
        db.add(order)
        db.flush()
        for rid, pts, st in item_statuses:
            db.add(
                AwardOrderItem(
                    order_id=order.id,
                    reactionid=rid,
                    title=f"Award {rid}",
                    points_cost=pts,
                    status=st,
                )
            )
        db.commit()
        db.refresh(order)
        return order

    # --- M1 & M15: 生产强制 ALIPAY_SELLER_ID 与公网 HTTPS ALIPAY_NOTIFY_URL ---

    def test_m1_m15_production_requires_seller_id_and_https_notify_url(self) -> None:
        with (
            patch.object(alipay_service, "is_alipay_enabled", return_value=True),
            patch.object(config, "ALIPAY_GATEWAY_URL", "https://openapi.alipay.com/gateway.do"),
            patch.object(config, "ALIPAY_IS_SANDBOX", False),
            patch.object(config, "ALIPAY_SELLER_ID", ""),
            patch.object(config, "ALIPAY_NOTIFY_URL", "https://pay.steamnest.com/payments/alipay/notify"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                alipay_service.validate_payment_runtime_config()
            self.assertIn("ALIPAY_SELLER_ID", str(ctx.exception))

        for bad_notify in (
            "",
            "http://pay.steamnest.com/payments/alipay/notify",
            "https://127.0.0.1/payments/alipay/notify",
            "https://127.0.0.1./payments/alipay/notify",
            "https://[::ffff:127.0.0.1]/payments/alipay/notify",
            "https://localhost/payments/alipay/notify",
            "https://192.168.1.10/payments/alipay/notify",
        ):
            with (
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(config, "ALIPAY_GATEWAY_URL", "https://openapi.alipay.com/gateway.do"),
                patch.object(config, "ALIPAY_IS_SANDBOX", False),
                patch.object(config, "ALIPAY_SELLER_ID", "2088721122473676"),
                patch.object(config, "ALIPAY_NOTIFY_URL", bad_notify),
                patch.object(config, "ALIPAY_FRONTEND_URL", "https://steamnest.example.com"),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    alipay_service.validate_payment_runtime_config()
                self.assertIn("ALIPAY_NOTIFY_URL", str(ctx.exception))

        # 生产环境未配置公网 HTTPS ALIPAY_FRONTEND_URL 必须拒绝启动（N5）
        with (
            patch.object(alipay_service, "is_alipay_enabled", return_value=True),
            patch.object(config, "ALIPAY_GATEWAY_URL", "https://openapi.alipay.com/gateway.do"),
            patch.object(config, "ALIPAY_IS_SANDBOX", False),
            patch.object(config, "ALIPAY_SELLER_ID", "2088721122473676"),
            patch.object(config, "ALIPAY_NOTIFY_URL", "https://pay.steamnest.com/payments/alipay/notify"),
            patch.object(config, "ALIPAY_FRONTEND_URL", "http://127.0.0.1:5173"),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                alipay_service.validate_payment_runtime_config()
            self.assertIn("ALIPAY_FRONTEND_URL", str(ctx.exception))

        # 合法生产配置应通过
        with (
            patch.object(alipay_service, "is_alipay_enabled", return_value=True),
            patch.object(config, "ALIPAY_GATEWAY_URL", "https://openapi.alipay.com/gateway.do"),
            patch.object(config, "ALIPAY_IS_SANDBOX", False),
            patch.object(config, "ALIPAY_SELLER_ID", "2088721122473676"),
            patch.object(config, "ALIPAY_NOTIFY_URL", "https://pay.steamnest.com/payments/alipay/notify"),
            patch.object(config, "ALIPAY_FRONTEND_URL", "https://steamnest.example.com"),
        ):
            alipay_service.validate_payment_runtime_config()

    def test_m1_return_checks_seller_id_mismatch(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(db, user)
            out_trade_no = build_out_trade_no("game", order.id, order.created_at)
            params = {
                "app_id": self.client.settings.app_id,
                "out_trade_no": out_trade_no,
                "seller_id": "2088999999999999",
                "total_amount": "81.00",
                "trade_no": "2026120800001",
                "charset": "utf-8",
                "sign_type": "RSA2",
            }
            params["sign"] = self.alipay_signer.sign_text(
                build_sign_content(params, exclude_sign_type=True)
            )
            req = _make_request(query_string=urlencode(params))
            with (
                patch.object(alipay_service, "is_alipay_configured", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=self.client),
                patch.object(config, "ALIPAY_FRONTEND_URL", "https://steamnest.example.com"),
            ):
                resp = payments_router_mod.alipay_return(
                    request=req, background=BackgroundTasks(), db=db
                )
            self.assertEqual(resp.status_code, 302)
            self.assertIn("reason=seller_id_mismatch", resp.headers["location"])

    # --- M2: 生产环境禁止 localhost origin，且 X-Forwarded-* 受 TRUST_PROXY_HEADERS 控制 ---

    def test_m2_allowed_origin_and_proxy_headers(self) -> None:
        with (
            patch.object(config, "ALIPAY_IS_SANDBOX", False),
            patch.object(config, "ALIPAY_ALLOW_LOCALHOST_ORIGINS", False),
            patch.object(config, "ALIPAY_FRONTEND_URL", "https://steamnest.example.com"),
            patch.object(config, "ALIPAY_RETURN_URL", "https://steamnest.example.com/payments/alipay/return"),
        ):
            self.assertFalse(payment_checkout_mod._is_allowed_origin("http://127.0.0.1:5173"))
            self.assertFalse(payment_checkout_mod._is_allowed_origin("http://localhost:8080"))
            self.assertFalse(payment_checkout_mod._is_allowed_origin("https://localhost:8443"))
            self.assertFalse(payment_checkout_mod._is_allowed_origin("http://steamnest.example.com"))
            self.assertFalse(payment_checkout_mod._is_allowed_origin("https://evil@steamnest.example.com"))
            self.assertTrue(payment_checkout_mod._is_allowed_origin("https://steamnest.example.com"))

        # 未开启 TRUST_PROXY_HEADERS 时忽略 X-Forwarded-Host / X-Forwarded-Proto
        req = _make_request(
            scheme="https",
            headers={
                "host": "steamnest.example.com",
                "x-forwarded-proto": "http",
                "x-forwarded-host": "evil.attacker.com",
            },
        )
        with (
            patch.object(config, "ALIPAY_FRONTEND_URL", ""),
            patch.object(config, "ALIPAY_RETURN_URL", "https://steamnest.example.com/payments/alipay/return"),
            patch.object(config, "ALIPAY_IS_SANDBOX", False),
            patch.object(config, "ALIPAY_ALLOW_LOCALHOST_ORIGINS", False),
            patch.object(config, "TRUST_PROXY_HEADERS", False),
        ):
            self.assertEqual(
                payment_checkout_mod._resolve_frontend_base(req),
                "https://steamnest.example.com",
            )

    # --- M3: 退款金额 / 交易号不符禁止标记全额 refunded，转 manual_review 并记录审计 ---

    def test_m3_partial_refund_amount_mismatch_moves_to_manual_review(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(
                db, user, status=GameOrderStatus.PAID.value, price_cents=8100, payment_reference="20261208001"
            )

            class PartialMismatchClient:
                def refund_trade(self, **kwargs):
                    return AlipayRefundResult(
                        accepted=True,
                        fund_change=True,
                        out_trade_no=kwargs["out_trade_no"],
                        trade_no="20261208001",
                        out_request_no=kwargs["out_request_no"],
                        refund_fee_cents=4000,  # 仅退了一半，不等于请求 8100
                        gmt_refund_pay=None,
                        code="10000",
                        msg="Success",
                    )

            with (
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=PartialMismatchClient()),
            ):
                with self.assertRaises(AppError) as ctx:
                    payment_lifecycle.refund_order(db, "game", order, reason="test mismatch")
                self.assertEqual(ctx.exception.code, "alipay_refund_amount_mismatch")

            db.refresh(order)
            # 绝不能被误标为 refunded
            self.assertEqual(order.status, GameOrderStatus.REFUNDING.value)
            task = db.scalar(
                select(RefundTask).where(
                    RefundTask.order_type == "game", RefundTask.order_id == order.id
                )
            )
            self.assertIsNotNone(task)
            assert task is not None
            self.assertEqual(task.status, RefundTaskStatus.MANUAL_REVIEW.value)
            audit = db.scalar(
                select(PaymentAuditLog).where(
                    PaymentAuditLog.event_type == "refund_amount_mismatch",
                    PaymentAuditLog.order_id == order.id,
                )
            )
            self.assertIsNotNone(audit)

    # --- M4: offline=true 无付款凭证拒绝虚假退款，带凭证记录操作员与审计 ---

    def test_m4_offline_refund_requires_payment_proof_and_records_voucher_audit(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            unpaid_cancelled = self._seed_game_order(
                db, user, status=GameOrderStatus.CANCELLED.value, paid_at=None, payment_reference=None
            )
            with self.assertRaises(AppError) as ctx:
                payment_lifecycle.refund_order(
                    db, "game", unpaid_cancelled, offline=True, force=True, reason="fake"
                )
            self.assertEqual(ctx.exception.code, "offline_refund_missing_payment_proof")

            # 带真实付款记录的订单允许线下退款，并记录 voucher 与操作员审计
            paid_order = self._seed_game_order(
                db, user, status=GameOrderStatus.PAID.value, payment_reference="20261208999"
            )
            with patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"):
                outcome = payment_lifecycle.refund_order(
                    db,
                    "game",
                    paid_order,
                    offline=True,
                    reason="支付宝商户后台已手工退回",
                    operator="admin:alice",
                    voucher="ALI-MANUAL-888",
                )
            self.assertEqual(outcome.order_status, GameOrderStatus.REFUNDED.value)
            self.assertEqual(outcome.refund_reference, "offline:ALI-MANUAL-888")
            self.assertFalse(outcome.alipay_refunded)
            audit = db.scalar(
                select(PaymentAuditLog).where(
                    PaymentAuditLog.event_type == "refund_offline",
                    PaymentAuditLog.order_id == paid_order.id,
                )
            )
            self.assertIsNotNone(audit)
            assert audit is not None
            self.assertEqual(audit.operator, "admin:alice")
            self.assertEqual(audit.voucher, "ALI-MANUAL-888")

    # --- M5 & M13: 解绑与过期走非阻塞异步关单队列，且去重 ---

    def test_m5_m13_unbind_and_expire_enqueue_non_blocking_close(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order1 = self._seed_game_order(db, user, status=GameOrderStatus.PENDING_PAYMENT.value)
            award1 = self._seed_award_order(db, user, status=AwardOrderStatus.PENDING_PAYMENT.value)

            closed_trades: list[str] = []
            gate = threading.Event()
            done_event = threading.Event()

            class BlockingCloseClient:
                def close_trade(self, *, out_trade_no=None, trade_no=None):
                    gate.wait(timeout=3.0)
                    closed_trades.append(out_trade_no)
                    if len(closed_trades) >= 2:
                        done_event.set()
                    return AlipayCloseResult(
                        closed=True,
                        already_absent=False,
                        out_trade_no=out_trade_no,
                        trade_no=None,
                        code="10000",
                        msg="Success",
                    )

            with (
                patch.object(config, "ALIPAY_CLOSE_ON_CANCEL", True),
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=BlockingCloseClient()),
                patch.object(game_orders.service_accounts, "mark_wallet_balance_dirty"),
                patch.object(award_orders.award_service, "mark_points_dirty"),
            ):
                g_cnt = game_orders.cancel_pending_orders_for_user(db, user.id)
                a_cnt = award_orders.cancel_pending_orders_for_user(db, user.id)
                # 两次解绑取消在关单线程仍阻塞于 gate 时已立刻返回，证明完全非阻塞
                self.assertEqual(g_cnt, 1)
                self.assertEqual(a_cnt, 1)
                self.assertEqual(closed_trades, [])
                gate.set()
                self.assertTrue(done_event.wait(timeout=3.0))
                self.assertEqual(len(closed_trades), 2)

    # --- M6 后端协同 + M10 结构化表单 + M12 限流与节流 + Notify 请求体上限 ---

    def test_m6_m10_m12_checkout_structured_form_sync_expiry_and_rate_limits(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(db, user, status=GameOrderStatus.PENDING_PAYMENT.value)
            req = _make_request(headers={"user-agent": "Mozilla/5.0"})

            with (
                patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
                patch.object(alipay_service, "get_alipay_client", return_value=self.client),
            ):
                out = payments_router_mod.create_alipay_checkout(
                    payload=AlipayCheckoutRequest(order_type="game", order_id=order.id),
                    request=req,
                    current_user=user,
                    db=db,
                )
            self.assertIsNotNone(out.form_action)
            self.assertIsNotNone(out.form_fields)
            assert out.form_fields is not None
            self.assertEqual(out.form_fields["method"], "alipay.trade.page.pay")

            # M12: checkout 限流
            payment_checkout_mod.reset_payment_rate_limits()
            with (
                patch.object(config, "ALIPAY_CHECKOUT_RATE_LIMIT_PER_MINUTE", 1),
                patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
                patch.object(alipay_service, "get_alipay_client", return_value=self.client),
            ):
                payments_router_mod.create_alipay_checkout(
                    payload=AlipayCheckoutRequest(order_type="game", order_id=order.id),
                    request=req,
                    current_user=user,
                    db=db,
                )
                with self.assertRaises(AppError) as ctx:
                    payments_router_mod.create_alipay_checkout(
                        payload=AlipayCheckoutRequest(order_type="game", order_id=order.id),
                        request=req,
                        current_user=user,
                        db=db,
                    )
                self.assertEqual(ctx.exception.status_code, 429)

            # M12: sync 最小间隔缓存合并（短时间内不重复穿透支付宝）
            payment_checkout_mod.reset_payment_rate_limits()
            query_calls = 0

            class CountingQueryClient:
                def query_trade(self, **kwargs):
                    nonlocal query_calls
                    query_calls += 1
                    return AlipayTradeQueryResult(
                        exists=False,
                        paid=False,
                        out_trade_no=kwargs.get("out_trade_no"),
                        trade_no=None,
                        trade_status=None,
                        total_amount_cents=None,
                        buyer_logon_id=None,
                        code="40004",
                        msg="Business Failed",
                        sub_code="ACQ.TRADE_NOT_EXIST",
                    )

            with (
                patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
                patch.object(config, "ALIPAY_SYNC_MIN_INTERVAL_SECONDS", 5.0),
                patch.object(alipay_service, "get_alipay_client", return_value=CountingQueryClient()),
            ):
                r1 = payments_router_mod.sync_alipay_order(
                    order_type="game",
                    order_id=order.id,
                    background=BackgroundTasks(),
                    current_user=user,
                    db=db,
                )
                r2 = payments_router_mod.sync_alipay_order(
                    order_type="game",
                    order_id=order.id,
                    background=BackgroundTasks(),
                    current_user=user,
                    db=db,
                )
            self.assertEqual(query_calls, 1)
            self.assertEqual(r1.order_status, r2.order_status)

            # M6: 过期 pending 订单 sync 时自动本地过期取消并返回 cancelled
            payment_checkout_mod.reset_payment_rate_limits()
            overdue = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PENDING_PAYMENT.value,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=2),
            )
            with (
                patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
                patch.object(config, "ALIPAY_CLOSE_ON_CANCEL", False),
                patch.object(alipay_service, "get_alipay_client", return_value=CountingQueryClient()),
                patch.object(game_orders.service_accounts, "mark_wallet_balance_dirty"),
            ):
                sync_res = payments_router_mod.sync_alipay_order(
                    order_type="game",
                    order_id=overdue.id,
                    background=BackgroundTasks(),
                    current_user=user,
                    db=db,
                )
            self.assertFalse(sync_res.paid)
            self.assertEqual(sync_res.order_status, GameOrderStatus.CANCELLED.value)

            # M12: notify 超大包体直接 413 拒绝
            with patch.object(config, "ALIPAY_NOTIFY_MAX_BODY_BYTES", 1024):
                big_resp = payments_router_mod.alipay_notify(
                    background=BackgroundTasks(),
                    raw_body=b"a=1&" * 400,
                    db=db,
                )
            self.assertEqual(big_resp.status_code, 413)

    # --- M14: T+1 支付宝账单解析（ZIP + GBK CSV）与本地交叉核对 + 指标 ---

    def test_m14_t1_bill_zip_parsing_and_reconciliation_discrepancies(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            beijing_tz = timezone(timedelta(hours=8))
            paid_dt = datetime(2026, 12, 7, 14, 0, 0, tzinfo=beijing_tz).astimezone(timezone.utc)
            matched_order = self._seed_game_order(
                db, user, status=GameOrderStatus.GIFTED.value, price_cents=8100, created_at=paid_dt, paid_at=paid_dt
            )
            unpaid_local = self._seed_game_order(
                db, user, status=GameOrderStatus.CANCELLED.value, price_cents=5000, created_at=paid_dt
            )
            missing_in_bill = self._seed_game_order(
                db, user, status=GameOrderStatus.PAID.value, price_cents=3200, created_at=paid_dt, paid_at=paid_dt
            )

            otn_matched = build_out_trade_no("game", matched_order.id, matched_order.created_at)
            otn_unpaid = build_out_trade_no("game", unpaid_local.id, unpaid_local.created_at)

            csv_text = (
                "#支付宝业务明细查询\n"
                "支付宝交易号,商户订单号,业务类型,商品名称,创建时间,完成时间,订单金额（元）,商家实收（元）,退款批次号/请求号\n"
                f"202612070001\t,{otn_matched}\t,交易,ELDEN RING,2026-12-07 14:00:00,2026-12-07 14:00:05,81.00,81.00,\n"
                f"202612070002\t,{otn_unpaid}\t,交易,HADES,2026-12-07 15:00:00,2026-12-07 15:00:05,50.00,50.00,\n"
            )
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("2088_20261207_业务明细.csv", csv_text.encode("gb18030"))
                zf.writestr("2088_20261207_业务明细(汇总).csv", "汇总".encode("gb18030"))
            zip_bytes = buf.getvalue()

            parsed = parse_alipay_bill_csv_bytes(zip_bytes)
            self.assertEqual(len(parsed), 2)
            self.assertEqual(parsed[0].out_trade_no, otn_matched)
            self.assertEqual(parsed[0].amount_cents, 8100)

            class FakeBillClient:
                def query_bill_download_url(self, bill_date: str, *, bill_type: str = "trade"):
                    return AlipayBillDownloadResult(
                        available=True,
                        bill_date=bill_date,
                        bill_type=bill_type,
                        download_url="https://dwbillcenter.alipay.com/downloadBillFile.resource?token=abc",
                        code="10000",
                        msg="Success",
                    )

            with (
                patch.object(alipay_service, "get_alipay_client", return_value=FakeBillClient()),
                patch.object(alipay_service, "download_and_parse_bill_csv", return_value=parsed),
            ):
                summary = payment_lifecycle.reconcile_alipay_bill_for_date(db, "2026-12-07")

            self.assertTrue(summary.bill_available)
            self.assertEqual(summary.matched_count, 1)
            kinds = {d.kind for d in summary.discrepancies}
            self.assertIn("alipay_paid_local_unpaid", kinds)
            self.assertIn("local_paid_missing_in_bill", kinds)
            snap = metrics_registry.snapshot()
            self.assertGreaterEqual(snap["payments"].get("bill_reconcile_discrepancies", 0), 2)

    # --- M16: 社区奖励部分交付默认仅退未送达部分，超额/全额须 force + 显式原因 ---

    def test_m16_partially_delivered_award_order_refunds_undelivered_portion_by_default(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            # 共 3000 点（¥3.00）：1000 点已送达，2000 点失败未送达 -> 默认仅可退 200 分（¥2.00）
            order = self._seed_award_order(
                db,
                user,
                status=AwardOrderStatus.PARTIALLY_DELIVERED.value,
                price_cents=300,
                item_statuses=(
                    ("1", 1000, AwardOrderItemStatus.SENT.value),
                    ("2", 2000, AwardOrderItemStatus.FAILED.value),
                ),
                error="1 of 2 awards failed",
            )

            # 1. 非 force 下请求全额 300 分必须被拦截
            with self.assertRaises(AppError) as ctx:
                payment_lifecycle.refund_order(
                    db, "award", order, offline=True, force=False, refund_amount_cents=300
                )
            self.assertEqual(ctx.exception.code, "partial_delivery_refund_exceeds_undelivered")

            # 2. force=True 全额退款缺少显式原因必须被拦截
            with self.assertRaises(AppError) as ctx:
                payment_lifecycle.refund_order(
                    db, "award", order, offline=True, force=True, reason=""
                )
            self.assertEqual(ctx.exception.code, "refund_reason_required")

            # 3. 默认（非 force、不指定金额）仅退未送达的 200 分并返回构成
            captured_amounts: list[int] = []

            class RecordingRefundClient:
                def refund_trade(self, **kwargs):
                    captured_amounts.append(kwargs["refund_amount_cents"])
                    return AlipayRefundResult(
                        accepted=True,
                        fund_change=True,
                        out_trade_no=kwargs["out_trade_no"],
                        trade_no=kwargs.get("trade_no"),
                        out_request_no=kwargs["out_request_no"],
                        refund_fee_cents=kwargs["refund_amount_cents"],
                        gmt_refund_pay=None,
                        code="10000",
                        msg="Success",
                    )

            with (
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=RecordingRefundClient()),
                patch.object(payment_lifecycle.award_service, "mark_points_dirty"),
            ):
                outcome = payment_lifecycle.refund_order(db, "award", order, reason="退还失败项")

            self.assertEqual(captured_amounts, [200])
            self.assertEqual(outcome.refunded_cents, 200)
            self.assertIsNotNone(outcome.refund_breakdown)
            assert outcome.refund_breakdown is not None
            self.assertTrue(outcome.refund_breakdown.is_partial)
            self.assertEqual(outcome.refund_breakdown.delivered_points, 1000)
            self.assertEqual(outcome.refund_breakdown.undelivered_points, 2000)
            # M18: 原始 error 未被退款原因覆盖
            db.refresh(order)
            self.assertEqual(order.error, "1 of 2 awards failed")
            self.assertEqual(order.refund_reason, "退还失败项")

    # --- M17: GBK / GB18030 中文异步通知解析与按 charset 验签 ---

    def test_m17_gbk_chinese_notify_parses_and_verifies_signature(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(db, user, price_cents=8100)
            out_trade_no = build_out_trade_no("game", order.id, order.created_at)
            notify_params = {
                "app_id": self.client.settings.app_id,
                "seller_id": self.client.settings.seller_id,
                "out_trade_no": out_trade_no,
                "trade_no": "20261208GBK0001",
                "trade_status": "TRADE_SUCCESS",
                "total_amount": "81.00",
                "subject": "SteamNest 游戏赠送 艾尔登法环",
                "charset": "GBK",
                "sign_type": "RSA2",
            }
            unsigned = build_sign_content(notify_params, exclude_sign_type=True)
            notify_params["sign"] = self.alipay_signer.sign_text(unsigned, charset="GBK")
            raw_gbk_body = urlencode(notify_params, encoding="gb18030").encode("ascii")

            with (
                patch.object(alipay_service, "is_alipay_configured", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=self.client),
                patch.object(game_orders, "is_delivery_enabled", return_value=False),
                patch.object(game_orders.service_accounts, "mark_wallet_balance_dirty"),
            ):
                resp = payments_router_mod.alipay_notify(
                    background=BackgroundTasks(),
                    raw_body=raw_gbk_body,
                    db=db,
                    content_type="application/x-www-form-urlencoded; charset=GBK",
                )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.body, b"success")
            db.refresh(order)
            self.assertEqual(order.status, GameOrderStatus.PAID.value)

    # --- M18: refund_order 保留原始采购/交付失败错误，不覆盖 order.error ---

    def test_m18_refund_preserves_original_order_error(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.FAILED.value,
                error="purchase_price_changed: Steam final price 19800 > snapshot 10000",
            )
            with patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"):
                payment_lifecycle.refund_order(
                    db, "game", order, offline=True, reason="运营审核退款"
                )
            db.refresh(order)
            self.assertEqual(
                order.error,
                "purchase_price_changed: Steam final price 19800 > snapshot 10000",
            )
            self.assertEqual(order.refund_reason, "运营审核退款")

    # --- Claude CLI 复审补强测试（N1/N2/N6/N7/N8/N9/N12） ---

    def test_n1_n2_n12_refund_task_amount_sync_savepoint_and_offline_orphan_guard(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_award_order(
                db,
                user,
                status=AwardOrderStatus.PARTIALLY_DELIVERED.value,
                price_cents=300,
                item_statuses=(
                    ("1", 1000, AwardOrderItemStatus.SENT.value),
                    ("2", 2000, AwardOrderItemStatus.FAILED.value),
                ),
            )
            out_trade_no = build_out_trade_no("award", order.id, order.created_at)
            # N1: 已有任务金额 300，更新为部分退款金额 200 时必须同步更新 task.amount_cents
            payment_lifecycle._upsert_refund_task(
                db, "award", order,
                out_trade_no=out_trade_no, out_request_no="RFA1T1",
                payment_reference="2026120801", amount_cents=300,
                reason="first", force=False, commit=True,
            )
            updated_task = payment_lifecycle._upsert_refund_task(
                db, "award", order,
                out_trade_no=out_trade_no, out_request_no="RFA1T1",
                payment_reference="2026120801", amount_cents=200,
                reason="partial", force=False, commit=True,
            )
            self.assertEqual(updated_task.amount_cents, 200)

            # N2: 审计落库抛异常时，SAVEPOINT 隔离不得破坏外层退款终态提交
            order2 = self._seed_game_order(db, user, status=GameOrderStatus.PAID.value, price_cents=5000)

            def _boom_add(obj):
                if isinstance(obj, PaymentAuditLog):
                    raise RuntimeError("simulated audit table failure")
                return Session.add(db, obj)

            with (
                patch.object(db, "add", side_effect=_boom_add),
                patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"),
            ):
                outcome = payment_lifecycle.refund_order(
                    db, "game", order2, offline=True, reason="audit-fail-safe"
                )
            self.assertEqual(outcome.order_status, GameOrderStatus.REFUNDED.value)
            db.refresh(order2)
            self.assertEqual(order2.status, GameOrderStatus.REFUNDED.value)

            # N12: 线下退款在 refunding 崩溃后（refund_reference='offline:pending'），孤儿自愈绝不补建在线退款任务
            order3 = self._seed_game_order(
                db, user, status=GameOrderStatus.REFUNDING.value, price_cents=6000
            )
            order3.refund_reference = "offline:pending"
            order3.updated_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            db.commit()
            healed = payment_lifecycle._heal_orphan_refunding_orders(db, grace_seconds=60.0)
            self.assertEqual(healed, 0)
            task3 = db.scalar(
                select(RefundTask).where(
                    RefundTask.order_type == "game", RefundTask.order_id == order3.id
                )
            )
            self.assertIsNone(task3)

    def test_n6_n7_n8_n9_bill_utf8_redirect_subcode_and_overdue_sync_cache(self) -> None:
        # N6: UTF-8 账单正确解析；损坏/无合法表头的 CSV 抛异常而非静默返回空列表
        utf8_csv = (
            "支付宝交易号,商户订单号,业务类型,订单金额（元）\n"
            "2026120799,SNG1T1700000000,交易,81.00\n"
        ).encode("utf-8-sig")
        records = parse_alipay_bill_csv_bytes(utf8_csv)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].amount_cents, 8100)

        with self.assertRaises(alipay_service.AlipayError) as ctx:
            parse_alipay_bill_csv_bytes("坏列名A,坏列名B\n1,2\n".encode("utf-8"))
        self.assertEqual(ctx.exception.code, "alipay_bill_parse_error")

        # N7: 允许官方白名单 HTTPS 重定向，拒绝跳转到非白名单域名
        from app.framework.http_client import HttpResponse

        call_urls: list[str] = []

        def _fake_request(method, url, **kwargs):
            call_urls.append(url)
            if len(call_urls) == 1:
                return HttpResponse(
                    status=302,
                    headers={"location": "https://cdn.alipayobjects.com/bills/20261207.csv"},
                    body=b"",
                    url=url,
                )
            return HttpResponse(status=200, headers={}, body=utf8_csv, url=url)

        with patch.object(alipay_service.http_gateway, "request", side_effect=_fake_request):
            downloaded = alipay_service.download_and_parse_bill_csv(
                "https://dwbillcenter.alipay.com/download?token=1"
            )
        self.assertEqual(len(downloaded), 1)
        self.assertEqual(len(call_urls), 2)

        def _evil_redirect(method, url, **kwargs):
            return HttpResponse(
                status=302,
                headers={"location": "https://evil.example.com/bill.csv"},
                body=b"",
                url=url,
            )

        with patch.object(alipay_service.http_gateway, "request", side_effect=_evil_redirect):
            with self.assertRaises(alipay_service.AlipayError) as ctx:
                alipay_service.download_and_parse_bill_csv(
                    "https://dwbillcenter.alipay.com/download?token=1"
                )
            self.assertEqual(ctx.exception.code, "alipay_invalid_bill_url")

        # N8: 小写 isp.bill_not_exist 识别为 bill_available=False
        with patch.object(
            self.client,
            "_post_gateway_json",
            return_value={"code": "40004", "msg": "Business Failed", "sub_code": "isp.bill_not_exist"},
        ):
            bill_res = self.client.query_bill_download_url("2026-12-07")
        self.assertFalse(bill_res.available)

        # N9: 已过期订单即使在 sync 最小间隔缓存期内也绕过缓存并触发本地过期取消
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PENDING_PAYMENT.value,
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=30),
            )

            class UnpaidClient:
                def query_trade(self, **kwargs):
                    return AlipayTradeQueryResult(
                        exists=False,
                        paid=False,
                        out_trade_no=kwargs.get("out_trade_no"),
                        trade_no=None,
                        trade_status=None,
                        total_amount_cents=None,
                        buyer_logon_id=None,
                        code="40004",
                        msg="Business Failed",
                        sub_code="ACQ.TRADE_NOT_EXIST",
                    )

            payment_checkout_mod.reset_payment_rate_limits()
            with (
                patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
                patch.object(config, "ALIPAY_SYNC_MIN_INTERVAL_SECONDS", 60.0),
                patch.object(config, "ALIPAY_CLOSE_ON_CANCEL", False),
                patch.object(alipay_service, "get_alipay_client", return_value=UnpaidClient()),
                patch.object(game_orders.service_accounts, "mark_wallet_balance_dirty"),
            ):
                first = payments_router_mod.sync_alipay_order(
                    order_type="game",
                    order_id=order.id,
                    background=BackgroundTasks(),
                    current_user=user,
                    db=db,
                )
                self.assertEqual(first.order_status, GameOrderStatus.PENDING_PAYMENT.value)
                # 订单过期后立刻再次 sync，即使仍在 60s 缓存窗口内，必须绕过缓存并触发本地过期
                order.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                db.commit()
                second = payments_router_mod.sync_alipay_order(
                    order_type="game",
                    order_id=order.id,
                    background=BackgroundTasks(),
                    current_user=user,
                    db=db,
                )
            self.assertEqual(second.order_status, GameOrderStatus.CANCELLED.value)


if __name__ == "__main__":
    unittest.main()
