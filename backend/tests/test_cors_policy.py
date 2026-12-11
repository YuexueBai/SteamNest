"""CORS 白名单解析与中间件行为测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi import FastAPI  # noqa: E402

from app import main  # noqa: E402
from app.core.config import _parse_cors_origins  # noqa: E402


class ParseCorsOriginsTests(unittest.TestCase):
    def test_empty_and_blank_config_disables_cors(self) -> None:
        self.assertEqual((), _parse_cors_origins(""))
        self.assertEqual((), _parse_cors_origins("  ,  ,\t"))

    def test_duplicates_are_dropped_while_order_is_kept(self) -> None:
        self.assertEqual(
            ("https://b.example", "http://a.example"),
            _parse_cors_origins(" https://b.example , http://a.example,https://b.example "),
        )

    def test_scheme_host_and_default_port_are_normalized(self) -> None:
        self.assertEqual(("http://example.com",), _parse_cors_origins("HTTP://Example.COM:80/"))
        self.assertEqual(("https://example.com",), _parse_cors_origins("https://EXAMPLE.com:443"))
        self.assertEqual(("https://example.com:8443",), _parse_cors_origins("https://example.com:8443"))

    def test_ipv6_loopback_origin_is_kept(self) -> None:
        self.assertEqual(("http://[::1]:5173",), _parse_cors_origins("http://[::1]:5173"))

    def test_idn_host_is_normalized_to_punycode(self) -> None:
        self.assertEqual(("https://xn--fsq.com",), _parse_cors_origins("https://例.com"))

    def test_invalid_origins_are_rejected_with_the_offending_value(self) -> None:
        for raw in (
            "*",
            "null",
            "example.com",
            "ftp://example.com",
            "http://*",
            "http://*.example.com",
            "https://exa mple.com",
            "http://example.com/path",
            "http://example.com/?a=1",
            "https://example.com#frag",
            "http://user:pass@example.com",
            "http://example.com:notaport",
            "http://example.com:70000",
            "http://example.com:0",
            "http://example.com:",
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    _parse_cors_origins(raw)
                self.assertIn(raw, str(ctx.exception))


def _probe_app() -> FastAPI:
    target = FastAPI()

    @target.get("/probe")
    def probe_get() -> dict[str, bool]:
        return {"ok": True}

    @target.post("/probe")
    def probe_post() -> dict[str, bool]:
        return {"ok": True}

    return target


def _run_asgi(
    target: FastAPI, method: str, path: str, headers: dict[str, str]
) -> tuple[int, dict[str, str]]:
    sent: list[dict] = []

    async def receive() -> dict:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (name.lower().encode("latin-1"), value.encode("latin-1"))
            for name, value in headers.items()
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }

    asyncio.run(target(scope, receive, send))
    start = next(message for message in sent if message["type"] == "http.response.start")
    response_headers = {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in start["headers"]
    }
    return start["status"], response_headers


class ConfigureCorsTests(unittest.TestCase):
    def test_allowed_origin_preflight_returns_200_with_header(self) -> None:
        target = _probe_app()
        with patch.object(main, "CORS_ALLOWED_ORIGINS", ("http://127.0.0.1:5173",)):
            main.configure_cors(target)
        status, headers = _run_asgi(
            target,
            "OPTIONS",
            "/probe",
            {
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type",
            },
        )
        self.assertEqual(200, status)
        self.assertEqual("http://127.0.0.1:5173", headers.get("access-control-allow-origin"))

    def test_disallowed_origin_preflight_returns_400_without_header(self) -> None:
        target = _probe_app()
        with patch.object(main, "CORS_ALLOWED_ORIGINS", ("http://127.0.0.1:5173",)):
            main.configure_cors(target)
        status, headers = _run_asgi(
            target,
            "OPTIONS",
            "/probe",
            {
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(400, status)
        self.assertNotIn("access-control-allow-origin", headers)

    def test_disallowed_origin_simple_request_has_no_cors_header(self) -> None:
        target = _probe_app()
        with patch.object(main, "CORS_ALLOWED_ORIGINS", ("http://127.0.0.1:5173",)):
            main.configure_cors(target)
        status, headers = _run_asgi(
            target, "GET", "/probe", {"Origin": "https://evil.example"}
        )
        self.assertEqual(200, status)
        self.assertNotIn("access-control-allow-origin", headers)

    def test_empty_whitelist_adds_no_middleware_and_preflight_is_405(self) -> None:
        target = _probe_app()
        with patch.object(main, "CORS_ALLOWED_ORIGINS", ()):
            main.configure_cors(target)
        self.assertEqual([], target.user_middleware)
        status, headers = _run_asgi(
            target,
            "OPTIONS",
            "/probe",
            {
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(405, status)
        self.assertNotIn("access-control-allow-origin", headers)


if __name__ == "__main__":
    unittest.main()
