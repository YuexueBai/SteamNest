"""社区奖励 webapi token 获取逻辑的单元测试。

覆盖：
1. 配置中商店域 steamLoginSecure JWT 仍在有效期时，零外部 HTTP 请求直接复用
2. 商店域 JWT 过期时，访问 /points/shop/c/awards/ 触发 jwt/refresh 并提取新 JWT（多同名 Cookie 按 exp 取最新）
3. 遇到偶发传输层错误（如 SSL EOF）自动重试一次并成功
4. CookieJar 中无有效 JWT 但商店页 data-loyaltystore 仍有 webapi_token 时的兼容回退
5. 刷新后仍无有效 JWT 且页面无 token（或跳转 /login/）时抛出 cookie_expired
"""

from __future__ import annotations

import base64
from http.cookiejar import Cookie
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.integrations.steam import awards as award_service
from app.integrations.steam import accounts as service_accounts
from app.integrations.steam import http as steam_http
from app.integrations.steam.http import SteamServiceError


def _make_jwt(steam_id: str, exp: int, aud: list[str] | None = None) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"EdDSA","typ":"JWT"}').rstrip(b"=").decode()
    payload_bytes = json.dumps(
        {"sub": steam_id, "exp": exp, "aud": aud or ["web:store"]}
    ).encode("utf-8")
    payload = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def _make_cookie(name: str, value: str, domain: str = "store.steampowered.com") -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=domain.startswith("."),
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=False,
        comment=None,
        comment_url=None,
        rest={},
        rfc2109=False,
    )


def _make_account(
    steam_id: str = "76561199385361456",
    *,
    store_jwt: str,
) -> service_accounts.ServiceAccount:
    return service_accounts.ServiceAccount(
        steam_id=steam_id,
        nickname="AwardSvc",
        cookie=f"sessionid=store_sid; steamLoginSecure={steam_id}||{store_jwt}",
        cookie_items=(
            service_accounts.ServiceCookie(
                name="steamLoginSecure",
                value=f"{steam_id}||{store_jwt}",
                domain="store.steampowered.com",
            ),
            service_accounts.ServiceCookie(
                name="steamRefresh_steam",
                value=f"{steam_id}||refresh_jwt",
                domain="login.steampowered.com",
            ),
        ),
    )


