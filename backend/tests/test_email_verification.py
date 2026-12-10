"""注册邮箱验证与统一邮箱基础设施单元测试。

覆盖：
1. 注册发码 -> 校验建号 -> 登录 -> /auth/me（含 Token 缓存命中）完整闭环
2. 必填校验、邮箱去重、用户名冲突不误消耗验证码、输错超次、过期、重放、重发覆盖旧码、冷却保护
3. 老用户（email=NULL）登录兼容与 AUTH_EMAIL_VERIFICATION_REQUIRED=false 降级兼容
4. QQ SMTP 发信（From 强制一致）、异常脱敏不泄露授权码、默认不设限（daily_limit=0）与限额开启校验
5. 服务账号邮箱解析：一期全部回落默认邮箱；二期单账号独立配置与多邮箱发信池切源
6. SQLite 存量 users 表增量迁移、后台验证码过期清理任务、管理后台脱敏观测接口 /admin/mail/status
"""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
import smtplib
import sys
import tempfile
import unittest
from unittest.mock import patch

from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from starlette.requests import Request

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core import config
from app.core import database
from app.domains.account import email_verification
from app.infra.mail import accounts as mail_accounts
from app.infra.mail import sender as mail_service
from app.integrations.steam import accounts as service_accounts
from app.core.dependencies import admin_auth_service, user_auth_service
from app.core.domain_types import EmailVerificationStatus, MailMode
from app.framework.cache import app_cache
from app.framework.contracts import AppError
from app.core.models import AdminUser, EmailVerificationCode, MailDailyQuota, User
from app.routers import admin_console, auth as auth_router
from app.core.schemas import Credentials, EmailCodeRequest, RegisterRequest
from app.core.security import hash_password, utc_now


def _make_request(
    *,
    client_host: str = "127.0.0.1",
    headers: dict[str, str] | None = None,
) -> Request:
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/auth/register/email-code",
        "headers": raw_headers,
        "client": (client_host, 50000),
    }
    return Request(scope)


def _extract_6digit_code(body: str) -> str:
    match = re.search(r"(\d{6})", body)
    assert match is not None, f"No 6-digit code found in body: {body!r}"
    return match.group(1)


class EmailVerificationTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_email.db"
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            connect_args={"check_same_thread": False},
        )
        database.Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine,
            class_=Session,
            autoflush=False,
            expire_on_commit=False,
        )

        app_cache.clear()
        mail_service.reset_sender_throttle_state()
        service_accounts.clear_config_cache()

        self._config_backup = {
            "AUTH_EMAIL_VERIFICATION_REQUIRED": config.AUTH_EMAIL_VERIFICATION_REQUIRED,
            "EMAIL_CODE_TTL_SECONDS": config.EMAIL_CODE_TTL_SECONDS,
            "EMAIL_CODE_COOLDOWN_SECONDS": config.EMAIL_CODE_COOLDOWN_SECONDS,
            "EMAIL_CODE_MAX_ATTEMPTS": config.EMAIL_CODE_MAX_ATTEMPTS,
            "EMAIL_CODE_DAILY_LIMIT_PER_EMAIL": config.EMAIL_CODE_DAILY_LIMIT_PER_EMAIL,
            "EMAIL_CODE_HOURLY_LIMIT_PER_IP": config.EMAIL_CODE_HOURLY_LIMIT_PER_IP,
            "EMAIL_CODE_RETENTION_DAYS": config.EMAIL_CODE_RETENTION_DAYS,
            "TRUST_PROXY_HEADERS": config.TRUST_PROXY_HEADERS,
            "MAIL_MODE": config.MAIL_MODE,
            "MAIL_SMTP_MIN_INTERVAL_SECONDS": config.MAIL_SMTP_MIN_INTERVAL_SECONDS,
            "MAIL_ERROR_COOLDOWN_SECONDS": config.MAIL_ERROR_COOLDOWN_SECONDS,
            "MAIL_DEFAULT_ADDRESS": config.MAIL_DEFAULT_ADDRESS,
            "MAIL_DEFAULT_AUTH_CODE": config.MAIL_DEFAULT_AUTH_CODE,
            "MAIL_DEFAULT_FROM_NAME": config.MAIL_DEFAULT_FROM_NAME,
            "MAIL_DEFAULT_SMTP_HOST": config.MAIL_DEFAULT_SMTP_HOST,
            "MAIL_DEFAULT_SMTP_PORT": config.MAIL_DEFAULT_SMTP_PORT,
            "MAIL_DEFAULT_SMTP_SECURITY": config.MAIL_DEFAULT_SMTP_SECURITY,
            "MAIL_DEFAULT_DAILY_LIMIT": config.MAIL_DEFAULT_DAILY_LIMIT,
            "MAIL_DEFAULT_IMAP_HOST": config.MAIL_DEFAULT_IMAP_HOST,
            "MAIL_DEFAULT_IMAP_PORT": config.MAIL_DEFAULT_IMAP_PORT,
            "STEAM_SERVICE_MAIL_ADDRESS": config.STEAM_SERVICE_MAIL_ADDRESS,
            "STEAM_SERVICE_MAIL_AUTH_CODE": config.STEAM_SERVICE_MAIL_AUTH_CODE,
            "STEAM_SERVICE_MAIL_ALLOW_OUTBOUND": config.STEAM_SERVICE_MAIL_ALLOW_OUTBOUND,
            "STEAM_SERVICE_MAIL_DAILY_LIMIT": config.STEAM_SERVICE_MAIL_DAILY_LIMIT,
        }

        config.AUTH_EMAIL_VERIFICATION_REQUIRED = True
        config.EMAIL_CODE_TTL_SECONDS = 600
        config.EMAIL_CODE_COOLDOWN_SECONDS = 60
        config.EMAIL_CODE_MAX_ATTEMPTS = 5
        config.EMAIL_CODE_DAILY_LIMIT_PER_EMAIL = 0
        config.EMAIL_CODE_HOURLY_LIMIT_PER_IP = 0
        config.EMAIL_CODE_RETENTION_DAYS = 7
        config.TRUST_PROXY_HEADERS = False
        config.MAIL_MODE = MailMode.SMTP.value
        config.MAIL_SMTP_MIN_INTERVAL_SECONDS = 0
        config.MAIL_ERROR_COOLDOWN_SECONDS = 0
        config.MAIL_DEFAULT_ADDRESS = "register_sender@qq.com"
        config.MAIL_DEFAULT_AUTH_CODE = "secret-qq-auth-code-16"
        config.MAIL_DEFAULT_FROM_NAME = "SteamNest"
        config.MAIL_DEFAULT_SMTP_HOST = "smtp.qq.com"
        config.MAIL_DEFAULT_SMTP_PORT = 465
        config.MAIL_DEFAULT_SMTP_SECURITY = "ssl"
        config.MAIL_DEFAULT_DAILY_LIMIT = 0
        config.MAIL_DEFAULT_IMAP_HOST = "imap.qq.com"
        config.MAIL_DEFAULT_IMAP_PORT = 993
        config.STEAM_SERVICE_MAIL_ADDRESS = ""
        config.STEAM_SERVICE_MAIL_AUTH_CODE = ""
        config.STEAM_SERVICE_MAIL_ALLOW_OUTBOUND = False
        config.STEAM_SERVICE_MAIL_DAILY_LIMIT = 0

        self.sent_messages: list[tuple[mail_accounts.MailAccount, str, str, str]] = []

    def tearDown(self) -> None:
        for key, value in self._config_backup.items():
            setattr(config, key, value)
        app_cache.clear()
        mail_service.reset_sender_throttle_state()
        service_accounts.clear_config_cache()
        self.engine.dispose()
        self._tmpdir.cleanup()

    def _capture_send(
        self,
        mailbox: mail_accounts.MailAccount,
        *,
        to_address: str,
        subject: str,
        body_text: str,
        console_note: str | None = None,
    ) -> None:
        self.sent_messages.append((mailbox, to_address, subject, body_text))


