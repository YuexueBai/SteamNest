"""全站流量节约、L3 持久化快照与统一拉取调度（RefreshCoordinator）单元测试。

覆盖改造清单全部核心项：
1. 每日北京时间 04:00 定时调度窗口与失败指数退避
2. 30 分钟常规保底 + 订单脏标记 30 秒合并节流状态机
3. L3 SQLite `cache_snapshots` 跨进程/重启持久化与 `warmup_cached_snapshots`
4. 无 Redis 环境下游戏推荐/搜索/详情/可购项/链接解析与报价缓存（含 15s 刷新冷却）
5. 钱包余额 & Steam 点数：方案 A 下单临界兜底刷新 + 交付乐观扣减 + 脏标记
6. 社区奖励目录与服务账号资料日更、用户公开资料 30m/60s 缓存、目标已得奖励缓存与更新
7. 修复 `gift_eligibility` 非好友穿透 Bug、手动刷新 30s 冷却与 `maintenance` 好友分频调度
8. WebAPI Token 按 JWT `exp` 动态计算缓存时长
9. 管理端 `GET /admin/cache/status`、`POST /admin/cache/refresh` 路由与冷却保护
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.domains.awards import orders as award_orders
from app.integrations.steam import awards as award_service
from app.core import config
from app.domains.account import features
from app.domains.games import orders as game_orders
from app.domains.games import eligibility as gift_eligibility
from app import main
from app.infra import maintenance
from app.integrations.steam import accounts as service_accounts
from app.integrations.steam import friends_cache as service_friends
from app.integrations.steam import store as steam_store
from app.integrations.steam import social as steam_social
from app.integrations.steam import billing as steam_billing
from app.integrations.steam import checkout as steam_checkout
from app.integrations.steam import store_cache as steam_store_cache
from app.core.database import Base
from app.core.domain_types import (
    FeatureKey,
    FriendRequestStatus,
    WalletBalanceStatus,
)
from app.framework.cache import app_cache
from app.framework.refresh import (
    is_daily_due,
    refresh_coordinator,
    should_refresh_periodic_or_dirty,
    snapshot_store,
)
from app.core.models import (
    CacheSnapshot,
    ServiceFriend,
    ServiceFriendRequest,
    ServiceFriendSync,
    SteamAccount,
    SteamFriend,
    User,
)
from app.routers import admin_console, steam_binding
from app.integrations.steam.accounts import ServiceAccount, ServiceCookie
from app.integrations.steam.http import SteamServiceError


def _make_jwt(exp: int, sub: str = "76561198000000001") -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"EdDSA","typ":"JWT"}').decode().rstrip("=")
    payload = (
        base64.urlsafe_b64encode(
            json.dumps({"sub": sub, "exp": exp, "aud": ["web:store"]}).encode("utf-8")
        )
        .decode()
        .rstrip("=")
    )
    return f"{header}.{payload}.sig"


def _make_account(steam_id: str = "76561198000000001") -> ServiceAccount:
    token = _make_jwt(int(time.time()) + 72000, sub=steam_id)
    login_secure = f"{steam_id}||{token}"
    return ServiceAccount(
        steam_id=steam_id,
        nickname="SvcBot",
        cookie=f"sessionid=sid123; steamLoginSecure={login_secure}",
        cookie_items=(
            ServiceCookie(name="sessionid", value="sid123", domain="store.steampowered.com"),
            ServiceCookie(
                name="steamLoginSecure",
                value=login_secure,
                domain="store.steampowered.com",
            ),
        ),
    )


class RefreshPolicyPureTests(unittest.TestCase):
    def test_daily_window_beijing_04_00(self) -> None:
        # 北京时间 2026-12-06 03:30 = UTC 2026-12-05 19:30（窗口起点为前一天 04:00 BJT = 12-04 20:00 UTC）
        now_before = datetime(2026, 12, 5, 19, 30, tzinfo=timezone.utc)
        fetched_yesterday_05 = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)
        due, reason = is_daily_due(
            fetched_yesterday_05,
            now_before,
            tz_name="Asia/Shanghai",
            refresh_hour=4,
        )
        self.assertFalse(due)
        self.assertEqual(reason, "fresh")

        # 过了北京时间 04:00（UTC 20:05）应触发当日刷新
        now_after = datetime(2026, 12, 5, 20, 5, tzinfo=timezone.utc)
        due2, reason2 = is_daily_due(
            fetched_yesterday_05,
            now_after,
            tz_name="Asia/Shanghai",
            refresh_hour=4,
        )
        self.assertTrue(due2)
        self.assertEqual(reason2, "daily_window")

        # 若当日 04:01 已拉取，则不再重复拉取
        fetched_today_0401 = datetime(2026, 12, 5, 20, 1, tzinfo=timezone.utc)
        due3, reason3 = is_daily_due(
            fetched_today_0401,
            now_after,
            tz_name="Asia/Shanghai",
            refresh_hour=4,
        )
        self.assertFalse(due3)
        self.assertEqual(reason3, "fresh")

    def test_periodic_30m_plus_dirty_30s_throttle_and_backoff(self) -> None:
        now = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)

        # 冷启动 -> 立即拉取
        self.assertEqual(
            should_refresh_periodic_or_dirty(
                None, None, None, now, base_interval=1800, dirty_interval=30
            ),
            (True, "cold"),
        )
        # 10 分钟前拉过、无脏标记 -> 跳过
        self.assertEqual(
            should_refresh_periodic_or_dirty(
                now - timedelta(minutes=10),
                None,
                None,
                now,
                base_interval=1800,
                dirty_interval=30,
            ),
            (False, "fresh"),
        )
        # 31 分钟前拉过、无脏标记 -> 常规周期刷新
        self.assertEqual(
            should_refresh_periodic_or_dirty(
                now - timedelta(minutes=31),
                None,
                None,
                now,
                base_interval=1800,
                dirty_interval=30,
            ),
            (True, "periodic"),
        )
        # 15 秒前拉过、刚有订单脏标记 -> 仍在 30s 节流窗内，跳过
        self.assertEqual(
            should_refresh_periodic_or_dirty(
                now - timedelta(seconds=15),
                now - timedelta(seconds=2),
                None,
                now,
                base_interval=1800,
                dirty_interval=30,
            ),
            (False, "fresh"),
        )
        # 35 秒前拉过、有订单脏标记 -> 触发脏刷新
        self.assertEqual(
            should_refresh_periodic_or_dirty(
                now - timedelta(seconds=35),
                now - timedelta(seconds=5),
                None,
                now,
                base_interval=1800,
                dirty_interval=30,
            ),
            (True, "dirty"),
        )
        # 失败退避期间 -> 暂不重试
        self.assertEqual(
            should_refresh_periodic_or_dirty(
                now - timedelta(hours=2),
                now - timedelta(seconds=5),
                now + timedelta(seconds=45),
                now,
                base_interval=1800,
                dirty_interval=30,
            ),
            (False, "backoff"),
        )

    def test_dynamic_jwt_cache_ttl(self) -> None:
        now = int(time.time())
        long_jwt = _make_jwt(now + 24 * 3600)
        ttl_long = service_accounts.jwt_cache_ttl_seconds(long_jwt)
        # 最长限制 12 小时（43200s）
        self.assertEqual(ttl_long, 43200.0)

        mid_jwt = _make_jwt(now + 7200)
        ttl_mid = service_accounts.jwt_cache_ttl_seconds(mid_jwt)
        self.assertGreaterEqual(ttl_mid, 6800.0)
        self.assertLessEqual(ttl_mid, 6910.0)

        short_jwt = _make_jwt(now + 100)
        ttl_short = service_accounts.jwt_cache_ttl_seconds(short_jwt)
        # 下限保底 60s
        self.assertEqual(ttl_short, 60.0)


class TrafficSavingIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=self.engine)
        self.SessionLocal = sessionmaker(
            bind=self.engine, class_=Session, autoflush=False, expire_on_commit=False
        )
        self._orig_factory = snapshot_store._session_factory
        snapshot_store.set_session_factory(self.SessionLocal)
        app_cache.clear()
        refresh_coordinator.reset_stats()

    def tearDown(self) -> None:
        snapshot_store.set_session_factory(self._orig_factory)
        app_cache.clear()
        self.engine.dispose()

    def _create_bound_user(
        self, db: Session, username: str = "u1", steam_id: str = "76561198000000002"
    ) -> User:
        user = User(username=username, password_hash="x")
        db.add(user)
        db.flush()
        db.add(
            SteamAccount(
                user_id=user.id,
                steam_id=steam_id,
                bound_at=datetime.now(timezone.utc),
            )
        )
        db.commit()
        db.refresh(user)
        return user

    def test_l3_featured_games_survives_l1_restart_and_warmup(self) -> None:
        featured_payload = [
            {"app_id": 570, "name": "Dota 2", "image_url": None, "price": None, "category": "top_sellers"}
        ]
        with patch.object(
            steam_store, "fetch_featured_games", return_value=featured_payload
        ) as mock_fetch:
            with self.SessionLocal() as db:
                # 首次冷启动拉取 1 次并落 L3 SQLite
                first = steam_store_cache.get_featured_games(db=db)
                self.assertEqual(len(first), 1)
                self.assertEqual(mock_fetch.call_count, 1)

                # 模拟进程重启清空 L1 内存
                app_cache.clear()
                # 从 L3 直接命中，不回源 Steam
                second = steam_store_cache.get_featured_games(db=db)
                self.assertEqual(second[0]["app_id"], 570)
                self.assertEqual(mock_fetch.call_count, 1)

                # 再次清空 L1 并测试启动预热 warmup_cached_snapshots
                app_cache.clear()
                with patch.object(maintenance, "SessionLocal", self.SessionLocal):
                    warmed = maintenance.warmup_cached_snapshots()
                self.assertGreaterEqual(warmed, 1)
                self.assertIsNotNone(app_cache.get(steam_store_cache.featured_cache_key()))
                self.assertEqual(mock_fetch.call_count, 1)

    def test_store_search_options_and_detail_cached_without_redis(self) -> None:
        with (
            patch.object(steam_store, "fetch_store_search", return_value=[{"app_id": 730, "name": "CS2"}]) as m_search,
            patch.object(steam_store, "fetch_game_details", return_value={"app_id": 730, "name": "CS2", "price": None}) as m_detail,
            patch.object(steam_store, "fetch_store_page_options", return_value={"app_id": 730, "name": "CS2", "groups": {}}) as m_opts,
        ):
            # 大小写/空格归一化复用同一缓存键
            steam_store_cache.get_store_search("  CS2 ")
            steam_store_cache.get_store_search("cs2")
            self.assertEqual(m_search.call_count, 1)

            steam_store_cache.get_game_details(730)
            steam_store_cache.get_game_details(730)
            self.assertEqual(m_detail.call_count, 1)

            # resolve("app", 730) 直接复用 options(730) 缓存
            steam_store_cache.get_store_page_options(730)
            steam_store_cache.get_store_entity_options("app", 730)
            self.assertEqual(m_opts.call_count, 1)

    def test_wallet_balance_scheme_a_optimistic_deduct_and_dirty_refresh(self) -> None:
        account = _make_account("76561198000000001")
        raw_values = [
            {"balance_cents": 50000, "balance_currency": "CNY", "balance_formatted": "¥500.00"},
            {"balance_cents": 42000, "balance_currency": "CNY", "balance_formatted": "¥420.00"},
        ]

        with patch.object(
            steam_billing, "fetch_wallet_balance", side_effect=raw_values
        ) as mock_wallet:
            # 1. 首次读取缓存建立 L1+L3
            bal1 = service_accounts.cached_wallet_balance(account)
            self.assertEqual(bal1["balance_cents"], 50000)
            self.assertEqual(mock_wallet.call_count, 1)

            # 2. 浏览页再次读取零上游请求
            bal2 = service_accounts.cached_wallet_balance(account)
            self.assertEqual(bal2["balance_cents"], 50000)
            self.assertEqual(mock_wallet.call_count, 1)

            with self.SessionLocal() as db:
                # 3. 方案 A：充裕余额下单（10000 分，50000 >= 10000*1.2）不触发同步回源
                _, avail = game_orders._fetch_available_wallet_balance(
                    db, account, "CNY", required_cents=10000
                )
                self.assertEqual(avail, 50000)
                self.assertEqual(mock_wallet.call_count, 1)

                # 4. 自动扣款后乐观扣减本地缓存（50000 - 8000 = 42000）并置脏
                service_accounts.optimistic_deduct_wallet_balance(
                    account.steam_id, 8000, reason="game_order_purchased", db=db
                )
                bal_opt = service_accounts.cached_wallet_balance(account)
                self.assertEqual(bal_opt["balance_cents"], 42000)
                self.assertEqual(mock_wallet.call_count, 1)

                # 5. 紧接着 30s 节流窗内不触发后台刷新
                refreshed_early, reason_early = service_accounts.refresh_wallet_balance_if_due(
                    account, db=db
                )
                self.assertFalse(refreshed_early)
                self.assertEqual(reason_early, "fresh")
                self.assertEqual(mock_wallet.call_count, 1)

                # 6. 方案 A：余额吃紧（需 40000 分，42000 < 40000*1.2=48000）触发兜底同步回源
                _, avail_tight = game_orders._fetch_available_wallet_balance(
                    db, account, "CNY", required_cents=40000
                )
                self.assertEqual(avail_tight, 42000)
                self.assertEqual(mock_wallet.call_count, 2)

    def test_award_points_scheme_a_and_dirty_30s_refresh(self) -> None:
        account = _make_account("76561198000000001")
        catalog = [
            {"reactionid": "1", "title": "Award A", "points_cost": 1000},
            {"reactionid": "2", "title": "Award B", "points_cost": 9000},
        ]
        with self.SessionLocal() as db:
            user = self._create_bound_user(db)

            with (
                patch.object(award_orders.service_accounts, "find_account", return_value=account),
                patch.object(award_orders.service_accounts, "remember_steam_profile", return_value={}),
                patch.object(
                    award_orders,
                    "_require_public_profile",
                    return_value={"personaname": "Buyer", "communityvisibilitystate": 3},
                ),
                patch.object(award_service, "fetch_awards", return_value=catalog),
                patch.object(award_service, "fetch_target_reactions", return_value=set()),
                patch.object(award_service, "_fetch_points_upstream", side_effect=[10000, 9000]) as mock_pts,
            ):
                # 预热一次缓存（10000 点）
                self.assertEqual(award_service.fetch_points(account), 10000)
                self.assertEqual(mock_pts.call_count, 1)

                # 下 1000 点订单：10000 >= 1000*1.2，不强刷 Steam，但写入 dirty_at
                order1 = award_orders.create_order(db, user.id, account.steam_id, ["1"])
                self.assertEqual(order1.required_points, 1000)
                self.assertEqual(mock_pts.call_count, 1)
                snap = db.get(CacheSnapshot, award_service.points_cache_key(account.steam_id))
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertIsNotNone(snap.dirty_at)

                # 模拟已过去 35 秒，后台脏刷新触发 1 次并清 dirty_at
                snap.fetched_at = datetime.now(timezone.utc) - timedelta(seconds=35)
                db.commit()
                refreshed, reason = award_service.refresh_points_if_due(account, db=db)
                self.assertTrue(refreshed)
                self.assertEqual(reason, "dirty")
                self.assertEqual(mock_pts.call_count, 2)
                db.refresh(snap)
                self.assertIsNone(snap.dirty_at)

                # 乐观扣减点数
                after = award_service.optimistic_deduct_points(
                    account.steam_id, 1000, reason="award_order_delivered", db=db
                )
                self.assertEqual(after, 8000)
                self.assertEqual(award_service.fetch_points(account), 8000)
                self.assertEqual(mock_pts.call_count, 2)

    def test_user_summary_and_target_reactions_caching(self) -> None:
        account = _make_account("76561198000000001")
        target = "76561198000000009"

        # 公开资料缓存 30 分钟
        with patch.object(
            steam_social,
            "fetch_player_summaries",
            return_value={target: {"personaname": "Pub", "communityvisibilitystate": 3}},
        ) as m_sum:
            s1 = service_accounts.fetch_cached_user_summary(target)
            s2 = service_accounts.fetch_cached_user_summary(target)
            self.assertEqual(s1["personaname"], "Pub")
            self.assertEqual(s2["personaname"], "Pub")
            self.assertEqual(m_sum.call_count, 1)

        # 目标已得奖励缓存 5 分钟 + 回写/失效生效
        with patch.object(
            award_service,
            "_loyalty_request",
            return_value={"response": {"reactionids": [1, 2]}},
        ) as m_react:
            r1 = award_service.fetch_target_reactions(account, target)
            r2 = award_service.fetch_target_reactions(account, target)
            self.assertEqual(r1, {"1", "2"})
            self.assertEqual(r2, {"1", "2"})
            self.assertEqual(m_react.call_count, 1)

            award_service.update_target_reactions_cache(target, {"1", "2", "3"})
            r3 = award_service.fetch_target_reactions(account, target)
            self.assertEqual(r3, {"1", "2", "3"})
            self.assertEqual(m_react.call_count, 1)

            # force=True 穿透刷新
            award_service.fetch_target_reactions(account, target, force=True)
            self.assertEqual(m_react.call_count, 2)

    def test_gift_eligibility_non_friend_does_not_hit_steam_and_refresh_throttled(self) -> None:
        account = _make_account("76561198000000001")
        with self.SessionLocal() as db:
            user = self._create_bound_user(db, steam_id="76561198000000077")
            # 标记该服务账号已经同步过好友（但 user 不在好友表中）
            db.add(
                ServiceFriendSync(
                    service_steam_id=account.steam_id,
                    synced_at=datetime.now(timezone.utc),
                    friend_count=0,
                )
            )
            db.commit()

            with (
                patch.object(service_accounts, "resolve_account", return_value=account),
                patch.object(service_friends, "sync_service_friends") as mock_sync,
            ):
                # 核心 Bug 修复验证：非好友用户每次访问应 0 次回源 Steam！
                res1 = gift_eligibility.check_service_gift_eligibility(
                    db, user.id, service_steam_id=account.steam_id
                )
                res2 = gift_eligibility.check_service_gift_eligibility(
                    db, user.id, service_steam_id=account.steam_id
                )
                self.assertFalse(res1.eligible)
                self.assertEqual(res1.reason, gift_eligibility.NOT_FRIEND)
                self.assertEqual(res2.reason, gift_eligibility.NOT_FRIEND)
                mock_sync.assert_not_called()

                # 刚同步过（< 30s），即使用户点 refresh=True 也被冷却节流拦截
                res3 = gift_eligibility.check_service_gift_eligibility(
                    db, user.id, refresh=True, service_steam_id=account.steam_id
                )
                self.assertEqual(res3.reason, gift_eligibility.NOT_FRIEND)
                mock_sync.assert_not_called()

    def test_maintenance_friend_sync_frequency_split_by_pending_requests(self) -> None:
        acc_active = _make_account("76561198000000001")
        acc_idle = _make_account("76561198000000002")
        with self.SessionLocal() as db:
            user = self._create_bound_user(db, steam_id="76561198000000099")
            now = datetime.now(timezone.utc)
            # 两个账号都是 2 分钟前同步过（> 30s 但 < 30m）
            db.add(ServiceFriendSync(service_steam_id=acc_active.steam_id, synced_at=now - timedelta(minutes=2), friend_count=0))
            db.add(ServiceFriendSync(service_steam_id=acc_idle.steam_id, synced_at=now - timedelta(minutes=2), friend_count=0))
            # 只有 acc_active 有 pending 好友请求
            db.add(
                ServiceFriendRequest(
                    user_id=user.id,
                    service_steam_id=acc_active.steam_id,
                    target_steam_id="76561198000000099",
                    status=FriendRequestStatus.PENDING.value,
                    attempts=1,
                    created_at=now,
                    updated_at=now,
                    expires_at=now + timedelta(minutes=5),
                )
            )
            db.commit()

            synced_ids: list[str] = []

            def fake_sync(_db, sid):
                synced_ids.append(sid)
                return [], sid, now

            with (
                patch.object(service_accounts, "list_accounts", return_value=[acc_active, acc_idle]),
                patch.object(service_friends, "sync_service_friends", side_effect=fake_sync),
            ):
                maintenance._refresh_service_friend_caches(db)

            # 仅存在 pending 请求的账号触发 30s 刷新；空闲账号在 30 分钟内跳过
            self.assertEqual(synced_ids, [acc_active.steam_id])

    def test_admin_cache_routes_and_manual_refresh_cooldown(self) -> None:
        openapi_paths = main.app.openapi()["paths"]
        self.assertIn("/admin/cache/status", openapi_paths)
        self.assertIn("get", openapi_paths["/admin/cache/status"])
        self.assertIn("/admin/cache/refresh", openapi_paths)
        self.assertIn("post", openapi_paths["/admin/cache/refresh"])

        with self.SessionLocal() as db:
            with patch.object(
                steam_store,
                "fetch_featured_games",
                return_value=[{"app_id": 570, "name": "Dota 2"}],
            ) as mock_feat:
                res = maintenance.trigger_manual_cache_refresh(db, target="featured")
                self.assertTrue(res["results"]["featured"]["ok"])
                self.assertEqual(mock_feat.call_count, 1)

                # 冷却期内重复手动刷新返回 429
                with self.assertRaises(SteamServiceError) as ctx:
                    maintenance.trigger_manual_cache_refresh(db, target="featured")
                self.assertEqual(ctx.exception.status_code, 429)

            status_payload = admin_console.admin_cache_status(
                category="steam_featured", _current_admin=None, db=db  # type: ignore[arg-type]
            )
            self.assertEqual(status_payload["schedule"]["daily_refresh_hour"], config.STEAM_DAILY_REFRESH_HOUR)
            self.assertEqual(len(status_payload["snapshots"]), 1)

    def test_exponential_backoff_and_optimistic_clears_backoff(self) -> None:
        with self.SessionLocal() as db:
            b1 = snapshot_store.record_error("k:backoff", "award_points", "err1", db=db)
            b2 = snapshot_store.record_error("k:backoff", "award_points", "err2", db=db)
            b3 = snapshot_store.record_error("k:backoff", "award_points", "err3", db=db)
            meta = snapshot_store.get("k:backoff", db=db)
            self.assertIsNotNone(meta)
            assert meta is not None
            self.assertEqual(meta.error_count, 3)
            self.assertLess(b1, b2)
            self.assertLess(b2, b3)

            # 乐观更新并置脏时应清除退避，确保 30s 脏刷新不被旧退避拖延
            snapshot_store.update_payload_optimistic(
                "k:backoff", "award_points", 5000, dirty_reason="award_order_delivered", db=db
            )
            meta2 = snapshot_store.get("k:backoff", db=db)
            self.assertIsNotNone(meta2)
            assert meta2 is not None
            self.assertIsNone(meta2.backoff_until)
            self.assertIsNotNone(meta2.dirty_at)

            snapshot_store.clear_dirty("k:backoff", db=db)
            meta3 = snapshot_store.get("k:backoff", db=db)
            self.assertIsNotNone(meta3)
            assert meta3 is not None
            self.assertIsNone(meta3.dirty_at)

    def test_redis_l2_hydration_respects_ttl_fn(self) -> None:
        from app.infra import redis_store as redis_cache

        with (
            patch.object(redis_cache, "configured", return_value=True),
            patch.object(
                redis_cache,
                "get_json",
                return_value={"found": False, "public": False, "summary": None},
            ),
        ):
            res = app_cache.get_or_load(
                "test:l2:neg",
                lambda: {"found": True, "public": True, "summary": {}},
                ttl=1800.0,
                ttl_fn=lambda data: 1800.0 if data.get("public") else 60.0,
                use_redis=True,
            )
            self.assertTrue(res.from_cache)
            entry = app_cache._entries.get("test:l2:neg")
            self.assertIsNotNone(entry)
            assert entry is not None
            # 回填 L1 的 TTL 必须遵守 ttl_fn 的 60s 而非 1800s
            self.assertLessEqual(entry.expires_at - time.monotonic(), 65.0)

    def test_award_points_tight_balance_forces_refresh_and_delivery_uses_optimistic_deduct(self) -> None:
        account = _make_account("76561198000000001")
        catalog = [
            {"reactionid": "1", "title": "Award Big", "points_cost": 9000},
        ]
        with self.SessionLocal() as db:
            user = self._create_bound_user(db, username="u_tight", steam_id="76561198000000088")

            with (
                patch.object(award_orders.service_accounts, "find_account", return_value=account),
                patch.object(award_orders.service_accounts, "remember_steam_profile", return_value={}),
                patch.object(
                    award_orders,
                    "_require_public_profile",
                    return_value={"personaname": "Buyer", "communityvisibilitystate": 3},
                ),
                patch.object(award_service, "fetch_awards", return_value=catalog),
                patch.object(award_service, "fetch_target_reactions", return_value=set()),
                patch.object(award_service, "_fetch_points_upstream", side_effect=[10000, 9500, 9500]) as mock_pts,
            ):
                # 预热缓存 10000 点
                self.assertEqual(award_service.fetch_points(account), 10000)
                self.assertEqual(mock_pts.call_count, 1)

                # 下 9000 点大单：10000 < 9000*1.2 (10800)，触发方案 A 兜底强刷拿到 9500
                order = award_orders.create_order(db, user.id, account.steam_id, ["1"])
                self.assertEqual(mock_pts.call_count, 2)
                self.assertEqual(order.points_before, 9500)

                # 标记为已支付并模拟交付（交付前因 9500 < 10800 吃紧复核 1 次；交付后不打 GetSummary，改为乐观扣减）
                order.status = award_orders.PAID
                db.commit()
                with (
                    patch.object(award_orders, "is_delivery_enabled", return_value=True),
                    patch.object(award_service, "add_reaction", return_value=None),
                    patch.object(
                        award_service,
                        "fetch_target_reactions",
                        side_effect=[set(), {"1"}],
                    ),
                ):
                    delivered = award_orders.deliver_order(db, order)
                self.assertEqual(delivered.status, award_orders.DELIVERED)
                self.assertEqual(delivered.points_after, 500)
                # 交付后通过乐观扣减更新本地点数为 500，未再额外打第 4 次 GetSummary
                self.assertEqual(mock_pts.call_count, 3)
                self.assertEqual(award_service.fetch_points(account), 500)

    def test_quote_cache_and_15s_refresh_cooldown(self) -> None:
        account = _make_account("76561198000000001")
        with self.SessionLocal() as db:
            user = self._create_bound_user(db, username="u_quote", steam_id="76561198000000044")
            with (
                patch.object(game_orders, "_require_service_account", return_value=account),
                patch.object(game_orders, "_require_service_store_session", return_value=("sid", "ls")),
                patch.object(gift_eligibility, "ensure_service_gift_eligibility", return_value=None),
                patch.object(service_accounts, "store_webapi_token", return_value="tok"),
                patch.object(
                    service_accounts,
                    "cached_wallet_balance",
                    return_value={
                        "balance_status": WalletBalanceStatus.READY.value,
                        "balance_cents": 50000,
                        "balance_currency": "CNY",
                        "balance_formatted": "¥500.00",
                        "balance_error": None,
                    },
                ),
                patch.object(
                    steam_checkout,
                    "quote_gift_item",
                    return_value={
                        "total_cents": 6800,
                        "currency": "CNY",
                        "base_cents": 6800,
                        "discount_cents": 0,
                        "formatted_total": "¥68.00",
                        "quoted_packages": [],
                    },
                ) as mock_quote,
            ):
                # 首次试算命中上游
                q1 = game_orders.quote_gift_option(db, user.id, item_type="package", package_id=1001)
                self.assertTrue(q1["giftable"])
                self.assertEqual(mock_quote.call_count, 1)

                # 第二次命中 300s 缓存
                q2 = game_orders.quote_gift_option(db, user.id, item_type="package", package_id=1001)
                self.assertTrue(q2["giftable"])
                self.assertEqual(mock_quote.call_count, 1)

                # 首次显式 refresh=True 允许刷新
                game_orders.quote_gift_option(
                    db, user.id, item_type="package", package_id=1001, refresh=True
                )
                self.assertEqual(mock_quote.call_count, 2)

                # 15s 内再次 refresh=True 被冷却节流拦回缓存
                game_orders.quote_gift_option(
                    db, user.id, item_type="package", package_id=1001, refresh=True
                )
                self.assertEqual(mock_quote.call_count, 2)

    def test_maintenance_feature_gates_prevent_upstream_calls_when_disabled(self) -> None:
        with self.SessionLocal() as db:
            features.ensure_feature_defaults(db)
            # 两个开关都保持关闭
            with (
                patch.object(maintenance, "SessionLocal", self.SessionLocal),
                patch.object(steam_store, "fetch_featured_games") as m_feat,
                patch.object(steam_billing, "fetch_wallet_balance") as m_bal,
                patch.object(award_service, "_fetch_points_upstream") as m_pts,
                patch.object(award_service, "_fetch_awards_upstream") as m_cat,
                patch.object(service_friends, "sync_service_friends") as m_frd,
            ):
                maintenance.run_steam_maintenance_once()
                m_feat.assert_not_called()
                m_bal.assert_not_called()
                m_pts.assert_not_called()
                m_cat.assert_not_called()
                m_frd.assert_not_called()


if __name__ == "__main__":
    unittest.main()