class AwardTokenRetrievalTests(unittest.TestCase):
    def setUp(self) -> None:
        award_service._invalidate_token("76561199385361456")

    def tearDown(self) -> None:
        award_service._invalidate_token("76561199385361456")

    def test_uses_unexpired_store_jwt_directly_with_zero_http_requests(self) -> None:
        fresh_jwt = _make_jwt("76561199385361456", int(time.time()) + 3600)
        account = _make_account(store_jwt=fresh_jwt)

        with patch.object(steam_http, "request_text_get_with_jar") as mock_get:
            token = award_service._get_webapi_token(account, force=False)

        self.assertEqual(token, fresh_jwt)
        mock_get.assert_not_called()

    def test_refreshes_expired_store_jwt_via_points_shop_and_picks_newest_exp(self) -> None:
        now = int(time.time())
        expired_jwt = _make_jwt("76561199385361456", now - 3600)
        refreshed_jwt = _make_jwt("76561199385361456", now + 86400)
        account = _make_account(store_jwt=expired_jwt)

        def fake_get_with_jar(url: str, jar, *args, **kwargs):
            # 模拟 Steam jwt/refresh 后向 jar 写入新的 store.steampowered.com steamLoginSecure
            jar.set_cookie(
                _make_cookie(
                    "steamLoginSecure",
                    f"{account.steam_id}%7C%7C{refreshed_jwt}",
                    ".store.steampowered.com",
                )
            )
            return '<div data-loyaltystore="{&quot;summary&quot;:{}}"></div>', url

        with patch.object(
            steam_http, "request_text_get_with_jar", side_effect=fake_get_with_jar
        ) as mock_get:
            token = award_service._get_webapi_token(account, force=False)

        self.assertEqual(token, refreshed_jwt)
        mock_get.assert_called_once()

    def test_retries_once_on_transient_transport_error(self) -> None:
        now = int(time.time())
        expired_jwt = _make_jwt("76561199385361456", now - 3600)
        refreshed_jwt = _make_jwt("76561199385361456", now + 86400)
        account = _make_account(store_jwt=expired_jwt)
        attempts = 0

        def fake_get_with_jar(url: str, jar, *args, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise SteamServiceError(
                    "Unable to reach Steam: EOF occurred in violation of protocol"
                )
            jar.set_cookie(
                _make_cookie(
                    "steamLoginSecure",
                    f"{account.steam_id}||{refreshed_jwt}",
                    "store.steampowered.com",
                )
            )
            return "<html>ok</html>", url

        with (
            patch.object(
                steam_http, "request_text_get_with_jar", side_effect=fake_get_with_jar
            ),
            patch.object(service_accounts.time, "sleep"),
        ):
            token = award_service._get_webapi_token(account, force=True)

        self.assertEqual(token, refreshed_jwt)
        self.assertEqual(attempts, 2)

    def test_falls_back_to_legacy_data_loyaltystore_token_if_present(self) -> None:
        expired_jwt = _make_jwt("76561199385361456", int(time.time()) - 3600)
        account = _make_account(store_jwt=expired_jwt)

        def fake_get_with_jar(url: str, jar, *args, **kwargs):
            return (
                '<div data-loyaltystore="{&quot;webapi_token&quot;:&quot;legacy_tok&quot;}"></div>',
                url,
            )

        with patch.object(
            steam_http, "request_text_get_with_jar", side_effect=fake_get_with_jar
        ):
            token = award_service._get_webapi_token(account, force=True)

        self.assertEqual(token, "legacy_tok")

    def test_raises_cookie_expired_when_refresh_does_not_produce_valid_token(self) -> None:
        expired_jwt = _make_jwt("76561199385361456", int(time.time()) - 3600)
        account = _make_account(store_jwt=expired_jwt)

        def fake_get_with_jar(url: str, jar, *args, **kwargs):
            return '<div data-loyaltystore="{&quot;summary&quot;:{}}"></div>', url

        with patch.object(
            steam_http, "request_text_get_with_jar", side_effect=fake_get_with_jar
        ):
            with self.assertRaises(SteamServiceError) as ctx:
                award_service._get_webapi_token(account, force=True)

        self.assertEqual(ctx.exception.code, "cookie_expired")

    def test_loyalty_request_retries_on_transient_error(self) -> None:
        fresh_jwt = _make_jwt("76561199385361456", int(time.time()) + 3600)
        account = _make_account(store_jwt=fresh_jwt)
        calls = 0

        def fake_get_json(url: str, params: dict, *args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise SteamServiceError(
                    "Unable to reach Steam: EOF occurred in violation of protocol",
                    status_code=502,
                )
            return {"response": {"reactions": []}}

        with (
            patch.object(
                award_service, "_get_webapi_token", return_value=fresh_jwt
            ),
            patch.object(
                steam_http, "request_json_get", side_effect=fake_get_json
            ),
            patch.object(award_service.time, "sleep") as mock_sleep,
        ):
            payload = award_service._loyalty_request(account, "GetReactionConfig")

        self.assertEqual(payload, {"response": {"reactions": []}})
        self.assertEqual(calls, 2)
        mock_sleep.assert_called_once_with(0.4)

    def test_fetch_awards_upstream_filters_expired_and_non_profile_awards(self) -> None:
        now = int(time.time())
        fresh_jwt = _make_jwt("76561199385361456", now + 3600)
        account = _make_account(store_jwt=fresh_jwt)
        response_payload = {
            "response": {
                "reactions": [
                    {
                        "reactionid": 24,
                        "purchaseable": True,
                        "valid_target_types": [3],
                        "available_until": 0,
                        "points_cost": 300,
                        "localized_title": {"schinese": "深思熟虑"},
                    },
                    {
                        "reactionid": 25,
                        "purchaseable": True,
                        "valid_target_types": [3],
                        "available_until": now - 10,
                        "points_cost": 600,
                        "title": "Expired",
                    },
                    {
                        "reactionid": 26,
                        "purchaseable": True,
                        "valid_target_types": [1],
                        "available_until": now + 3600,
                        "points_cost": 300,
                        "title": "ReviewOnly",
                    },
                    {
                        "reactionid": 27,
                        "purchaseable": True,
                        "valid_target_types": [3],
                        "available_until": now + 3600,
                        "points_cost": 1200,
                        "title": "FutureValid",
                    },
                ]
            }
        }

        with patch.object(
            award_service, "_loyalty_request", return_value=response_payload
        ):
            awards = award_service._fetch_awards_upstream(account)

        self.assertEqual(
            awards,
            [
                {"reactionid": "24", "title": "深思熟虑", "points_cost": 300},
                {"reactionid": "27", "title": "FutureValid", "points_cost": 1200},
            ],
        )


if __name__ == "__main__":
    unittest.main()