class RegistrationEmailVerificationTests(EmailVerificationTestBase):
    def test_full_registration_flow_and_me_cache_returns_email(self) -> None:
        cfg = auth_router.auth_config()
        self.assertEqual(
            cfg.model_dump(),
            {
                "email_verification_required": True,
                "code_length": 6,
                "code_ttl_seconds": 600,
                "cooldown_seconds": 60,
            },
        )

        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            send_out = auth_router.send_register_email_code(
                EmailCodeRequest(email="  PlayerOne@QQ.COM  "),
                _make_request(),
                db=db,
            )
        self.assertEqual(send_out.email, "playerone@qq.com")
        self.assertEqual(len(self.sent_messages), 1)

        mailbox, to_addr, _subject, body = self.sent_messages[0]
        self.assertEqual(mailbox.address, "register_sender@qq.com")
        self.assertEqual(to_addr, "playerone@qq.com")
        code = _extract_6digit_code(body)

        # 数据库内仅存哈希，不存明文验证码，且记录日发信统计。
        with self.SessionLocal() as db:
            row = db.scalar(select(EmailVerificationCode))
            assert row is not None
            self.assertEqual(row.status, EmailVerificationStatus.ACTIVE.value)
            self.assertNotEqual(row.code_hash, code)
            self.assertNotIn(code, row.code_hash)
            quota = db.scalar(select(MailDailyQuota))
            assert quota is not None
            self.assertEqual(quota.sender_address, "register_sender@qq.com")
            self.assertEqual(quota.sent_count, 1)

        with self.SessionLocal() as db:
            user = auth_router.register(
                RegisterRequest(
                    username="player_one",
                    password="StrongPassword123",
                    email="PLAYERONE@qq.com",
                    verification_code=code,
                ),
                db=db,
            )
        self.assertEqual(user.username, "player_one")
        self.assertEqual(user.email, "playerone@qq.com")
        self.assertIsNotNone(user.email_verified_at)

        # 登录并连续两次鉴权 + 调用 /auth/me（第二次命中 TokenAuthService 轻量缓存），仍应返回完整 email。
        with self.SessionLocal() as db:
            token_out = auth_router.login(
                Credentials(username="player_one", password="StrongPassword123"),
                db=db,
            )
            creds = HTTPAuthorizationCredentials(
                scheme="Bearer", credentials=token_out.access_token
            )
            for _ in range(2):
                principal = user_auth_service.resolve_principal(creds, db)
                me_out = auth_router.me(current_user=principal, db=db)
                self.assertEqual(me_out.email, "playerone@qq.com")
                self.assertIsNotNone(me_out.email_verified_at)

        # 已注册邮箱不能再次请求验证码，也不应触发发信。
        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            with self.assertRaises(AppError) as ctx:
                auth_router.send_register_email_code(
                    EmailCodeRequest(email="playerone@qq.com"),
                    _make_request(),
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "email_already_registered")
        self.assertEqual(len(self.sent_messages), 1)

    def test_requires_email_and_code_when_enabled(self) -> None:
        with self.SessionLocal() as db:
            with self.assertRaises(AppError) as ctx:
                auth_router.register(
                    RegisterRequest(username="alice_1", password="StrongPassword123"),
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "email_verification_required")

    def test_username_conflict_does_not_burn_valid_code(self) -> None:
        with self.SessionLocal() as db:
            db.add(User(username="taken_name", password_hash=hash_password("StrongPassword123")))
            db.commit()

        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            auth_router.send_register_email_code(
                EmailCodeRequest(email="u2@qq.com"),
                _make_request(),
                db=db,
            )
        code = _extract_6digit_code(self.sent_messages[0][3])

        with self.SessionLocal() as db:
            with self.assertRaises(AppError) as ctx:
                auth_router.register(
                    RegisterRequest(
                        username="taken_name",
                        password="StrongPassword123",
                        email="u2@qq.com",
                        verification_code=code,
                    ),
                    db=db,
                )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "username_already_exists")

        # 换一个可用用户名后，同一个验证码依然能正常完成注册。
        with self.SessionLocal() as db:
            user = auth_router.register(
                RegisterRequest(
                    username="fresh_name",
                    password="StrongPassword123",
                    email="u2@qq.com",
                    verification_code=code,
                ),
                db=db,
            )
            self.assertEqual(user.username, "fresh_name")
            self.assertEqual(user.email, "u2@qq.com")

        # 已注册邮箱不能用同一验证码重放。
        with self.SessionLocal() as db:
            with self.assertRaises(AppError) as replay_ctx:
                auth_router.register(
                    RegisterRequest(
                        username="another_name",
                        password="StrongPassword123",
                        email="u2@qq.com",
                        verification_code=code,
                    ),
                    db=db,
                )
        self.assertEqual(replay_ctx.exception.status_code, 409)
        self.assertEqual(replay_ctx.exception.code, "email_already_registered")

    def test_wrong_attempts_exhaust_and_expire_code(self) -> None:
        config.EMAIL_CODE_MAX_ATTEMPTS = 2
        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            auth_router.send_register_email_code(
                EmailCodeRequest(email="u3@qq.com"),
                _make_request(),
                db=db,
            )
        real_code = _extract_6digit_code(self.sent_messages[0][3])
        wrong_code = "000000" if real_code != "000000" else "999999"

        with self.SessionLocal() as db:
            with self.assertRaises(AppError) as first:
                auth_router.register(
                    RegisterRequest(
                        username="user_three",
                        password="StrongPassword123",
                        email="u3@qq.com",
                        verification_code=wrong_code,
                    ),
                    db=db,
                )
        self.assertEqual(first.exception.status_code, 400)
        self.assertEqual(first.exception.code, "email_code_invalid")
        self.assertEqual((first.exception.params or {}).get("remaining_attempts"), 1)

        with self.SessionLocal() as db:
            with self.assertRaises(AppError) as second:
                auth_router.register(
                    RegisterRequest(
                        username="user_three",
                        password="StrongPassword123",
                        email="u3@qq.com",
                        verification_code=wrong_code,
                    ),
                    db=db,
                )
        self.assertEqual(second.exception.status_code, 429)
        self.assertEqual(second.exception.code, "email_code_too_many_attempts")

        # 即使之后输入正确验证码，因为已作废也必须拒绝。
        with self.SessionLocal() as db:
            with self.assertRaises(AppError) as third:
                auth_router.register(
                    RegisterRequest(
                        username="user_three",
                        password="StrongPassword123",
                        email="u3@qq.com",
                        verification_code=real_code,
                    ),
                    db=db,
                )
        self.assertEqual(third.exception.status_code, 400)
        self.assertEqual(third.exception.code, "email_code_invalid_or_expired")

    def test_cooldown_and_resend_supersedes_previous_code(self) -> None:
        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            auth_router.send_register_email_code(
                EmailCodeRequest(email="u4@qq.com"),
                _make_request(),
                db=db,
            )
            with self.assertRaises(AppError) as too_fast:
                auth_router.send_register_email_code(
                    EmailCodeRequest(email="u4@qq.com"),
                    _make_request(),
                    db=db,
                )
        self.assertEqual(too_fast.exception.status_code, 429)
        self.assertEqual(too_fast.exception.code, "email_code_cooldown")
        self.assertGreaterEqual((too_fast.exception.params or {}).get("retry_after_seconds", 0), 1)

        first_code = _extract_6digit_code(self.sent_messages[0][3])

        # 把首条记录创建时间调回 2 分钟前以通过冷却，再重发一次。
        with self.SessionLocal() as db:
            row = db.scalar(select(EmailVerificationCode))
            assert row is not None
            row.created_at = utc_now() - timedelta(minutes=2)
            db.commit()

        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            auth_router.send_register_email_code(
                EmailCodeRequest(email="u4@qq.com"),
                _make_request(),
                db=db,
            )
        second_code = _extract_6digit_code(self.sent_messages[1][3])

        if first_code != second_code:
            with self.SessionLocal() as db:
                with self.assertRaises(AppError) as old_err:
                    auth_router.register(
                        RegisterRequest(
                            username="user_four",
                            password="StrongPassword123",
                            email="u4@qq.com",
                            verification_code=first_code,
                        ),
                        db=db,
                    )
            self.assertEqual(old_err.exception.status_code, 400)

        with self.SessionLocal() as db:
            user = auth_router.register(
                RegisterRequest(
                    username="user_four",
                    password="StrongPassword123",
                    email="u4@qq.com",
                    verification_code=second_code,
                ),
                db=db,
            )
            self.assertEqual(user.email, "u4@qq.com")

    def test_legacy_user_without_email_and_optional_mode(self) -> None:
        with self.SessionLocal() as db:
            db.add(User(username="legacy_user", password_hash=hash_password("StrongPassword123")))
            db.commit()

            token_out = auth_router.login(
                Credentials(username="legacy_user", password="StrongPassword123"),
                db=db,
            )
            principal = user_auth_service.resolve_principal(
                HTTPAuthorizationCredentials(scheme="Bearer", credentials=token_out.access_token),
                db,
            )
            me_out = auth_router.me(current_user=principal, db=db)
            self.assertIsNone(me_out.email)

        # 关闭强制邮箱验证时兼容旧的无邮箱注册。
        config.AUTH_EMAIL_VERIFICATION_REQUIRED = False
        with self.SessionLocal() as db:
            user = auth_router.register(
                RegisterRequest(username="no_email_user", password="StrongPassword123"),
                db=db,
            )
            self.assertIsNone(user.email)


