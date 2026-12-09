"""HttpGateway 按域名分流 HTTP 代理单元测试。"""

from __future__ import annotations

import base64
from email.message import Message
import gzip
from http.cookiejar import CookieJar
import http.client
import ssl
from typing import Any
import unittest
from unittest.mock import patch

from app.framework.http_client import (
    HttpGateway,
    HttpTransportError,
    _HostPool,
    _host_matches_proxy,
    _parse_proxy_url,
)


class HttpClientProxyTests(unittest.TestCase):
    def test_parse_proxy_url_supports_basic_auth_and_rejects_non_http(self) -> None:
        self.assertIsNone(_parse_proxy_url(""))
        self.assertIsNone(_parse_proxy_url("   "))

        simple = _parse_proxy_url("http://127.0.0.1:7890")
        assert simple is not None
        self.assertEqual(simple.host, "127.0.0.1")
        self.assertEqual(simple.port, 7890)
        self.assertIsNone(simple.auth_header)

        bare = _parse_proxy_url("steam-proxy:7890")
        assert bare is not None
        self.assertEqual(bare.host, "steam-proxy")
        self.assertEqual(bare.port, 7890)

        authed = _parse_proxy_url("http://alice:p%40ss@10.0.0.2:8888")
        assert authed is not None
        self.assertEqual(authed.host, "10.0.0.2")
        self.assertEqual(authed.port, 8888)
        expected = base64.b64encode(b"alice:p@ss").decode("ascii")
        self.assertEqual(authed.auth_header, f"Basic {expected}")

        with self.assertRaises(ValueError):
            _parse_proxy_url("socks5://127.0.0.1:7891")

    def test_host_matches_proxy_exact_subdomain_and_negative_cases(self) -> None:
        rules = ("steamcommunity.com",)
        self.assertTrue(_host_matches_proxy("steamcommunity.com", rules))
        self.assertTrue(_host_matches_proxy("WWW.STEAMCOMMUNITY.COM", rules))
        self.assertFalse(_host_matches_proxy("fakesteamcommunity.com", rules))
        self.assertFalse(_host_matches_proxy("store.steampowered.com", rules))
        self.assertFalse(_host_matches_proxy("checkout.steampowered.com", rules))
        self.assertFalse(_host_matches_proxy("api.steampowered.com", rules))
        self.assertFalse(_host_matches_proxy("openapi-sandbox.dl.alipaydev.com", rules))
        self.assertTrue(_host_matches_proxy("anything.example.com", ("*",)))

    def test_host_pool_uses_https_connect_tunnel_only_when_proxy_present(self) -> None:
        proxy = _parse_proxy_url("http://alice:secret@proxy.local:7890")
        assert proxy is not None
        ctx = ssl.create_default_context()

        created: list[dict[str, Any]] = []

        class FakeHTTPSConnection:
            def __init__(self, host: str, port: int, *, timeout: float, context: Any) -> None:
                self.record: dict[str, Any] = {
                    "host": host,
                    "port": port,
                    "timeout": timeout,
                    "tunnel": None,
                }
                created.append(self.record)

            def set_tunnel(
                self, host: str, port: int, headers: dict[str, str] | None = None
            ) -> None:
                self.record["tunnel"] = (host, port, headers)

        with patch("app.framework.http_client.http.client.HTTPSConnection", FakeHTTPSConnection):
            proxied_pool = _HostPool("https", "steamcommunity.com", 443, ctx, proxy=proxy)
            proxied_pool._create(5.0)
            direct_pool = _HostPool("https", "store.steampowered.com", 443, ctx, proxy=None)
            direct_pool._create(5.0)

        self.assertEqual(len(created), 2)
        self.assertEqual(created[0]["host"], "proxy.local")
        self.assertEqual(created[0]["port"], 7890)
        self.assertEqual(
            created[0]["tunnel"],
            ("steamcommunity.com", 443, {"Proxy-Authorization": proxy.auth_header}),
        )
        self.assertEqual(created[1]["host"], "store.steampowered.com")
        self.assertEqual(created[1]["port"], 443)
        self.assertIsNone(created[1]["tunnel"])

    def test_gateway_routes_only_configured_hosts_via_proxy(self) -> None:
        gateway = HttpGateway(
            proxy_url="http://user:pw@proxy.internal:7890",
            proxy_hosts=("steamcommunity.com",),
        )
        self.assertIsNotNone(gateway._proxy_for_host("steamcommunity.com"))
        self.assertIsNone(gateway._proxy_for_host("store.steampowered.com"))
        self.assertIsNone(gateway._proxy_for_host("checkout.steampowered.com"))
        self.assertIsNone(gateway._proxy_for_host("api.steampowered.com"))
        self.assertIsNone(gateway._proxy_for_host("openapi-sandbox.dl.alipaydev.com"))

        captured: list[tuple[str, str, dict[str, str]]] = []

        class FakeResponse:
            status = 200
            will_close = True
            msg = Message()

            def read(self) -> bytes:
                return b"ok"

        class FakeConn:
            sock = object()
            timeout = 5.0

            def request(
                self,
                method: str,
                target: str,
                body: Any = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                captured.append((method, target, dict(headers or {})))

            def getresponse(self) -> FakeResponse:
                return FakeResponse()

            def close(self) -> None:
                pass

        fake_pool = gateway._pool_for(
            "http", "steamcommunity.com", 80, gateway._proxy_for_host("steamcommunity.com")
        )
        with patch.object(fake_pool, "acquire", return_value=(FakeConn(), False)):
            resp = gateway.request("GET", "http://steamcommunity.com/profiles/123?xml=1")

        self.assertEqual(resp.status, 200)
        self.assertEqual(len(captured), 1)
        method, target, headers = captured[0]
        self.assertEqual(method, "GET")
        self.assertEqual(target, "http://steamcommunity.com/profiles/123?xml=1")
        assert gateway._proxy is not None
        self.assertEqual(headers.get("Proxy-Authorization"), gateway._proxy.auth_header)

    def test_gateway_decompresses_gzip_and_follows_redirect_with_cookie_jar(self) -> None:
        gateway = HttpGateway(proxy_url="", proxy_hosts=())
        jar = CookieJar()

        redirect_msg = Message()
        redirect_msg["Location"] = "https://store.steampowered.com/final"
        redirect_msg["Set-Cookie"] = "sessionid=abc123; Path=/; Domain=store.steampowered.com"

        final_msg = Message()
        final_msg["Content-Encoding"] = "gzip"
        compressed = gzip.compress(b'{"ok":true}')

        responses = [
            (302, redirect_msg, b""),
            (200, final_msg, compressed),
        ]
        seen_headers: list[dict[str, str]] = []

        class FakeResponse:
            def __init__(self, status: int, msg: Message, body: bytes) -> None:
                self.status = status
                self.msg = msg
                self._body = body
                self.will_close = True

            def read(self) -> bytes:
                return self._body

        class FakeConn:
            sock = object()
            timeout = 5.0

            def request(
                self,
                method: str,
                target: str,
                body: Any = None,
                headers: dict[str, str] | None = None,
            ) -> None:
                seen_headers.append(dict(headers or {}))

            def getresponse(self) -> FakeResponse:
                status, msg, body = responses.pop(0)
                return FakeResponse(status, msg, body)

            def close(self) -> None:
                pass

        pool = gateway._pool_for("https", "store.steampowered.com", 443, None)
        with patch.object(pool, "acquire", side_effect=[(FakeConn(), False), (FakeConn(), False)]):
            resp = gateway.request(
                "GET",
                "https://store.steampowered.com/start",
                cookie_jar=jar,
            )

        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.url, "https://store.steampowered.com/final")
        self.assertEqual(resp.body, b'{"ok":true}')
        self.assertEqual(len(seen_headers), 2)
        self.assertIn("sessionid=abc123", seen_headers[1].get("Cookie", ""))

    def test_gateway_retries_once_on_stale_reused_connection(self) -> None:
        gateway = HttpGateway(proxy_url="", proxy_hosts=())

        class StaleConn:
            sock = object()
            timeout = 5.0

            def request(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def getresponse(self) -> Any:
                raise http.client.RemoteDisconnected("closed")

            def close(self) -> None:
                pass

        class FreshResponse:
            status = 200
            will_close = True
            msg = Message()

            def read(self) -> bytes:
                return b"recovered"

        class FreshConn:
            sock = object()
            timeout = 5.0

            def request(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def getresponse(self) -> FreshResponse:
                return FreshResponse()

            def close(self) -> None:
                pass

        pool = gateway._pool_for("https", "api.steampowered.com", 443, None)
        with patch.object(
            pool, "acquire", side_effect=[(StaleConn(), True), (FreshConn(), False)]
        ):
            resp = gateway.request("GET", "https://api.steampowered.com/ping")

        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.body, b"recovered")

    def test_gateway_never_retries_non_idempotent_post_on_stale_reused_connection(self) -> None:
        gateway = HttpGateway(proxy_url="", proxy_hosts=())
        request_calls = 0

        class StalePostConn:
            sock = object()
            timeout = 5.0

            def request(self, *_args: Any, **_kwargs: Any) -> None:
                nonlocal request_calls
                request_calls += 1

            def getresponse(self) -> Any:
                raise http.client.RemoteDisconnected("closed after server processed POST")

            def close(self) -> None:
                pass

        pool = gateway._pool_for("https", "checkout.steampowered.com", 443, None)
        with patch.object(
            pool, "acquire", side_effect=[(StalePostConn(), True), (StalePostConn(), False)]
        ) as acquire_mock:
            with self.assertRaises(HttpTransportError):
                gateway.request(
                    "POST",
                    "https://checkout.steampowered.com/checkout/finalizetransaction",
                    data=b"sessionid=abc&transid=123",
                )

        # POST 默认非幂等：既不复用陈旧连接（allow_reuse=False），也严禁透明重发。
        self.assertEqual(request_calls, 1)
        self.assertEqual(acquire_mock.call_count, 1)
        self.assertEqual(acquire_mock.call_args.kwargs.get("allow_reuse"), False)

    def test_host_pool_fresh_acquire_skips_stale_pooled_connection(self) -> None:
        pool = _HostPool("https", "checkout.steampowered.com", 443, ssl.create_default_context())
        stale_conn = object()
        fresh_conn = object()
        pool._queue.put_nowait((stale_conn, 10**12))  # type: ignore[arg-type]

        with patch.object(pool, "_create", return_value=fresh_conn) as create_mock:
            conn, reused = pool.acquire(5.0, allow_reuse=False)

        self.assertIs(conn, fresh_conn)
        self.assertFalse(reused)
        create_mock.assert_called_once_with(5.0)

    def test_gateway_respects_explicit_idempotent_false_for_get(self) -> None:
        gateway = HttpGateway(proxy_url="", proxy_hosts=())

        class StaleConn:
            sock = object()
            timeout = 5.0

            def request(self, *_args: Any, **_kwargs: Any) -> None:
                pass

            def getresponse(self) -> Any:
                raise ConnectionResetError("peer reset")

            def close(self) -> None:
                pass

        pool = gateway._pool_for("https", "api.steampowered.com", 443, None)
        with patch.object(
            pool, "acquire", side_effect=[(StaleConn(), True), (StaleConn(), False)]
        ) as acquire_mock:
            with self.assertRaises(HttpTransportError):
                gateway.request(
                    "GET",
                    "https://api.steampowered.com/ping",
                    idempotent=False,
                )

        self.assertEqual(acquire_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
