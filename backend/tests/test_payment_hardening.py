"""支付链路高危修复专项测试（覆盖 C1/C2 与 H1–H9）。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import BackgroundTasks
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.integrations import alipay as alipay_service
from app.domains.awards import orders as award_orders
from app.core import config
from app.core import database
from app.cli import game_cli
from app.domains.games import orders as game_orders
from app.domains.payments import lifecycle as payment_lifecycle
from app.integrations.alipay import (
    AlipayClient,
    AlipayError,
    AlipayRefundQueryResult,
    AlipayRefundResult,
    AlipaySettings,
    AlipayTradeQueryResult,
    build_out_trade_no,
    build_sign_content,
    extract_json_object_raw,
    format_time_expire,
    parse_alipay_beijing_time,
    validate_gateway_url,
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
from app.framework.http_client import HttpResponse
from app.core.models import AwardOrder, AwardOrderItem, GameOrder, RefundTask, SteamAccount, User
from app.routers import payments as payments_router_mod
from app.integrations.steam.http import SteamServiceError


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


class PaymentHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test_pay.db"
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

    def tearDown(self) -> None:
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
    ) -> GameOrder:
        now = created_at or datetime.now(timezone.utc)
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
            created_at=now,
            updated_at=now,
            expires_at=expires_at
            if expires_at is not None
            else (
                now + timedelta(minutes=15)
                if status == GameOrderStatus.PENDING_PAYMENT.value
                else None
            ),
            paid_at=now if status == GameOrderStatus.PAID.value else None,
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
        price_cents: int = 200,
        expires_at: datetime | None = None,
    ) -> AwardOrder:
        now = datetime.now(timezone.utc)
        order = AwardOrder(
            user_id=user.id,
            provider_steam_id="76561198000000001",
            provider_nickname="Provider",
            target_steam_id="76561198000000002",
            target_personaname="Buyer",
            currency="CNY",
            price_cents=price_cents,
            list_price_cents=price_cents,
            required_points=2000,
            status=status,
            created_at=now,
            updated_at=now,
            expires_at=expires_at
            if expires_at is not None
            else (
                now + timedelta(minutes=15)
                if status == AwardOrderStatus.PENDING_PAYMENT.value
                else None
            ),
            paid_at=now
            if status
            in (
                AwardOrderStatus.PAID.value,
                AwardOrderStatus.DELIVERING.value,
                AwardOrderStatus.DELIVERED.value,
                AwardOrderStatus.PARTIALLY_DELIVERED.value,
                AwardOrderStatus.FAILED.value,
            )
            else None,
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
        db.add(
            AwardOrderItem(
                order_id=order.id,
                reactionid="2",
                title="Heartwarming",
                points_cost=1000,
                status=AwardOrderItemStatus.PENDING.value,
            )
        )
        db.commit()
        db.refresh(order)
        return order

    # --- C1: 退款与履约互斥 ---

    def test_c1_refund_claims_refunding_and_blocks_concurrent_game_delivery(self) -> None:
        with self.SessionLocal() as db1:
            user = self._seed_user(db1)
            order = self._seed_game_order(
                db1, user, status=GameOrderStatus.PAID.value
            )
            order_id = order.id

        entered_refund = threading.Event()
        release_refund = threading.Event()

        class BlockingRefundClient:
            def refund_trade(self, **kwargs):
                entered_refund.set()
                release_refund.wait(timeout=5.0)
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

        refund_errors: list[Exception] = []

        def _do_refund() -> None:
            try:
                with self.SessionLocal() as db_r:
                    o = db_r.get(GameOrder, order_id)
                    assert o is not None
                    with (
                        patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                        patch.object(
                            alipay_service,
                            "get_alipay_client",
                            return_value=BlockingRefundClient(),
                        ),
                        patch.object(
                            payment_lifecycle.service_accounts,
                            "mark_wallet_balance_dirty",
                        ),
                    ):
                        payment_lifecycle.refund_order(db_r, "game", o)
            except Exception as exc:  # noqa: BLE001
                refund_errors.append(exc)

        t = threading.Thread(target=_do_refund)
        t.start()
        self.assertTrue(entered_refund.wait(timeout=5.0))

        # 退款网络调用在途期间，数据库状态已原子置为 refunding，履约和二次退款均必须被拒绝。
        with self.SessionLocal() as db2:
            fresh = db2.get(GameOrder, order_id)
            assert fresh is not None
            self.assertEqual(fresh.status, GameOrderStatus.REFUNDING.value)
            with self.assertRaises(SteamServiceError):
                game_orders.deliver_order(db2, fresh)
            with self.assertRaises(AppError) as ctx:
                payment_lifecycle.refund_order(db2, "game", fresh)
            self.assertEqual(ctx.exception.code, "refund_in_progress")

        release_refund.set()
        t.join(timeout=5.0)
        self.assertEqual(refund_errors, [])

        with self.SessionLocal() as db3:
            final = db3.get(GameOrder, order_id)
            assert final is not None
            self.assertEqual(final.status, GameOrderStatus.REFUNDED.value)
            self.assertIsNotNone(final.reservation_released_at)

    def test_c1_award_refund_invalidates_delivery_lease_and_blocks_claim(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_award_order(
                db, user, status=AwardOrderStatus.PAID.value
            )
            lease = award_orders._claim_delivery(db, order.id)
            self.assertIsNotNone(lease)
            assert lease is not None

            # 非 force 退款拒绝正在 delivering 的奖励订单
            with self.assertRaises(AppError) as ctx:
                payment_lifecycle.refund_order(db, "award", order, offline=True)
            self.assertEqual(ctx.exception.code, "order_delivering")

            # force=True 退款会清空 delivery_lease_token 并进入 refunded
            with patch.object(payment_lifecycle.award_service, "mark_points_dirty"):
                outcome = payment_lifecycle.refund_order(
                    db, "award", order, offline=True, force=True
                )
            self.assertEqual(outcome.order_status, AwardOrderStatus.REFUNDED.value)

            # 旧交付线程持有的 lease 写回必须被原子拒绝，绝不覆盖 refunded 状态
            wrote = award_orders._write_back_with_lease(
                db,
                order.id,
                lease,
                {
                    "status": AwardOrderStatus.DELIVERED.value,
                    "delivery_lease_token": None,
                },
            )
            self.assertFalse(wrote)
            db.refresh(order)
            self.assertEqual(order.status, AwardOrderStatus.REFUNDED.value)

    # --- C2: mark_paid 与 cancel/expire 并发防丢失更新 ---

    def test_c2_expire_and_cancel_cannot_overwrite_concurrent_mark_paid_game(self) -> None:
        past = datetime.now(timezone.utc) - timedelta(seconds=10)
        with self.SessionLocal() as db_seed:
            user = self._seed_user(db_seed)
            order = self._seed_game_order(
                db_seed,
                user,
                status=GameOrderStatus.PENDING_PAYMENT.value,
                expires_at=past,
            )
            order_id = order.id
            user_id = user.id

        # 会话 A 先加载旧快照，模拟维护任务/取消操作在 mark_paid 之前读到 pending_payment
        with self.SessionLocal() as db_paid, self.SessionLocal() as db_cancel:
            o_paid = db_paid.get(GameOrder, order_id)
            o_stale = db_cancel.get(GameOrder, order_id)
            assert o_paid is not None and o_stale is not None

            with patch.object(game_orders.service_accounts, "mark_wallet_balance_dirty"):
                # 实际付款时间早于 expires_at（在宽限内），mark_paid 成功入账
                game_orders.mark_paid(
                    db_paid,
                    o_paid,
                    "2026120722001400001",
                    deliver=False,
                    paid_at=past - timedelta(seconds=5),
                )

            # 过期扫描与用户取消均不得把 paid 覆盖回 cancelled
            self.assertEqual(game_orders.expire_pending_orders(db_cancel), 0)
            with self.assertRaises(SteamServiceError):
                game_orders.cancel_order(db_cancel, user_id, order_id)

            db_paid.refresh(o_paid)
            self.assertEqual(o_paid.status, GameOrderStatus.PAID.value)

    def test_c2_mark_paid_cannot_overwrite_cancelled_award_order(self) -> None:
        with self.SessionLocal() as db1, self.SessionLocal() as db2:
            user = self._seed_user(db1)
            order = self._seed_award_order(
                db1, user, status=AwardOrderStatus.PENDING_PAYMENT.value
            )
            stale = db2.get(AwardOrder, order.id)
            assert stale is not None

            with patch.object(award_orders.award_service, "mark_points_dirty"):
                award_orders.cancel_order(db1, user.id, order.id)

            with self.assertRaises(SteamServiceError) as ctx:
                award_orders.mark_paid(db2, stale, "2026120722001400002", deliver=False)
            self.assertEqual(ctx.exception.code, "order_cancelled")
            db1.refresh(order)
            self.assertEqual(order.status, AwardOrderStatus.CANCELLED.value)

    # --- H1 & H2: 网关强制验签、禁止重定向、域名白名单、拒绝重复 JSON key ---

    def test_h1_h2_gateway_signature_redirect_allowlist_and_duplicate_keys(self) -> None:
        # 1. 网关地址白名单校验
        with self.assertRaises(AlipayError) as ctx:
            validate_gateway_url("http://openapi.alipay.com/gateway.do", is_sandbox=False)
        self.assertEqual(ctx.exception.code, "alipay_invalid_gateway")
        with self.assertRaises(AlipayError):
            validate_gateway_url("https://evil.example.com/gateway.do", is_sandbox=True)
        with self.assertRaises(AlipayError):
            validate_gateway_url(
                "https://openapi-sandbox.dl.alipaydev.com/gateway.do", is_sandbox=False
            )

        # 2. 缺少 sign 的响应必须拒绝（不再静默放行）
        unsigned_resp = HttpResponse(
            status=200,
            headers={"content-type": "application/json;charset=utf-8"},
            body=b'{"alipay_trade_query_response":{"code":"10000","trade_status":"TRADE_SUCCESS"}}',
            url=self.client.settings.gateway_url,
        )
        with patch.object(
            alipay_service.http_gateway, "request", return_value=unsigned_resp
        ) as mocked_req:
            with self.assertRaises(AlipayError) as ctx:
                self.client.query_trade(out_trade_no="SNG1T100")
            self.assertEqual(ctx.exception.code, "alipay_missing_signature")
            self.assertIs(mocked_req.call_args.kwargs.get("follow_redirects"), False)

        # 3. 302 重定向响应必须拒绝
        redirect_resp = HttpResponse(
            status=302,
            headers={"location": "https://evil.example.com/fake"},
            body=b"",
            url=self.client.settings.gateway_url,
        )
        with patch.object(alipay_service.http_gateway, "request", return_value=redirect_resp):
            with self.assertRaises(AlipayError) as ctx:
                self.client.query_trade(out_trade_no="SNG1T100")
            self.assertEqual(ctx.exception.code, "alipay_unexpected_redirect")

        # 4. 重复顶层 key 绕过验签必须拒绝
        legit_inner = '{"code":"10000","trade_status":"WAIT_BUYER_PAY"}'
        forged_inner = '{"code":"10000","trade_status":"TRADE_SUCCESS","total_amount":"81.00"}'
        sign = self.alipay_signer.sign_text(legit_inner)
        dup_raw = (
            f'{{"alipay_trade_query_response":{legit_inner},'
            f'"alipay_trade_query_response":{forged_inner},"sign":"{sign}"}}'
        )
        self.assertIsNone(extract_json_object_raw(dup_raw, "alipay_trade_query_response"))
        dup_resp = HttpResponse(
            status=200,
            headers={"content-type": "application/json;charset=utf-8"},
            body=dup_raw.encode("utf-8"),
            url=self.client.settings.gateway_url,
        )
        with patch.object(alipay_service.http_gateway, "request", return_value=dup_resp):
            with self.assertRaises(AlipayError):
                self.client.query_trade(out_trade_no="SNG1T100")

        # 5. 字段名出现在字符串值中不会被误匹配
        tricky_raw = (
            f'{{"note":"\\"alipay_trade_query_response\\":{{\\"fake\\":1}}",'
            f'"alipay_trade_query_response":{legit_inner},"sign":"{sign}"}}'
        )
        self.assertEqual(
            extract_json_object_raw(tricky_raw, "alipay_trade_query_response"),
            legit_inner,
        )

    # --- H3: time_expire 严格对齐 + gmt_payment / 宽限期判定 ---

    def test_h3_time_expire_alignment_and_actual_payment_time_grace(self) -> None:
        # 剩余 10 秒时不再把支付宝 time_expire 延后到 +60s
        soon = datetime.now(timezone.utc) + timedelta(seconds=10)
        formatted = format_time_expire(soon)
        parsed_utc = parse_alipay_beijing_time(formatted)
        assert parsed_utc is not None
        self.assertAlmostEqual(
            parsed_utc.timestamp(),
            soon.replace(microsecond=0).timestamp(),
            delta=1.0,
        )

        # 按时付款但异步通知延迟到达，应按 gmt_payment 正常入账而非误退款
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            expired_2min_ago = datetime.now(timezone.utc) - timedelta(minutes=2)
            order = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PENDING_PAYMENT.value,
                expires_at=expired_2min_ago,
            )
            with patch.object(game_orders.service_accounts, "mark_wallet_balance_dirty"):
                paid = game_orders.mark_paid(
                    db,
                    order,
                    "2026120722001400003",
                    deliver=False,
                    paid_at=expired_2min_ago - timedelta(seconds=10),
                )
            self.assertEqual(paid.status, GameOrderStatus.PAID.value)

            # 真正超过 expires_at + grace 的付款才触发 order_expired
            order2 = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PENDING_PAYMENT.value,
                expires_at=expired_2min_ago,
            )
            with self.assertRaises(SteamServiceError) as ctx:
                game_orders.mark_paid(
                    db,
                    order2,
                    "2026120722001400004",
                    deliver=False,
                    paid_at=expired_2min_ago
                    + timedelta(seconds=config.ALIPAY_LATE_PAYMENT_GRACE_SECONDS + 30),
                )
            self.assertEqual(ctx.exception.code, "order_expired")

    # --- H4 & H5: 取消订单 sync 查单 + 退款失败持久化重试 + notify 非阻塞 ---

    def test_h4_refund_failure_persists_task_and_retries_to_completion(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(
                db, user, status=GameOrderStatus.PAID.value
            )

            class FlakyClient:
                def __init__(self) -> None:
                    self.calls = 0

                def refund_trade(self, **kwargs):
                    self.calls += 1
                    if self.calls == 1:
                        raise AlipayError("Gateway timeout", status_code=504)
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

            flaky = FlakyClient()
            with (
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=flaky),
                patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"),
            ):
                with self.assertRaises(AlipayError):
                    payment_lifecycle.refund_order(
                        db, "game", order, payment_reference="202612079999"
                    )

                db.refresh(order)
                self.assertEqual(order.status, GameOrderStatus.REFUNDING.value)
                self.assertEqual(order.payment_reference, "202612079999")
                self.assertTrue((order.refund_reference or "").startswith("RFG"))

                task = db.query(RefundTask).filter_by(order_type="game", order_id=order.id).one()
                self.assertEqual(task.status, RefundTaskStatus.PENDING.value)
                self.assertEqual(task.attempts, 1)
                self.assertEqual(task.payment_reference, "202612079999")

                # 模拟到达退避重试窗口
                task.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                db.commit()

                completed = payment_lifecycle.process_pending_refund_tasks(db)
                self.assertEqual(completed, 1)

                db.refresh(order)
                db.refresh(task)
                self.assertEqual(order.status, GameOrderStatus.REFUNDED.value)
                self.assertEqual(task.status, RefundTaskStatus.SUCCEEDED.value)
                self.assertIsNotNone(task.completed_at)

    def test_h4_h5_notify_sync_route_non_blocking_and_cancelled_sync_recovers_late_pay(self) -> None:
        # H5: notify 端点必须是同步 def，避免在事件循环中执行同步 DB 与验签
        self.assertFalse(inspect.iscoroutinefunction(payments_router_mod.alipay_notify))

        with self.SessionLocal() as db:
            user = self._seed_user(db)
            user_id = user.id
            cancelled_order = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.CANCELLED.value,
                expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )
            cancelled_id = cancelled_order.id
            cancelled_out_no = build_out_trade_no(
                "game", cancelled_order.id, cancelled_order.created_at
            )

        refund_calls: list[dict] = []

        class MockGatewayClient(AlipayClient):
            def query_trade(self, *, out_trade_no=None, trade_no=None):
                return AlipayTradeQueryResult(
                    exists=True,
                    paid=True,
                    out_trade_no=out_trade_no,
                    trade_no="2026120722001488888",
                    trade_status="TRADE_SUCCESS",
                    total_amount_cents=8100,
                    buyer_logon_id="buyer@example.com",
                    code="10000",
                    msg="Success",
                )

            def refund_trade(self, **kwargs):
                refund_calls.append(kwargs)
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

        mock_client = MockGatewayClient(self.client.settings)

        with (
            patch.object(config, "STEAM_PAYMENT_MODE", "alipay"),
            patch.object(alipay_service, "is_alipay_configured", return_value=True),
            patch.object(alipay_service, "is_alipay_enabled", return_value=True),
            patch.object(alipay_service, "get_alipay_client", return_value=mock_client),
            patch.object(payment_lifecycle, "SessionLocal", self.SessionLocal),
            patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"),
        ):
            # 1. 异步通知验签失败返回 400 failure
            with self.SessionLocal() as db:
                bad_bg = BackgroundTasks()
                bad_resp = payments_router_mod.alipay_notify(
                    background=bad_bg,
                    raw_body=urlencode({"out_trade_no": cancelled_out_no, "sign": "bad"}).encode("utf-8"),
                    db=db,
                )
                self.assertEqual(bad_resp.status_code, 400)
                self.assertEqual(bad_resp.body, b"failure")

            # 2. 晚到付款异步通知：立刻落库 refunding + RefundTask（路由内 0 次外部退款 HTTP），
            #    后台任务再执行真实退款，返回 200 success
            notify_params = {
                "app_id": self.client.settings.app_id,
                "seller_id": self.client.settings.seller_id,
                "out_trade_no": cancelled_out_no,
                "trade_no": "2026120722001488888",
                "trade_status": "TRADE_SUCCESS",
                "total_amount": "81.00",
                "sign_type": "RSA2",
            }
            notify_params["sign"] = self.alipay_signer.sign_text(
                build_sign_content(notify_params, exclude_sign_type=True)
            )
            with self.SessionLocal() as db:
                ok_bg = BackgroundTasks()
                ok_resp = payments_router_mod.alipay_notify(
                    background=ok_bg,
                    raw_body=urlencode(notify_params).encode("utf-8"),
                    db=db,
                )
                self.assertEqual(ok_resp.status_code, 200)
                self.assertEqual(ok_resp.body, b"success")
                # 路由返回前尚未执行同步退款 HTTP，订单已原子置为 refunding
                self.assertEqual(len(refund_calls), 0)
                mid = db.get(GameOrder, cancelled_id)
                assert mid is not None
                self.assertEqual(mid.status, GameOrderStatus.REFUNDING.value)

            # 执行排队的后台退款任务后完成原路退款
            self.assertEqual(len(ok_bg.tasks), 1)
            for bg_task in ok_bg.tasks:
                bg_task.func(*bg_task.args, **bg_task.kwargs)
            self.assertEqual(len(refund_calls), 1)
            with self.SessionLocal() as db_check:
                refreshed = db_check.get(GameOrder, cancelled_id)
                assert refreshed is not None
                self.assertEqual(refreshed.status, GameOrderStatus.REFUNDED.value)

            # 3. 另一笔已取消订单（未收到 notify）调用 /sync 时不再短路，查单发现晚付并自动退款
            with self.SessionLocal() as db_seed:
                user_obj = db_seed.get(User, user_id)
                assert user_obj is not None
                cancelled2 = self._seed_game_order(
                    db_seed,
                    user_obj,
                    status=GameOrderStatus.CANCELLED.value,
                    expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
                )
                sync_bg = BackgroundTasks()
                sync_out = payments_router_mod.sync_alipay_order(
                    order_type="game",
                    order_id=cancelled2.id,
                    background=sync_bg,
                    current_user=user_obj,
                    db=db_seed,
                )
                self.assertEqual(sync_out.order_status, GameOrderStatus.REFUNDED.value)
                self.assertEqual(len(refund_calls), 2)

    # --- H6: CLI 原子重置 & 禁止重置 purchased ---

    def test_h6_cli_atomic_reset_and_guards(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            o_purchased = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.PURCHASED.value,
            )
            o_purchasing = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.PURCHASING.value,
            )
            o_unconfirmed = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.UNCONFIRMED.value,
            )
            o_failed = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.PAID.value,
                purchase_status=GamePurchaseStatus.FAILED.value,
            )

        with patch.object(game_cli, "SessionLocal", self.SessionLocal):
            # 严禁重置 purchased / purchasing / unconfirmed（reset_purchase 仅允许 failed/dry_run）
            self.assertEqual(game_cli.reset_purchase(o_purchased.id), 1)
            self.assertEqual(game_cli.reset_purchase(o_purchasing.id), 1)
            self.assertEqual(game_cli.reset_purchase(o_unconfirmed.id), 1)
            self.assertEqual(game_cli.reset_purchase(o_failed.id), 0)

            # clear_unconfirmed 必须显式 confirm_not_charged=True
            self.assertEqual(game_cli.clear_unconfirmed(o_unconfirmed.id), 1)
            self.assertEqual(
                game_cli.clear_unconfirmed(o_unconfirmed.id, confirm_not_charged=True),
                0,
            )
            # 对 purchasing 调用 clear_unconfirmed 必须拒绝
            self.assertEqual(
                game_cli.clear_unconfirmed(o_purchasing.id, confirm_not_charged=True),
                1,
            )

    # --- H7: 沙箱交付护栏 ---

    def test_h7_sandbox_blocks_real_delivery_and_startup_validation(self) -> None:
        with (
            patch.object(alipay_service, "is_alipay_enabled", return_value=True),
            patch.object(config, "ALIPAY_GATEWAY_URL", "https://openapi-sandbox.dl.alipaydev.com/gateway.do"),
            patch.object(config, "ALIPAY_IS_SANDBOX", True),
            patch.object(config, "STEAM_GAME_DELIVERY_ENABLED", True),
            patch.object(config, "STEAM_AWARD_DELIVERY_ENABLED", True),
            patch.object(config, "STEAM_ALLOW_SANDBOX_REAL_DELIVERY", False),
        ):
            self.assertFalse(game_orders.is_delivery_enabled())
            self.assertFalse(award_orders.is_delivery_enabled())
            with self.assertRaises(RuntimeError):
                alipay_service.validate_payment_runtime_config()

        with (
            patch.object(alipay_service, "is_alipay_enabled", return_value=True),
            patch.object(config, "ALIPAY_GATEWAY_URL", "https://openapi-sandbox.dl.alipaydev.com/gateway.do"),
            patch.object(config, "ALIPAY_IS_SANDBOX", True),
            patch.object(config, "STEAM_GAME_DELIVERY_ENABLED", True),
            patch.object(config, "STEAM_AWARD_DELIVERY_ENABLED", False),
            patch.object(config, "STEAM_ALLOW_SANDBOX_REAL_DELIVERY", True),
        ):
            self.assertTrue(game_orders.is_delivery_enabled())
            alipay_service.validate_payment_runtime_config()

    # --- H8: SQLite 单进程护栏 + 数据库级唯一待支付约束 ---

    def test_h8_sqlite_single_process_guard_and_pending_award_unique_index(self) -> None:
        with (
            patch.object(database, "DATABASE_URL", f"sqlite:///{self.db_path}"),
            patch.dict(os.environ, {"WEB_CONCURRENCY": "2"}),
        ):
            with self.assertRaises(RuntimeError):
                database.acquire_sqlite_single_process_lock()

        with (
            patch.object(database, "DATABASE_URL", f"sqlite:///{self.db_path}"),
            patch.dict(os.environ, {"WEB_CONCURRENCY": "1", "UVICORN_WORKERS": "1"}),
        ):
            database.acquire_sqlite_single_process_lock()
            try:
                # 同一 SQLite 文件锁被占用时，第二次获取必须失败
                saved = database._sqlite_process_lock_handle
                try:
                    database._sqlite_process_lock_handle = None
                    with self.assertRaises(RuntimeError):
                        database.acquire_sqlite_single_process_lock()
                finally:
                    database._sqlite_process_lock_handle = saved
            finally:
                database.release_sqlite_single_process_lock()

        # 数据库级唯一索引防止同一用户并发产生两笔 pending_payment 社区奖励订单
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            self._seed_award_order(db, user, status=AwardOrderStatus.PENDING_PAYMENT.value)
            with self.assertRaises(IntegrityError):
                self._seed_award_order(db, user, status=AwardOrderStatus.PENDING_PAYMENT.value)
            db.rollback()

    # --- H9: 奖励交付心跳续租与租约丢失中止 ---

    def test_h9_award_delivery_heartbeat_and_lease_loss_stops_dispatch(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_award_order(
                db, user, status=AwardOrderStatus.PAID.value
            )
            lease = award_orders._claim_delivery(db, order.id)
            assert lease is not None
            db.refresh(order)
            initial_updated = order.updated_at

            # 心跳定期刷新 updated_at
            with award_orders._DeliveryHeartbeat(
                self.engine, order.id, lease, interval_seconds=0.05
            ) as hb:
                time.sleep(0.18)
                self.assertFalse(hb.lease_lost.is_set())
                db.refresh(order)
                self.assertGreater(order.updated_at, initial_updated)

                # 模拟租约被外部清空/抢占：心跳立即感知并置位 lease_lost
                with self.SessionLocal() as db_other:
                    o2 = db_other.get(AwardOrder, order.id)
                    assert o2 is not None
                    o2.delivery_lease_token = "other-worker-token"
                    db_other.commit()

                self.assertTrue(hb.lease_lost.wait(timeout=1.0))

            # 租约丢失时 _run_delivery_pool 不再派发任何 AddReaction
            lease_lost = threading.Event()
            lease_lost.set()
            with patch.object(
                award_orders.award_service,
                "add_reaction",
                side_effect=AssertionError("must not call add_reaction after lease lost"),
            ):
                calls, failed = award_orders._run_delivery_pool(
                    object(),  # type: ignore[arg-type]
                    "76561198000000002",
                    list(order.items),
                    datetime.now(timezone.utc),
                    lease_lost=lease_lost,
                )
            self.assertEqual(calls, 0)
            self.assertEqual(failed, 0)

    # --- Claude CLI 复审 P0 回归测试（C1 奖励 retry/reconcile 互斥 + H4 原子 task/孤儿自愈/取消主动对账） ---

    def test_c1_award_retry_and_reconcile_cannot_overwrite_refunding(self) -> None:
        with self.SessionLocal() as db1, self.SessionLocal() as db2:
            user = self._seed_user(db1)
            order = self._seed_award_order(
                db1, user, status=AwardOrderStatus.FAILED.value
            )
            order_id = order.id
            user_id = user.id

            # 1. reconcile_order 在锁外查询 Steam 期间，另一会话并发将该订单推进至 refunding
            def _fake_fetch_reactions(_account, _target, force=True):
                with self.SessionLocal() as db_ref:
                    o_ref = db_ref.get(AwardOrder, order_id)
                    assert o_ref is not None
                    with patch.object(payment_lifecycle.award_service, "mark_points_dirty"):
                        payment_lifecycle._claim_refund_state(
                            db_ref,
                            "award",
                            o_ref,
                            force=False,
                            allow_resume_refunding=False,
                            offline=True,
                            out_trade_no=build_out_trade_no("award", o_ref.id, o_ref.created_at),
                            out_request_no="RFA1T1",
                            amount_cents=o_ref.price_cents,
                            clean_reason="concurrent refund",
                            payment_reference=None,
                        )
                return {"1", "2"}

            with (
                patch.object(award_orders, "_require_order_provider", return_value=object()),
                patch.object(
                    award_orders.award_service,
                    "fetch_target_reactions",
                    side_effect=_fake_fetch_reactions,
                ),
                patch.object(award_orders.award_service, "update_target_reactions_cache"),
            ):
                reconciled = award_orders.reconcile_order(db1, order)
                self.assertEqual(reconciled.status, AwardOrderStatus.REFUNDING.value)

            # 2. retry_delivery 异步路径面对已进入 refunding 的订单必须拒绝，绝不覆盖回 paid
            with (
                patch.object(award_orders, "is_delivery_enabled", return_value=True),
                patch.object(award_orders, "_async_delivery_enabled", return_value=True),
                patch.object(award_orders, "dispatch_delivery") as mocked_dispatch,
            ):
                with self.assertRaises(SteamServiceError):
                    award_orders.retry_delivery(db2, user_id, order_id)
                mocked_dispatch.assert_not_called()

            db1.refresh(order)
            self.assertEqual(order.status, AwardOrderStatus.REFUNDING.value)

    def test_h4_client_init_error_keeps_atomic_task_and_orphan_refunding_self_heals(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order1 = self._seed_game_order(db, user, status=GameOrderStatus.PAID.value)

            # 1. get_alipay_client() 失败也在 try 内：refunding 与 RefundTask 同事务落库并记录错误
            with (
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(
                    alipay_service,
                    "get_alipay_client",
                    side_effect=AlipayError("Invalid private key", status_code=500),
                ),
            ):
                with self.assertRaises(AlipayError):
                    payment_lifecycle.refund_order(db, "game", order1)

            db.refresh(order1)
            self.assertEqual(order1.status, GameOrderStatus.REFUNDING.value)
            task1 = db.query(RefundTask).filter_by(order_type="game", order_id=order1.id).one()
            self.assertEqual(task1.status, RefundTaskStatus.PENDING.value)
            self.assertEqual(task1.attempts, 1)
            self.assertIn("Invalid private key", task1.last_error or "")

            # 2. 模拟极端异常留下的“无 RefundTask 孤儿 refunding 订单”，维护任务自动自愈并完成退款
            order2 = self._seed_game_order(db, user, status=GameOrderStatus.REFUNDING.value)
            order2.updated_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            db.commit()

            class OkRefundClient:
                def refund_trade(self, **kwargs):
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
                patch.object(alipay_service, "get_alipay_client", return_value=OkRefundClient()),
                patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"),
            ):
                completed = payment_lifecycle.process_pending_refund_tasks(db)
                self.assertGreaterEqual(completed, 1)
                db.refresh(order2)
                self.assertEqual(order2.status, GameOrderStatus.REFUNDED.value)

                # 3. 已退款订单上若存在残留 PENDING task，再次幂等调用 refund_order 会顺带关闭该 task
                task2 = db.query(RefundTask).filter_by(order_type="game", order_id=order2.id).one()
                task2.status = RefundTaskStatus.PENDING.value
                db.commit()
                outcome = payment_lifecycle.refund_order(db, "game", order2)
                self.assertTrue(outcome.already_refunded)
                db.refresh(task2)
                self.assertEqual(task2.status, RefundTaskStatus.SUCCEEDED.value)

    def test_h4_reconcile_recent_cancelled_orders_auto_refunds_missed_notify(self) -> None:
        with self.SessionLocal() as db:
            user = self._seed_user(db)
            order = self._seed_game_order(
                db,
                user,
                status=GameOrderStatus.CANCELLED.value,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=30),
            )

            class LatePaidClient:
                def query_trade(self, *, out_trade_no=None, trade_no=None):
                    return AlipayTradeQueryResult(
                        exists=True,
                        paid=True,
                        out_trade_no=out_trade_no,
                        trade_no="2026120822001477777",
                        trade_status="TRADE_SUCCESS",
                        total_amount_cents=8100,
                        buyer_logon_id="buyer@example.com",
                        code="10000",
                        msg="Success",
                    )

                def refund_trade(self, **kwargs):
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

            payment_lifecycle.app_cache.clear()
            with (
                patch.object(alipay_service, "is_alipay_enabled", return_value=True),
                patch.object(alipay_service, "get_alipay_client", return_value=LatePaidClient()),
                patch.object(payment_lifecycle.service_accounts, "mark_wallet_balance_dirty"),
            ):
                refunded_count = payment_lifecycle.reconcile_recent_cancelled_orders_once(db)
                self.assertEqual(refunded_count, 1)
                db.refresh(order)
                self.assertEqual(order.status, GameOrderStatus.REFUNDED.value)
                self.assertEqual(order.payment_reference, "2026120822001477777")


if __name__ == "__main__":
    unittest.main()