class MailboxAndQuotaTests(EmailVerificationTestBase):
    def test_unlimited_by_default_and_enforced_when_limit_configured(self) -> None:
        config.MAIL_DEFAULT_DAILY_LIMIT = 0
        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            for idx in range(3):
                out = auth_router.send_register_email_code(
                    EmailCodeRequest(email=f"unlimited{idx}@qq.com"),
                    _make_request(),
                    db=db,
                )
                self.assertEqual(out.email, f"unlimited{idx}@qq.com")

        # 开启日配额为 3 后，第 4 封应被拦截。
        config.MAIL_DEFAULT_DAILY_LIMIT = 3
        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            with self.assertRaises(AppError) as blocked:
                auth_router.send_register_email_code(
                    EmailCodeRequest(email="blocked@qq.com"),
                    _make_request(),
                    db=db,
                )
        self.assertEqual(blocked.exception.status_code, 503)
        self.assertEqual(blocked.exception.code, "mail_daily_quota_exceeded")

    def test_smtp_auth_error_sanitizes_secret_and_does_not_cooldown_user(self) -> None:
        class _FakeSMTPSSL:
            def __init__(self, *args, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def login(self, user, password):
                raise smtplib.SMTPAuthenticationError(
                    535, f"Login failed for {password}".encode("utf-8")
                )

        with (
            self.SessionLocal() as db,
            patch("app.infra.mail.sender.smtplib.SMTP_SSL", _FakeSMTPSSL),
        ):
            with self.assertRaises(AppError) as err:
                auth_router.send_register_email_code(
                    EmailCodeRequest(email="retryable@qq.com"),
                    _make_request(),
                    db=db,
                )
        self.assertEqual(err.exception.status_code, 502)
        self.assertEqual(err.exception.code, "mail_send_failed")
        self.assertNotIn(config.MAIL_DEFAULT_AUTH_CODE, err.exception.detail)

        # 发信失败后不锁住用户冷却，换用正常发信应能立即重发。
        with (
            self.SessionLocal() as db,
            patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
        ):
            retry = auth_router.send_register_email_code(
                EmailCodeRequest(email="retryable@qq.com"),
                _make_request(),
                db=db,
            )
            self.assertEqual(retry.email, "retryable@qq.com")

    def test_service_account_mailbox_isolation_shared_and_phase2_override(self) -> None:
        config_file = Path(self._tmpdir.name) / "ServiceAccount.json"
        config_file.write_text(
            json.dumps(
                {
                    "76561190000000001": {
                        "nickname": "一号共享邮箱",
                        "cookie": [{"name": "sessionid", "value": "abc"}],
                        "mail": None,
                    },
                    "76561190000000002": {
                        "nickname": "二号独立邮箱",
                        "cookie": [{"name": "sessionid", "value": "def"}],
                        "mail": {
                            "address": "Account2@QQ.com",
                            "auth_code": "account2-auth-code",
                            "daily_send_limit": 50,
                            "allow_outbound": True,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        with (
            patch.object(service_accounts, "STEAM_AWARD_ACCOUNT_CONFIG", str(config_file)),
            patch.object(service_accounts, "STEAM_AWARD_PROVIDER_STEAM_IDS", ""),
        ):
            service_accounts.clear_config_cache()

            # 未配置 STEAM_SERVICE_MAIL_* 时，未单独配 mail 的服务账号返回 None，绝不回落到注册发信邮箱。
            self.assertIsNone(mail_accounts.resolve_service_mailbox("76561190000000001"))

            # 配置 STEAM_SERVICE_MAIL_* 后，未单独配 mail 的服务账号共用该服务邮箱（与注册发信邮箱独立）。
            config.STEAM_SERVICE_MAIL_ADDRESS = "steam_bots_shared@qq.com"
            config.STEAM_SERVICE_MAIL_AUTH_CODE = "bots-shared-auth-code"
            box1 = mail_accounts.resolve_service_mailbox("76561190000000001")
            assert box1 is not None
            self.assertEqual(box1.address, "steam_bots_shared@qq.com")
            self.assertEqual(box1.source, "service_default")
            self.assertEqual(box1.imap_host, "imap.qq.com")
            self.assertFalse(box1.allow_outbound)

            # 二号账号配了独立 mail -> 独立解析。
            box2 = mail_accounts.resolve_service_mailbox("76561190000000002")
            assert box2 is not None
            self.assertEqual(box2.address, "account2@qq.com")
            self.assertEqual(box2.source, "service_account")

            # 发信池仅包含站点默认发信邮箱 + 显式 allow_outbound=True 的二号邮箱（不含未开放的 steam_bots_shared）。
            outbound_addrs = [b.address for b in mail_accounts.list_outbound_mailboxes()]
            self.assertEqual(outbound_addrs, ["register_sender@qq.com", "account2@qq.com"])

            # 默认注册发信邮箱配额打满后，自动切到显式开放发信的二号邮箱。
            config.MAIL_DEFAULT_DAILY_LIMIT = 1
            with (
                self.SessionLocal() as db,
                patch.object(mail_service, "send_email_message", side_effect=self._capture_send),
            ):
                auth_router.send_register_email_code(
                    EmailCodeRequest(email="p1@qq.com"), _make_request(), db=db
                )
                auth_router.send_register_email_code(
                    EmailCodeRequest(email="p2@qq.com"), _make_request(), db=db
                )
            self.assertEqual(self.sent_messages[0][0].address, "register_sender@qq.com")
            self.assertEqual(self.sent_messages[1][0].address, "account2@qq.com")

            # 管理员 /admin/mail/status 接口脱敏展示，绝不泄露任何 auth_code。
            with self.SessionLocal() as db:
                now = utc_now()
                admin = AdminUser(
                    username="admin_test",
                    password_hash=hash_password("AdminPass123"),
                    created_at=now,
                    updated_at=now,
                )
                db.add(admin)
                db.commit()
                raw_token, _ = admin_auth_service.issue_token(db, admin.id)
                admin_principal = admin_auth_service.resolve_principal(
                    HTTPAuthorizationCredentials(scheme="Bearer", credentials=raw_token),
                    db,
                )
                status_out = admin_console.admin_mail_status(
                    _current_admin=admin_principal,
                    db=db,
                )

            dumped = status_out.model_dump_json()
            self.assertNotIn("secret-qq-auth-code-16", dumped)
            self.assertNotIn("bots-shared-auth-code", dumped)
            self.assertNotIn("account2-auth-code", dumped)
            self.assertEqual(status_out.default_address_masked, "re***@qq.com")
            self.assertTrue(status_out.service_default_configured)
            self.assertEqual(status_out.service_default_address_masked, "st***@qq.com")
            self.assertEqual(len(status_out.outbound_mailboxes), 2)
            self.assertEqual(len(status_out.service_bindings), 2)

    def test_cleanup_verification_codes_expires_and_deletes_old_rows(self) -> None:
        now = utc_now()
        with self.SessionLocal() as db:
            db.add_all(
                [
                    EmailVerificationCode(
                        purpose="register",
                        email="expired@qq.com",
                        code_salt="a" * 32,
                        code_hash="b" * 64,
                        status=EmailVerificationStatus.ACTIVE.value,
                        created_at=now - timedelta(minutes=20),
                        expires_at=now - timedelta(minutes=10),
                    ),
                    EmailVerificationCode(
                        purpose="register",
                        email="old@qq.com",
                        code_salt="c" * 32,
                        code_hash="d" * 64,
                        status=EmailVerificationStatus.CONSUMED.value,
                        created_at=now - timedelta(days=10),
                        expires_at=now - timedelta(days=10),
                        consumed_at=now - timedelta(days=10),
                    ),
                ]
            )
            db.commit()

            expired_count, deleted_count = email_verification.cleanup_verification_codes(
                db, now=now
            )
            self.assertEqual(expired_count, 1)
            self.assertEqual(deleted_count, 1)

            remaining = db.scalars(select(EmailVerificationCode)).all()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0].email, "expired@qq.com")
            self.assertEqual(remaining[0].status, EmailVerificationStatus.EXPIRED.value)

    def test_sqlite_incremental_migration_adds_user_email_columns(self) -> None:
        legacy_db = Path(self._tmpdir.name) / "legacy.db"
        legacy_engine = create_engine(
            f"sqlite:///{legacy_db}",
            connect_args={"check_same_thread": False},
        )
        try:
            with legacy_engine.begin() as conn:
                conn.exec_driver_sql(
                    "CREATE TABLE users ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "username VARCHAR(32) NOT NULL UNIQUE, "
                    "password_hash VARCHAR(255) NOT NULL)"
                )
                conn.exec_driver_sql(
                    "INSERT INTO users (username, password_hash) VALUES ('old_u', 'hash')"
                )

            with (
                patch.object(database, "engine", legacy_engine),
                patch.object(database, "DATABASE_URL", f"sqlite:///{legacy_db}"),
            ):
                database.ensure_schema_updates()

            with legacy_engine.begin() as conn:
                cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(users)")}
                self.assertIn("email", cols)
                self.assertIn("email_verified_at", cols)
                rows = conn.exec_driver_sql("SELECT username, email FROM users").fetchall()
                self.assertEqual(rows, [("old_u", None)])
        finally:
            legacy_engine.dispose()


if __name__ == "__main__":
    unittest.main()
