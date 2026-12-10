"""服务账号好友请求两项轻量化优化的单元测试。

覆盖：
1. 社区会话缓存（sessionid + 刷新后的 steamcommunity.com Cookie、指纹失效、Singleflight、失效重试）
2. 撤回前好友列表核对优先走 ISteamUser/GetFriendList/v1 纯 JSON，401/403 负缓存与安全降级
"""

from __future__ import annotations

from http.cookiejar import Cookie, CookieJar
import base64
import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.integrations.steam import awards as award_service
from app.domains.steam import friend_requests
from app.integrations.steam import accounts as service_accounts
from app.core.config import STEAM_COMMUNITY_BASE
from app.integrations.steam import http as steam_http
from app.integrations.steam import social as steam_social
from app.integrations.steam.http import SteamServiceError


def _make_cookie(
    name: str,
    value: str,
    domain: str = "steamcommunity.com",
    path: str = "/",
    secure: bool = True,
) -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path=path,
        path_specified=True,
        secure=secure,
        expires=None,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def _make_jwt(steam_id: str, exp: int) -> str:
    header = base64.urlsafe_b64encode(
        json.dumps({"alg": "EdDSA", "typ": "JWT"}).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    payload = base64.urlsafe_b64encode(
        json.dumps({"sub": steam_id, "exp": exp}).encode("utf-8")
    ).rstrip(b"=").decode("ascii")
    return f"{steam_id}||{header}.{payload}.sig"


def _make_account(
    steam_id: str = "76561199000000001",
    *,
    login_secure: str = "76561199000000001||old_jwt",
    refresh_token: str = "76561199000000001||refresh_tok",
    api_key: str | None = None,
) -> service_accounts.ServiceAccount:
    items = (
        service_accounts.ServiceCookie(
            name="sessionid",
            value="store_sid",
            domain=".steampowered.com",
        ),
        service_accounts.ServiceCookie(
            name="steamLoginSecure",
            value=login_secure,
            domain="steamcommunity.com",
        ),
        service_accounts.ServiceCookie(
            name="steamRefresh_steam",
            value=refresh_token,
            domain="login.steampowered.com",
        ),
    )
    return service_accounts.ServiceAccount(
        steam_id=steam_id,
        nickname="SvcTest",
        cookie=f"sessionid=store_sid; steamLoginSecure={login_secure}",
        cookie_items=items,
        api_key=api_key,
    )


class CommunitySessionCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        service_accounts.clear_community_session_cache()
        friend_requests.clear_friend_list_api_deny_cache()

    def tearDown(self) -> None:
        service_accounts.clear_community_session_cache()
        friend_requests.clear_friend_list_api_deny_cache()

    def test_caches_sessionid_and_refreshed_community_cookies(self) -> None:
        account = _make_account()
        get_calls = 0

        def fake_get(url: str, jar: CookieJar, **kwargs):
            nonlocal get_calls
            get_calls += 1
            jar.set_cookie(_make_cookie("sessionid", "comm_sid_1", "steamcommunity.com"))
            # 模拟 jwt/refresh 换发了新的 steamLoginSecure（域名前缀带点以测试去重）
            jar.set_cookie(
                _make_cookie(
                    "steamLoginSecure",
                    "76561199000000001||refreshed_jwt",
                    ".steamcommunity.com",
                )
            )
            return "<html>ok</html>", url

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            jar1 = service_accounts.cookie_jar(account)
            sid1, from_cache1 = service_accounts.ensure_community_session_with_source(
                jar1, account.steam_id
            )
            self.assertEqual(sid1, "comm_sid_1")
            self.assertFalse(from_cache1)
            self.assertEqual(get_calls, 1)

            # 第二次使用全新的 CookieJar，应直接命中缓存，零额外 GET
            jar2 = service_accounts.cookie_jar(account)
            sid2, from_cache2 = service_accounts.ensure_community_session_with_source(
                jar2, account.steam_id
            )
            self.assertEqual(sid2, "comm_sid_1")
            self.assertTrue(from_cache2)
            self.assertEqual(get_calls, 1)

            # 确认新 jar 中已注入 sessionid，且 steamLoginSecure 已被替换且无重复同名项
            comm_cookies = [
                (c.name, c.value)
                for c in jar2
                if (c.domain or "").lower().lstrip(".") == "steamcommunity.com"
            ]
            login_values = [v for k, v in comm_cookies if k == "steamLoginSecure"]
            sid_values = [v for k, v in comm_cookies if k == "sessionid"]
            self.assertEqual(sid_values, ["comm_sid_1"])
            self.assertEqual(login_values, ["76561199000000001||refreshed_jwt"])

    def test_fingerprint_change_invalidates_cached_session(self) -> None:
        account_v1 = _make_account(login_secure="76561199000000001||jwt_v1")
        account_v2 = _make_account(login_secure="76561199000000001||jwt_v2")
        counter = 0

        def fake_get(url: str, jar: CookieJar, **kwargs):
            nonlocal counter
            counter += 1
            jar.set_cookie(_make_cookie("sessionid", f"sid_{counter}", "steamcommunity.com"))
            return "<html>ok</html>", url

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            sid1, cached1 = service_accounts.ensure_community_session_with_source(
                service_accounts.cookie_jar(account_v1), account_v1.steam_id
            )
            self.assertEqual(sid1, "sid_1")
            self.assertFalse(cached1)

            # ServiceAccount.json 热更新后 Cookie 变化，应自动绕过旧缓存重新获取
            sid2, cached2 = service_accounts.ensure_community_session_with_source(
                service_accounts.cookie_jar(account_v2), account_v2.steam_id
            )
            self.assertEqual(sid2, "sid_2")
            self.assertFalse(cached2)
            self.assertEqual(counter, 2)

    def test_bootstrap_redirect_to_login_raises_cookie_expired_without_caching(self) -> None:
        account = _make_account()

        def fake_get(url: str, jar: CookieJar, **kwargs):
            jar.set_cookie(_make_cookie("sessionid", "anon_sid", "steamcommunity.com"))
            return "<html>login</html>", "https://steamcommunity.com/login/home/"

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            with self.assertRaises(SteamServiceError) as ctx:
                service_accounts.ensure_community_session(
                    service_accounts.cookie_jar(account), account.steam_id
                )
            self.assertEqual(ctx.exception.code, "cookie_expired")
            self.assertNotIn(account.steam_id, service_accounts._community_session_cache)

    def test_singleflight_coalesces_concurrent_bootstrap_requests(self) -> None:
        account = _make_account()
        get_calls = 0
        lock = threading.Lock()

        def fake_get(url: str, jar: CookieJar, **kwargs):
            nonlocal get_calls
            with lock:
                get_calls += 1
            time.sleep(0.05)
            jar.set_cookie(_make_cookie("sessionid", "shared_sid", "steamcommunity.com"))
            return "<html>ok</html>", url

        results: list[str] = []
        errors: list[Exception] = []

        def worker() -> None:
            try:
                jar = service_accounts.cookie_jar(account)
                sid = service_accounts.ensure_community_session(jar, account.steam_id)
                results.append(sid)
            except Exception as exc:
                errors.append(exc)

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            threads = [threading.Thread(target=worker) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(errors, [])
        self.assertEqual(results, ["shared_sid"] * 5)
        self.assertEqual(get_calls, 1)

    def test_run_community_action_refreshes_and_retries_once_on_cached_cookie_expired(
        self,
    ) -> None:
        account = _make_account()
        bootstrap_count = 0

        def fake_get(url: str, jar: CookieJar, params=None, **kwargs):
            nonlocal bootstrap_count
            bootstrap_count += 1
            jar.set_cookie(
                _make_cookie("sessionid", f"sid_{bootstrap_count}", "steamcommunity.com")
            )
            return "<html>ok</html>", (params or {}).get("redir", url)

        seen_sids: list[str] = []

        def flaky_action(_jar, sid: str) -> None:
            seen_sids.append(sid)
            if sid == "sid_1":
                raise SteamServiceError(
                    "Steam service cookie is invalid or expired",
                    status_code=502,
                    upstream_status=401,
                    code="cookie_expired",
                )

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            # 预热缓存（sid_1）
            service_accounts.ensure_community_session(
                service_accounts.cookie_jar(account), account.steam_id
            )
            self.assertEqual(bootstrap_count, 1)

            # 使用缓存 sid_1 被 401 拒绝 -> 自动失效缓存 -> force 刷新拿到 sid_2 -> 重试成功
            friend_requests._run_community_action(account, flaky_action)

        self.assertEqual(bootstrap_count, 2)
        self.assertEqual(seen_sids, ["sid_1", "sid_2"])

    def test_run_community_action_does_not_retry_business_errors(self) -> None:
        account = _make_account()
        bootstrap_count = 0

        def fake_get(url: str, jar: CookieJar, **kwargs):
            nonlocal bootstrap_count
            bootstrap_count += 1
            jar.set_cookie(_make_cookie("sessionid", "sid_ok", "steamcommunity.com"))
            return "<html>ok</html>", url

        calls = 0

        def already_friends_action(_jar, _sid: str) -> None:
            nonlocal calls
            calls += 1
            raise SteamServiceError(
                "Steam says this account is already a friend",
                status_code=409,
                code="already_friends",
            )

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            service_accounts.ensure_community_session(
                service_accounts.cookie_jar(account), account.steam_id
            )
            with self.assertRaises(SteamServiceError) as ctx:
                friend_requests._run_community_action(account, already_friends_action)

        self.assertEqual(ctx.exception.code, "already_friends")
        self.assertEqual(calls, 1)
        self.assertEqual(bootstrap_count, 1)
        self.assertIn(account.steam_id, service_accounts._community_session_cache)

    def test_expired_community_jwt_uses_login_jwt_refresh_and_caches_fresh_session(
        self,
    ) -> None:
        steam_id = "76561199000000001"
        expired_jwt = _make_jwt(steam_id, int(time.time()) - 3600)
        fresh_jwt = _make_jwt(steam_id, int(time.time()) + 7200)
        account = _make_account(steam_id=steam_id, login_secure=expired_jwt)
        seen_calls: list[tuple[str, dict | None]] = []

        def fake_get(url: str, jar: CookieJar, params=None, **kwargs):
            seen_calls.append((url, params))
            if "login.steampowered.com/jwt/refresh" in url:
                jar.set_cookie(_make_cookie("steamLoginSecure", fresh_jwt, ".steamcommunity.com"))
                jar.set_cookie(_make_cookie("sessionid", "fresh_comm_sid", "steamcommunity.com"))
                return "<html>ok</html>", (params or {}).get("redir", url)
            return "<html>guest</html>", url

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            jar1 = service_accounts.cookie_jar(account)
            # 即使配置里事先带了旧的 sessionid，社区 JWT 已过期时也不能直接放行。
            jar1.set_cookie(_make_cookie("sessionid", "stale_config_sid", "steamcommunity.com"))
            sid1, from_cache1 = service_accounts.ensure_community_session_with_source(
                jar1, steam_id
            )
            self.assertEqual(sid1, "fresh_comm_sid")
            self.assertFalse(from_cache1)
            self.assertEqual(len(seen_calls), 1)
            self.assertEqual(seen_calls[0][0], "https://login.steampowered.com/jwt/refresh")
            self.assertEqual(
                seen_calls[0][1],
                {"redir": f"{STEAM_COMMUNITY_BASE}/profiles/{steam_id}/"},
            )

            # 第二次应直接命中缓存并注入新鲜 JWT，零额外请求。
            jar2 = service_accounts.cookie_jar(account)
            sid2, from_cache2 = service_accounts.ensure_community_session_with_source(
                jar2, steam_id
            )
            self.assertEqual(sid2, "fresh_comm_sid")
            self.assertTrue(from_cache2)
            self.assertEqual(len(seen_calls), 1)
            self.assertEqual(service_accounts._community_jwt_state(jar2, steam_id), "valid")

    def test_expired_community_jwt_not_refreshed_raises_cookie_expired_without_caching(
        self,
    ) -> None:
        steam_id = "76561199000000001"
        expired_jwt = _make_jwt(steam_id, int(time.time()) - 3600)
        account = _make_account(steam_id=steam_id, login_secure=expired_jwt)

        def fake_get(url: str, jar: CookieJar, params=None, **kwargs):
            # 模拟只拿到游客 sessionid、未换发新 JWT 的异常返回
            jar.set_cookie(_make_cookie("sessionid", "guest_sid", "steamcommunity.com"))
            return "<html>guest</html>", (params or {}).get("redir", url)

        with patch.object(steam_http, "request_text_get_with_jar", side_effect=fake_get):
            with self.assertRaises(SteamServiceError) as ctx:
                service_accounts.ensure_community_session(
                    service_accounts.cookie_jar(account), steam_id
                )

        self.assertEqual(ctx.exception.code, "cookie_expired")
        self.assertNotIn(steam_id, service_accounts._community_session_cache)

    def test_fresh_process_imports_without_circular_import(self) -> None:
        for snippet in (
            "import app.integrations.steam.http, app.integrations.steam.store, app.integrations.steam.social, app.integrations.steam.billing, app.integrations.steam.checkout, app.integrations.steam.accounts as sa",
            "import app.core.models as m; from app.framework import refresh_coordinator",
            "import app.core.domain_types as d; import app.framework.refresh as r",
        ):
            proc = subprocess.run(
                [sys.executable, "-c", snippet],
                cwd=str(BACKEND_DIR),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                msg=f"Import failed for {snippet!r}: {proc.stderr}",
            )


class FetchFriendIdsOptimizationTests(unittest.TestCase):
    def setUp(self) -> None:
        friend_requests.clear_friend_list_api_deny_cache()

    def tearDown(self) -> None:
        friend_requests.clear_friend_list_api_deny_cache()

    def test_prefers_web_api_json_over_html_when_api_key_available(self) -> None:
        account = _make_account(api_key="ACCOUNT_KEY_123")
        html_called = False

        def fake_html(*args, **kwargs):
            nonlocal html_called
            html_called = True
            return []

        with (
            patch.object(service_accounts, "resolve_account", return_value=account),
            patch.object(
                steam_http,
                "_get_json",
                return_value={
                    "friendslist": {
                        "friends": [
                            {"steamid": "76561198000000010", "friend_since": 1700000000},
                            {"steamid": "76561198000000020", "friend_since": 1700000100},
                        ]
                    }
                },
            ) as mock_get_json,
            patch.object(steam_social, "fetch_service_friends", side_effect=fake_html),
        ):
            ids = friend_requests._fetch_friend_ids(account.steam_id)

        self.assertEqual(ids, {"76561198000000010", "76561198000000020"})
        self.assertFalse(html_called)
        mock_get_json.assert_called_once()
        _, params = mock_get_json.call_args.args
        self.assertEqual(params["key"], "ACCOUNT_KEY_123")
        self.assertEqual(params["steamid"], account.steam_id)

    def test_falls_back_to_html_when_web_api_payload_missing_friendslist(self) -> None:
        account = _make_account(api_key="ACCOUNT_KEY_123")

        with (
            patch.object(service_accounts, "resolve_account", return_value=account),
            patch.object(steam_http, "_get_json", return_value={}),
            patch.object(
                steam_social,
                "fetch_service_friends",
                return_value=[{"steam_id": "76561198000000099"}],
            ) as mock_html,
        ):
            ids = friend_requests._fetch_friend_ids(account.steam_id)

        self.assertEqual(ids, {"76561198000000099"})
        mock_html.assert_called_once()

    def test_negative_caches_401_private_friend_list_and_skips_redundant_probes(
        self,
    ) -> None:
        account = _make_account(api_key="ACCOUNT_KEY_123")
        api_calls = 0

        def fake_get_json(*args, **kwargs):
            nonlocal api_calls
            api_calls += 1
            raise SteamServiceError("Steam returned HTTP 401", status_code=502, upstream_status=401)

        with (
            patch.object(service_accounts, "resolve_account", return_value=account),
            patch.object(steam_http, "_get_json", side_effect=fake_get_json),
            patch.object(
                steam_social,
                "fetch_service_friends",
                return_value=[{"steam_id": "76561198000000088"}],
            ) as mock_html,
        ):
            ids1 = friend_requests._fetch_friend_ids(account.steam_id)
            ids2 = friend_requests._fetch_friend_ids(account.steam_id)

        self.assertEqual(ids1, {"76561198000000088"})
        self.assertEqual(ids2, {"76561198000000088"})
        # 第一次探测 401 后写入负缓存，第二次直接走 HTML，不再白发一次 401 请求
        self.assertEqual(api_calls, 1)
        self.assertEqual(mock_html.call_count, 2)

    def test_skips_web_api_directly_when_no_api_key_configured(self) -> None:
        account = _make_account(api_key=None)

        with (
            patch.object(service_accounts, "resolve_account", return_value=account),
            patch.object(steam_http, "steam_api_configured", return_value=False),
            patch.object(steam_social, "fetch_friends") as mock_api,
            patch.object(
                steam_social,
                "fetch_service_friends",
                return_value=[{"steam_id": "76561198000000077"}],
            ) as mock_html,
        ):
            ids = friend_requests._fetch_friend_ids(account.steam_id)

        self.assertEqual(ids, {"76561198000000077"})
        mock_api.assert_not_called()
        mock_html.assert_called_once()

    def test_returns_none_when_both_web_api_and_html_fail(self) -> None:
        account = _make_account(api_key="ACCOUNT_KEY_123")

        with (
            patch.object(service_accounts, "resolve_account", return_value=account),
            patch.object(
                steam_social,
                "fetch_friends",
                side_effect=SteamServiceError("timeout", status_code=504),
            ),
            patch.object(
                steam_social,
                "fetch_service_friends",
                side_effect=SteamServiceError("cookie expired", status_code=502),
            ),
        ):
            ids = friend_requests._fetch_friend_ids(account.steam_id)

        self.assertIsNone(ids)


class CommunityFriendAjaxPayloadTests(unittest.TestCase):
    def test_send_and_cancel_friend_request_use_camel_case_sessionID(self) -> None:
        captured: list[tuple[str, dict[str, list[str]]]] = []

        def fake_request(request, *, cookie_jar=None, **kwargs):
            form = parse_qs((request.data or b"").decode("utf-8"))
            captured.append((request.full_url, form))
            return b'{"success": 1}', request.full_url

        jar = CookieJar()
        with patch.object(steam_http, "_request", side_effect=fake_request):
            steam_social.send_friend_request(
                "76561199867500123",
                cookie_jar=jar,
                session_id="abc123session",
            )
            steam_social.cancel_sent_friend_request(
                "76561199867500123",
                cookie_jar=jar,
                session_id="abc123session",
            )

        self.assertEqual(len(captured), 2)
        add_url, add_form = captured[0]
        self.assertTrue(add_url.endswith("/actions/AddFriendAjax"))
        self.assertEqual(add_form.get("sessionID"), ["abc123session"])
        self.assertNotIn("sessionid", add_form)
        self.assertEqual(add_form.get("steamid"), ["76561199867500123"])
        self.assertEqual(add_form.get("accept_invite"), ["0"])

        rm_url, rm_form = captured[1]
        self.assertTrue(rm_url.endswith("/actions/RemoveFriendAjax"))
        self.assertEqual(rm_form.get("sessionID"), ["abc123session"])
        self.assertNotIn("sessionid", rm_form)
        self.assertEqual(rm_form.get("steamid"), ["76561199867500123"])

    def test_http_400_failed_invites_result_maps_to_semantic_errors(self) -> None:
        cases = [
            (25, 409, "friend_list_full"),
            (15, 409, "target_friend_list_full"),
            (84, 429, "rate_limited"),
            (40, 409, "friend_blocked"),
            (41, 409, "friend_ignored"),
            (11, 409, "friend_blocked"),
            (24, 409, "service_account_limited"),
        ]
        jar = CookieJar()
        for eresult, expected_status, expected_code in cases:
            err = SteamServiceError(
                "Steam returned HTTP 400",
                status_code=502,
                upstream_status=400,
                response_body=f'{{"failed_invites":["76561199867500123"],"failed_invites_result":[{eresult}]}}'.encode(
                    "utf-8"
                ),
            )
            with patch.object(steam_http, "_request", side_effect=err):
                with self.assertRaises(SteamServiceError) as ctx:
                    steam_social.send_friend_request(
                        "76561199867500123",
                        cookie_jar=jar,
                        session_id="abc123session",
                    )
            self.assertEqual(ctx.exception.status_code, expected_status)
            self.assertEqual(ctx.exception.code, expected_code)

    def test_http_400_false_body_triggers_cached_session_retry(self) -> None:
        err = SteamServiceError(
            "Steam returned HTTP 400",
            status_code=502,
            upstream_status=400,
            response_body=b"false",
        )
        jar = CookieJar()
        with patch.object(steam_http, "_request", side_effect=err):
            with self.assertRaises(SteamServiceError) as ctx:
                steam_social.send_friend_request(
                    "76561199867500123",
                    cookie_jar=jar,
                    session_id="stale_sid",
                )
        self.assertEqual(ctx.exception.code, "rejected")
        self.assertTrue(ctx.exception.detail.endswith(": false"))
        self.assertTrue(friend_requests._should_retry_cached_session(ctx.exception))


if __name__ == "__main__":
    unittest.main()
