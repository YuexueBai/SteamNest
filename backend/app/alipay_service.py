"""支付宝电脑网站支付（alipay.trade.page.pay）与交易查询（alipay.trade.query）服务。

基于 ``cryptography`` 实现标准 RSA2（SHA256WithRSA）签名与验签，复用项目内置的
``http_gateway`` 长连接池与支付宝网关通信；同时兼容沙箱与正式环境。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
import json
import logging
from pathlib import Path
import re
from typing import Any, Literal
from urllib.parse import urlencode

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app import config
from app.framework.contracts import AppError
from app.framework.http_client import HttpTransportError, http_gateway
from app.security import ensure_utc

logger = logging.getLogger(__name__)

OrderType = Literal["game", "award"]

_BEIJING_TZ = timezone(timedelta(hours=8))
_OUT_TRADE_NO_RE = re.compile(r"^SN([GA])(\d+)T(\d+)$")
_SUBJECT_FORBIDDEN_RE = re.compile(r"[\r\n\t&=\\/]+")

PAID_TRADE_STATUSES = frozenset({"TRADE_SUCCESS", "TRADE_FINISHED"})


class AlipayError(AppError):
    """支付宝接入配置、签名或上游通信异常。"""


@dataclass(frozen=True)
class AlipaySettings:
    app_id: str
    gateway_url: str
    app_private_key: str
    alipay_public_key: str
    seller_id: str = ""
    sign_type: str = "RSA2"
    notify_url: str = ""
    return_url: str = ""
    timeout_seconds: float = 15.0
    is_sandbox: bool = True


@dataclass(frozen=True)
class AlipayPrecreateResult:
    out_trade_no: str
    qr_code: str
    code: str
    msg: str


@dataclass(frozen=True)
class AlipayTradeQueryResult:
    exists: bool
    paid: bool
    out_trade_no: str | None
    trade_no: str | None
    trade_status: str | None
    total_amount_cents: int | None
    buyer_logon_id: str | None
    code: str
    msg: str
    sub_code: str | None = None
    sub_msg: str | None = None


def format_amount_yuan(price_cents: int) -> str:
    """将整型分格式化为支付宝要求的 2 位小数人民币金额字符串。"""

    if price_cents <= 0:
        raise AlipayError("Order amount must be greater than zero", status_code=400)
    return f"{Decimal(price_cents) / Decimal(100):.2f}"


def parse_amount_to_cents(amount_text: str | None) -> int | None:
    """将支付宝返回的人民币元金额字符串精确转换为分。"""

    if not amount_text:
        return None
    try:
        dec = Decimal(str(amount_text).strip())
    except InvalidOperation:
        return None
    if dec < 0:
        return None
    return int((dec * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))


def build_out_trade_no(
    order_type: OrderType, order_id: int, created_at: datetime
) -> str:
    """生成幂等且跨库防碰撞的商户订单号（同一订单重复下单保持一致）。"""

    prefix = "G" if order_type == "game" else "A"
    timestamp = int(ensure_utc(created_at).timestamp())
    return f"SN{prefix}{int(order_id)}T{timestamp}"


def parse_out_trade_no(out_trade_no: str | None) -> tuple[OrderType, int, int] | None:
    """解析商户订单号，返回 ``(order_type, order_id, created_ts)``。"""

    if not out_trade_no:
        return None
    match = _OUT_TRADE_NO_RE.match(out_trade_no.strip())
    if not match:
        return None
    prefix, order_id_str, ts_str = match.groups()
    order_type: OrderType = "game" if prefix == "G" else "award"
    return order_type, int(order_id_str), int(ts_str)


def sanitize_subject(subject: str, max_length: int = 96) -> str:
    """清洗订单标题中的特殊控制/分隔字符并截断，满足支付宝标题规范。"""

    cleaned = _SUBJECT_FORBIDDEN_RE.sub(" ", subject or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if not cleaned:
        return "SteamNest Order"
    return cleaned[:max_length]


def _read_key_material(raw_value: str) -> str:
    text = (raw_value or "").strip()
    if not text:
        return ""
    if (
        "BEGIN " not in text
        and "\n" not in text
        and text.lower().endswith(".pem")
        and Path(text).is_file()
    ):
        return Path(text).read_text(encoding="utf-8").strip()
    return text.replace("\\n", "\n").strip()


def _wrap_pem(body: str, label: str) -> bytes:
    compact = re.sub(r"\s+", "", body)
    lines = [compact[i : i + 64] for i in range(0, len(compact), 64)]
    pem = f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----\n"
    return pem.encode("ascii")


def load_private_key(raw_key: str) -> rsa.RSAPrivateKey:
    """兼容完整 PEM（PKCS8 / PKCS1）与单行裸 Base64 私钥。"""

    material = _read_key_material(raw_key)
    if not material:
        raise AlipayError("ALIPAY_APP_PRIVATE_KEY is not configured", status_code=503)

    candidates: list[bytes]
    if "-----BEGIN " in material:
        candidates = [material.encode("utf-8")]
    else:
        candidates = [
            _wrap_pem(material, "PRIVATE KEY"),
            _wrap_pem(material, "RSA PRIVATE KEY"),
        ]

    last_error: Exception | None = None
    for pem_bytes in candidates:
        try:
            key = serialization.load_pem_private_key(pem_bytes, password=None)
            if not isinstance(key, rsa.RSAPrivateKey):
                raise AlipayError("ALIPAY_APP_PRIVATE_KEY must be an RSA private key", status_code=500)
            return key
        except Exception as exc:  # noqa: BLE001
            last_error = exc

    raise AlipayError(
        f"Invalid ALIPAY_APP_PRIVATE_KEY format: {last_error}",
        status_code=500,
    )


def load_public_key(raw_key: str) -> rsa.RSAPublicKey:
    """兼容完整 PEM 与单行裸 Base64 支付宝公钥。"""

    material = _read_key_material(raw_key)
    if not material:
        raise AlipayError("ALIPAY_PUBLIC_KEY is not configured", status_code=503)

    candidates: list[bytes]
    if "-----BEGIN " in material:
        candidates = [material.encode("utf-8")]
    else:
        candidates = [
            _wrap_pem(material, "PUBLIC KEY"),
            _wrap_pem(material, "RSA PUBLIC KEY"),
        ]

    last_error: Exception | None = None
    for pem_bytes in candidates:
        try:
            key = serialization.load_pem_public_key(pem_bytes)
            if not isinstance(key, rsa.RSAPublicKey):
                raise AlipayError("ALIPAY_PUBLIC_KEY must be an RSA public key", status_code=500)
            return key
        except Exception as exc:  # noqa: BLE001
            last_error = exc

    raise AlipayError(
        f"Invalid ALIPAY_PUBLIC_KEY format: {last_error}",
        status_code=500,
    )


def build_sign_content(
    params: dict[str, Any], *, exclude_sign_type: bool = False
) -> str:
    """按支付宝规范构造待签名/待验签字符串（剔除空值与 sign，按键名 ASCII 升序）。"""

    excluded = {"sign", "sign_type"} if exclude_sign_type else {"sign"}
    items: list[tuple[str, str]] = []
    for key, value in params.items():
        if key in excluded or value is None:
            continue
        text = str(value)
        if text == "":
            continue
        items.append((str(key), text))
    items.sort(key=lambda pair: pair[0])
    return "&".join(f"{k}={v}" for k, v in items)


def extract_json_object_raw(raw_body: str, field_name: str) -> str | None:
    """从支付宝响应原文中精确提取指定字段对应的原始 JSON 对象子串，用于响应验签。"""

    marker = f'"{field_name}"'
    pos = raw_body.find(marker)
    if pos < 0:
        return None
    colon = raw_body.find(":", pos + len(marker))
    if colon < 0:
        return None
    start = raw_body.find("{", colon + 1)
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(raw_body)):
        ch = raw_body[index]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return raw_body[start : index + 1]
    return None


class AlipayClient:
    """支付宝网关客户端（电脑网站支付与交易查单）。"""

    def __init__(self, settings: AlipaySettings) -> None:
        self.settings = settings
        self._private_key = load_private_key(settings.app_private_key)
        self._public_key = load_public_key(settings.alipay_public_key)

    def sign_text(self, content: str) -> str:
        signature = self._private_key.sign(
            content.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("ascii")

    def verify_text(self, content: str, sign: str | None) -> bool:
        if not sign:
            return False
        try:
            signature_bytes = base64.b64decode(sign.strip().encode("ascii"))
        except Exception:  # noqa: BLE001
            return False
        try:
            self._public_key.verify(
                signature_bytes,
                content.encode("utf-8"),
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            return True
        except InvalidSignature:
            return False

    def sign_params(self, params: dict[str, Any]) -> str:
        unsigned = build_sign_content(params, exclude_sign_type=False)
        return self.sign_text(unsigned)

    def verify_callback_params(self, params: dict[str, Any]) -> bool:
        """验证支付宝同步回跳（return_url）或异步通知（notify_url）签名。"""

        sign = params.get("sign")
        if not isinstance(sign, str) or not sign.strip():
            return False
        sign_type = str(params.get("sign_type") or "RSA2").strip().upper()
        if sign_type != "RSA2":
            return False
        unsigned = build_sign_content(params, exclude_sign_type=True)
        return self.verify_text(unsigned, sign)

    def verify_gateway_response(
        self, raw_body: str, response_key: str, sign: str | None
    ) -> bool:
        """验证支付宝网关同步 JSON 响应体签名。"""

        if not sign:
            return False
        raw_section = extract_json_object_raw(raw_body, response_key)
        if not raw_section:
            return False
        if self.verify_text(raw_section, sign):
            return True
        # 兼容支付宝网关对 `/` 做 `\/` 转义时按反转义内容签名的情况。
        if "\\/" in raw_section:
            return self.verify_text(raw_section.replace("\\/", "/"), sign)
        return False

    def _common_params(self, method: str, biz_content: dict[str, Any]) -> dict[str, str]:
        timestamp = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "app_id": self.settings.app_id,
            "method": method,
            "format": "JSON",
            "charset": "utf-8",
            "sign_type": self.settings.sign_type,
            "timestamp": timestamp,
            "version": "1.0",
            "biz_content": json.dumps(
                biz_content, ensure_ascii=False, separators=(",", ":")
            ),
        }

    def precreate_trade(
        self,
        *,
        out_trade_no: str,
        total_amount_cents: int,
        subject: str,
        notify_url: str | None = None,
        expires_at: datetime | None = None,
    ) -> AlipayPrecreateResult:
        """调用当面付扫码接口（alipay.trade.precreate）获取付款二维码链接。"""

        biz_content: dict[str, Any] = {
            "out_trade_no": out_trade_no,
            "total_amount": format_amount_yuan(total_amount_cents),
            "subject": sanitize_subject(subject),
        }
        if expires_at is not None:
            remaining_seconds = (
                ensure_utc(expires_at) - datetime.now(timezone.utc)
            ).total_seconds()
            remaining_minutes = max(1, min(1440, int((remaining_seconds + 59) // 60)))
            biz_content["timeout_express"] = f"{remaining_minutes}m"

        params = self._common_params("alipay.trade.precreate", biz_content)
        effective_notify = (notify_url or self.settings.notify_url).strip()
        if effective_notify:
            params["notify_url"] = effective_notify
        params["sign"] = self.sign_params(params)
        form_bytes = urlencode(params, encoding="utf-8").encode("utf-8")

        try:
            response = http_gateway.request(
                "POST",
                self.settings.gateway_url,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
                    "Accept": "application/json",
                },
                data=form_bytes,
                timeout=self.settings.timeout_seconds,
            )
        except HttpTransportError as exc:
            raise AlipayError(
                f"Unable to reach Alipay gateway: {exc.message}",
                status_code=exc.status_code,
            ) from exc

        raw_text = _decode_gateway_body(response.body, response.headers.get("content-type"))
        try:
            payload = json.loads(raw_text)
        except ValueError as exc:
            logger.warning("Invalid JSON from Alipay precreate: %s", raw_text[:240])
            raise AlipayError("Invalid response from Alipay gateway", status_code=502) from exc

        response_key = "alipay_trade_precreate_response"
        body = payload.get(response_key)
        if not isinstance(body, dict):
            raise AlipayError("Unexpected response structure from Alipay gateway", status_code=502)

        sign = payload.get("sign")
        if sign and not self.verify_gateway_response(raw_text, response_key, str(sign)):
            raise AlipayError(
                "Failed to verify Alipay gateway response signature",
                status_code=502,
                code="alipay_invalid_signature",
            )

        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        sub_code = str(body.get("sub_code")) if body.get("sub_code") else None
        sub_msg = str(body.get("sub_msg")) if body.get("sub_msg") else None

        if code != "10000":
            detail = sub_msg or msg or "Alipay QR precreate failed"
            raise AlipayError(
                f"Alipay precreate error ({sub_code or code}): {detail}",
                status_code=409 if sub_code == "ACQ.TRADE_HAS_SUCCESS" else 502,
                code="alipay_trade_has_success" if sub_code == "ACQ.TRADE_HAS_SUCCESS" else "alipay_precreate_error",
            )

        qr_code = str(body.get("qr_code") or "").strip()
        if not qr_code:
            raise AlipayError("Alipay gateway did not return qr_code", status_code=502)

        return AlipayPrecreateResult(
            out_trade_no=str(body.get("out_trade_no") or out_trade_no),
            qr_code=qr_code,
            code=code,
            msg=msg,
        )

    def query_trade(
        self,
        *,
        out_trade_no: str | None = None,
        trade_no: str | None = None,
    ) -> AlipayTradeQueryResult:
        """服务端主动调用 alipay.trade.query 查询支付宝侧真实交易状态。"""

        if not out_trade_no and not trade_no:
            raise AlipayError("out_trade_no or trade_no is required", status_code=400)

        biz_content: dict[str, Any] = {}
        if out_trade_no:
            biz_content["out_trade_no"] = out_trade_no
        if trade_no:
            biz_content["trade_no"] = trade_no

        params = self._common_params("alipay.trade.query", biz_content)
        params["sign"] = self.sign_params(params)
        form_bytes = urlencode(params, encoding="utf-8").encode("utf-8")

        try:
            response = http_gateway.request(
                "POST",
                self.settings.gateway_url,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
                    "Accept": "application/json",
                },
                data=form_bytes,
                timeout=self.settings.timeout_seconds,
            )
        except HttpTransportError as exc:
            raise AlipayError(
                f"Unable to reach Alipay gateway: {exc.message}",
                status_code=exc.status_code,
            ) from exc

        raw_text = _decode_gateway_body(response.body, response.headers.get("content-type"))
        try:
            payload = json.loads(raw_text)
        except ValueError as exc:
            logger.warning("Invalid JSON from Alipay gateway: %s", raw_text[:240])
            raise AlipayError("Invalid response from Alipay gateway", status_code=502) from exc

        response_key = "alipay_trade_query_response"
        body = payload.get(response_key)
        if not isinstance(body, dict):
            raise AlipayError("Unexpected response structure from Alipay gateway", status_code=502)

        sign = payload.get("sign")
        if sign and not self.verify_gateway_response(raw_text, response_key, str(sign)):
            raise AlipayError(
                "Failed to verify Alipay gateway response signature",
                status_code=502,
                code="alipay_invalid_signature",
            )

        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        sub_code = str(body.get("sub_code")) if body.get("sub_code") else None
        sub_msg = str(body.get("sub_msg")) if body.get("sub_msg") else None

        if code == "40004" and sub_code == "ACQ.TRADE_NOT_EXIST":
            return AlipayTradeQueryResult(
                exists=False,
                paid=False,
                out_trade_no=out_trade_no,
                trade_no=trade_no,
                trade_status=None,
                total_amount_cents=None,
                buyer_logon_id=None,
                code=code,
                msg=msg,
                sub_code=sub_code,
                sub_msg=sub_msg,
            )

        if code != "10000":
            detail = sub_msg or msg or "Alipay trade query failed"
            raise AlipayError(
                f"Alipay query error ({sub_code or code}): {detail}",
                status_code=502,
                code="alipay_query_error",
            )

        trade_status = str(body.get("trade_status") or "").strip().upper() or None
        return AlipayTradeQueryResult(
            exists=True,
            paid=trade_status in PAID_TRADE_STATUSES,
            out_trade_no=str(body.get("out_trade_no") or out_trade_no or "") or None,
            trade_no=str(body.get("trade_no") or trade_no or "") or None,
            trade_status=trade_status,
            total_amount_cents=parse_amount_to_cents(body.get("total_amount")),
            buyer_logon_id=str(body.get("buyer_logon_id")) if body.get("buyer_logon_id") else None,
            code=code,
            msg=msg,
            sub_code=sub_code,
            sub_msg=sub_msg,
        )


def _decode_gateway_body(raw: bytes, content_type: str | None) -> str:
    """支付宝网关有时以 GBK 返回，优先按 Content-Type 解码并自动回退。"""

    charset = None
    if content_type:
        match = re.search(r"charset=([A-Za-z0-9_-]+)", content_type, re.IGNORECASE)
        if match:
            charset = match.group(1)
    for encoding in (charset, "utf-8", "gb18030"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def is_alipay_configured() -> bool:
    return bool(
        config.ALIPAY_APP_ID
        and config.ALIPAY_APP_PRIVATE_KEY
        and config.ALIPAY_PUBLIC_KEY
    )


def is_alipay_enabled() -> bool:
    return config.STEAM_PAYMENT_MODE == "alipay" and is_alipay_configured()


@lru_cache(maxsize=1)
def _cached_default_client() -> AlipayClient:
    settings = AlipaySettings(
        app_id=config.ALIPAY_APP_ID,
        gateway_url=config.ALIPAY_GATEWAY_URL,
        app_private_key=config.ALIPAY_APP_PRIVATE_KEY,
        alipay_public_key=config.ALIPAY_PUBLIC_KEY,
        seller_id=config.ALIPAY_SELLER_ID,
        sign_type=config.ALIPAY_SIGN_TYPE,
        notify_url=config.ALIPAY_NOTIFY_URL,
        return_url=config.ALIPAY_RETURN_URL,
        timeout_seconds=config.ALIPAY_TIMEOUT_SECONDS,
        is_sandbox=config.ALIPAY_IS_SANDBOX,
    )
    return AlipayClient(settings)


def get_alipay_client() -> AlipayClient:
    if not is_alipay_configured():
        raise AlipayError("Alipay payment is not configured", status_code=503)
    return _cached_default_client()
