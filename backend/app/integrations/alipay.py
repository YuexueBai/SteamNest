"""支付宝官方全链路支付服务（电脑网站支付 / 手机网站支付 / 查单 / 关单 / 退款）。

支持产品与接口：
- 电脑网站支付：``alipay.trade.page.pay``（``product_code=FAST_INSTANT_TRADE_PAY``，支持 ``qr_pay_mode=4`` 嵌入式扫码与整页跳转）
- 手机网站支付：``alipay.trade.wap.pay``（``product_code=QUICK_WAP_WAY``）
- 交易查询：``alipay.trade.query``
- 交易关闭：``alipay.trade.close``
- 统一退款与退款查询：``alipay.trade.refund`` / ``alipay.trade.fastpay.refund.query``

基于 ``cryptography`` 实现标准 RSA2（SHA256WithRSA）签名与验签，复用项目内置的
``http_gateway`` 长连接池与支付宝网关通信；同时兼容沙箱与正式环境。
"""

from __future__ import annotations

import base64
import csv
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import lru_cache
import html
import io
import ipaddress
import json
import logging
from pathlib import Path
import re
from typing import Any, Literal
from urllib.parse import urlencode, urlparse
import zipfile

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.core import config
from app.framework.contracts import AppError
from app.framework.http_client import HttpTransportError, http_gateway
from app.core.security import ensure_utc

logger = logging.getLogger(__name__)

OrderType = Literal["game", "award"]
AlipayCheckoutFlow = Literal["page", "wap"]

_BEIJING_TZ = timezone(timedelta(hours=8))
_OUT_TRADE_NO_RE = re.compile(r"^SN([GA])(\d+)T(\d+)$")
_REFUND_REQ_NO_RE = re.compile(r"^RF([GA])(\d+)T(\d+)$")
_SUBJECT_FORBIDDEN_RE = re.compile(r"[\r\n\t&=\\/]+")

PAID_TRADE_STATUSES = frozenset({"TRADE_SUCCESS", "TRADE_FINISHED"})
_PROD_GATEWAY_HOSTS = frozenset({"openapi.alipay.com"})
_SANDBOX_GATEWAY_HOSTS = frozenset(
    {
        "openapi-sandbox.dl.alipaydev.com",
        "openapi.alipaydev.com",
        "openapi.alipay.com",
    }
)
_LOCAL_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
_BILL_DOWNLOAD_HOST_SUFFIXES = (
    ".alipay.com",
    ".alipayobjects.com",
    ".alipaydev.com",
    ".aliyuncs.com",
)
_CHARSET_ALIASES: dict[str, str] = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "gbk": "gb18030",
    "gb2312": "gb18030",
    "gb18030": "gb18030",
}
_BILL_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_alipay_charset(charset: str | None) -> str | None:
    """将支付宝回调/表单声明的 charset 规范化为 Python 编解码名；非法编码返回 None。"""

    raw = (charset or "").strip().lower()
    if not raw:
        return "utf-8"
    return _CHARSET_ALIASES.get(raw)


def _is_public_https_url(raw_url: str) -> bool:
    cleaned = (raw_url or "").strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if (
        parsed.scheme.lower() != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
    ):
        return False
    if host in _LOCAL_LOOPBACK_HOSTS or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified:
            return False
    except ValueError:
        pass
    return True


def _is_allowed_bill_download_url(raw_url: str) -> bool:
    if not _is_public_https_url(raw_url):
        return False
    host = (urlparse(raw_url.strip()).hostname or "").strip().lower().rstrip(".")
    return any(
        host == suffix.lstrip(".") or host.endswith(suffix)
        for suffix in _BILL_DOWNLOAD_HOST_SUFFIXES
    )


def validate_gateway_url(gateway_url: str, *, is_sandbox: bool) -> str:
    """校验支付宝网关地址为官方 HTTPS 白名单域名，禁止 HTTP 或任意外部代理地址。"""

    cleaned = (gateway_url or "").strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    allowed_hosts = _SANDBOX_GATEWAY_HOSTS if is_sandbox else _PROD_GATEWAY_HOSTS
    if (
        parsed.scheme.lower() != "https"
        or not host
        or host not in allowed_hosts
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AlipayError(
            f"Disallowed Alipay gateway URL: {cleaned!r}",
            status_code=500,
            code="alipay_invalid_gateway",
        )
    return cleaned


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
class AlipayPagePayResult:
    """电脑网站支付 / 手机网站支付生成的跳转链接与自动提交表单。"""

    flow: Literal["page", "wap"]
    out_trade_no: str
    pay_url: str
    form_html: str
    params: dict[str, str]
    form_action: str = ""


@dataclass(frozen=True)
class AlipayBillDownloadResult:
    available: bool
    bill_date: str
    bill_type: str
    download_url: str | None
    code: str
    msg: str
    sub_code: str | None = None
    sub_msg: str | None = None


@dataclass(frozen=True)
class AlipayBillRecord:
    trade_no: str
    out_trade_no: str
    biz_type: Literal["trade", "refund"]
    amount_cents: int
    out_request_no: str | None = None
    completed_time: str | None = None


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
    send_pay_date: datetime | None = None


@dataclass(frozen=True)
class AlipayCloseResult:
    closed: bool
    already_absent: bool
    out_trade_no: str | None
    trade_no: str | None
    code: str
    msg: str
    sub_code: str | None = None
    sub_msg: str | None = None


@dataclass(frozen=True)
class AlipayRefundResult:
    accepted: bool
    fund_change: bool
    out_trade_no: str | None
    trade_no: str | None
    out_request_no: str
    refund_fee_cents: int | None
    gmt_refund_pay: str | None
    code: str
    msg: str
    sub_code: str | None = None
    sub_msg: str | None = None


@dataclass(frozen=True)
class AlipayRefundQueryResult:
    refunded: bool
    out_trade_no: str | None
    trade_no: str | None
    out_request_no: str
    refund_status: str | None
    refund_amount_cents: int | None
    total_amount_cents: int | None
    gmt_refund_pay: str | None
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


def build_refund_request_no(
    order_type: OrderType, order_id: int, created_at: datetime
) -> str:
    """生成稳定幂等的退款请求号（同一全额退款重试保持一致，防止重复退款）。"""

    prefix = "G" if order_type == "game" else "A"
    timestamp = int(ensure_utc(created_at).timestamp())
    return f"RF{prefix}{int(order_id)}T{timestamp}"


def parse_refund_request_no(
    out_request_no: str | None,
) -> tuple[OrderType, int, int] | None:
    """解析退款请求号，返回 ``(order_type, order_id, created_ts)``。"""

    if not out_request_no:
        return None
    match = _REFUND_REQ_NO_RE.match(out_request_no.strip())
    if not match:
        return None
    prefix, order_id_str, ts_str = match.groups()
    order_type: OrderType = "game" if prefix == "G" else "award"
    return order_type, int(order_id_str), int(ts_str)


def format_time_expire(expires_at: datetime) -> str:
    """将 UTC/带时区截止时间换算为支付宝要求的北京时间绝对超时串 ``yyyy-MM-dd HH:mm:ss``。

    严格与本地订单 ``expires_at`` 对齐，不人为将支付宝截止时间延后于本地过期时间。
    """

    target_utc = ensure_utc(expires_at)
    return target_utc.astimezone(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def parse_alipay_beijing_time(value: str | None) -> datetime | None:
    """将支付宝返回的北京时间串（``yyyy-MM-dd HH:mm:ss``）解析为 UTC datetime。"""

    text = (value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=_BEIJING_TZ)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def build_auto_submit_form(gateway_url: str, params: dict[str, str]) -> str:
    """生成可直接渲染并自动 POST 提交到支付宝收银台的 HTML 表单。"""

    separator = "&" if "?" in gateway_url else "?"
    action = html.escape(f"{gateway_url}{separator}charset=utf-8", quote=True)
    hidden_inputs = "\n".join(
        f'<input type="hidden" name="{html.escape(key, quote=True)}" '
        f'value="{html.escape(value, quote=True)}" />'
        for key, value in params.items()
    )
    return (
        f'<form id="alipay_submit" name="alipay_submit" action="{action}" method="POST">\n'
        f"{hidden_inputs}\n"
        '<input type="submit" value="前往支付宝收银台" style="display:none;" />\n'
        "</form>\n"
        "<script>document.forms['alipay_submit'].submit();</script>"
    )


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


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key!r}")
        result[key] = value
    return result


def _loads_strict_json(raw_text: str) -> Any:
    return json.loads(raw_text, object_pairs_hook=_reject_duplicate_json_keys)


def _skip_ws(text: str, index: int) -> int:
    length = len(text)
    while index < length and text[index] in " \t\r\n":
        index += 1
    return index


def _scan_json_string(text: str, index: int) -> tuple[str, int] | None:
    """从引号位置扫描完整 JSON 字符串，返回解码后的字符串与结束后的下一个下标。"""

    if index >= len(text) or text[index] != '"':
        return None
    i = index + 1
    length = len(text)
    escaped = False
    while i < length:
        ch = text[i]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            try:
                decoded = json.loads(text[index : i + 1])
            except ValueError:
                return None
            return decoded, i + 1
        i += 1
    return None


def _scan_json_value(text: str, index: int) -> int | None:
    """从值起始位置扫描单个合法 JSON 值，返回其结束后的下一个下标。"""

    index = _skip_ws(text, index)
    length = len(text)
    if index >= length:
        return None
    ch = text[index]
    if ch == '"':
        scanned = _scan_json_string(text, index)
        return scanned[1] if scanned is not None else None
    if ch in "{[":
        open_ch, close_ch = ch, ("}" if ch == "{" else "]")
        depth = 0
        in_string = False
        escaped = False
        for i in range(index, length):
            c = text[i]
            if in_string:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_string = False
                continue
            if c == '"':
                in_string = True
            elif c == open_ch:
                depth += 1
            elif c == close_ch:
                depth -= 1
                if depth == 0:
                    return i + 1
        return None
    # number / true / false / null
    i = index
    while i < length and text[i] not in ",}] \t\r\n":
        i += 1
    if i == index:
        return None
    return i


def extract_json_object_raw(raw_body: str, field_name: str) -> str | None:
    """按顶层 JSON 对象结构精确提取指定字段对应的原始 JSON 对象子串，用于响应验签。

    相比朴素子串查找：
    - 仅匹配顶层对象键名，绝不误匹配字符串值或嵌套对象内出现的同名片段；
    - 若顶层对象存在任何重复键，直接返回 None 拒绝解析，防范重复 key 验签绕过。
    """

    length = len(raw_body)
    pos = _skip_ws(raw_body, 0)
    if pos >= length or raw_body[pos] != "{":
        return None
    pos = _skip_ws(raw_body, pos + 1)
    if pos < length and raw_body[pos] == "}":
        return None

    seen_keys: set[str] = set()
    matched_raw: str | None = None

    while pos < length:
        scanned_key = _scan_json_string(raw_body, pos)
        if scanned_key is None:
            return None
        key_text, pos = scanned_key
        if key_text in seen_keys:
            return None
        seen_keys.add(key_text)

        pos = _skip_ws(raw_body, pos)
        if pos >= length or raw_body[pos] != ":":
            return None
        val_start = _skip_ws(raw_body, pos + 1)
        val_end = _scan_json_value(raw_body, val_start)
        if val_end is None:
            return None

        if key_text == field_name:
            if val_start < length and raw_body[val_start] == "{":
                matched_raw = raw_body[val_start:val_end]
            else:
                return None

        pos = _skip_ws(raw_body, val_end)
        if pos >= length:
            return None
        if raw_body[pos] == ",":
            pos = _skip_ws(raw_body, pos + 1)
            continue
        if raw_body[pos] == "}":
            tail = _skip_ws(raw_body, pos + 1)
            return matched_raw if tail == length else None
        return None
    return None


class AlipayClient:
    """支付宝网关客户端（电脑网站支付与交易查单）。"""

    def __init__(self, settings: AlipaySettings) -> None:
        validate_gateway_url(settings.gateway_url, is_sandbox=settings.is_sandbox)
        self.settings = settings
        self._private_key = load_private_key(settings.app_private_key)
        self._public_key = load_public_key(settings.alipay_public_key)

    def sign_text(self, content: str, *, charset: str = "utf-8") -> str:
        encoding = normalize_alipay_charset(charset)
        if encoding is None:
            raise AlipayError(f"Unsupported Alipay charset: {charset!r}", status_code=400)
        signature = self._private_key.sign(
            content.encode(encoding),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("ascii")

    def verify_text(
        self, content: str, sign: str | None, *, charset: str = "utf-8"
    ) -> bool:
        if not sign:
            return False
        encoding = normalize_alipay_charset(charset)
        if encoding is None:
            return False
        try:
            signature_bytes = base64.b64decode(sign.strip().encode("ascii"))
            payload_bytes = content.encode(encoding)
        except Exception:  # noqa: BLE001
            return False
        try:
            self._public_key.verify(
                signature_bytes,
                payload_bytes,
                padding.PKCS1v15(),
                hashes.SHA256(),
            )
            return True
        except InvalidSignature:
            return False

    def sign_params(self, params: dict[str, Any]) -> str:
        unsigned = build_sign_content(params, exclude_sign_type=False)
        charset = str(params.get("charset") or "utf-8")
        return self.sign_text(unsigned, charset=charset)

    def verify_callback_params(self, params: dict[str, Any]) -> bool:
        """验证支付宝同步回跳（return_url）或异步通知（notify_url）签名（按回调 charset 验签）。"""

        sign = params.get("sign")
        if not isinstance(sign, str) or not sign.strip():
            return False
        sign_type = str(params.get("sign_type") or "RSA2").strip().upper()
        if sign_type != "RSA2":
            return False
        charset = normalize_alipay_charset(
            str(params.get("charset")) if params.get("charset") is not None else None
        )
        if charset is None:
            return False
        unsigned = build_sign_content(params, exclude_sign_type=True)
        return self.verify_text(unsigned, sign, charset=charset)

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

    def _post_gateway_json(
        self,
        method: str,
        biz_content: dict[str, Any],
        response_key: str,
        *,
        notify_url: str | None = None,
    ) -> dict[str, Any]:
        """向支付宝开放平台网关发起服务端同步请求并完成 RSA2 响应验签。"""

        params = self._common_params(method, biz_content)
        if notify_url:
            params["notify_url"] = notify_url.strip()
        params["sign"] = self.sign_params(params)
        form_bytes = urlencode(params, encoding="utf-8").encode("utf-8")

        gateway_url = validate_gateway_url(
            self.settings.gateway_url, is_sandbox=self.settings.is_sandbox
        )
        try:
            response = http_gateway.request(
                "POST",
                gateway_url,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=utf-8",
                    "Accept": "application/json",
                },
                data=form_bytes,
                timeout=self.settings.timeout_seconds,
                follow_redirects=False,
            )
        except HttpTransportError as exc:
            raise AlipayError(
                f"Unable to reach Alipay gateway: {exc.message}",
                status_code=exc.status_code,
            ) from exc

        if 300 <= response.status < 400:
            logger.warning(
                "Alipay gateway returned unexpected HTTP %s redirect for %s",
                response.status,
                method,
            )
            raise AlipayError(
                "Unexpected redirect from Alipay gateway",
                status_code=502,
                code="alipay_unexpected_redirect",
            )

        raw_text = _decode_gateway_body(response.body, response.headers.get("content-type"))
        try:
            payload = _loads_strict_json(raw_text)
        except ValueError as exc:
            logger.warning("Invalid JSON from Alipay %s: %s", method, raw_text[:240])
            raise AlipayError("Invalid response from Alipay gateway", status_code=502) from exc

        if not isinstance(payload, dict):
            raise AlipayError("Unexpected response structure from Alipay gateway", status_code=502)

        sign = payload.get("sign")
        if not isinstance(sign, str) or not sign.strip():
            raise AlipayError(
                "Missing Alipay gateway response signature",
                status_code=502,
                code="alipay_missing_signature",
            )

        raw_section = extract_json_object_raw(raw_text, response_key)
        if not raw_section:
            raise AlipayError("Unexpected response structure from Alipay gateway", status_code=502)

        verified = self.verify_text(raw_section, sign) or (
            "\\/" in raw_section and self.verify_text(raw_section.replace("\\/", "/"), sign)
        )
        if not verified:
            raise AlipayError(
                "Failed to verify Alipay gateway response signature",
                status_code=502,
                code="alipay_invalid_signature",
            )

        try:
            body = _loads_strict_json(raw_section)
        except ValueError as exc:
            raise AlipayError("Invalid response section from Alipay gateway", status_code=502) from exc
        if not isinstance(body, dict):
            raise AlipayError("Unexpected response structure from Alipay gateway", status_code=502)
        return body

    def build_page_pay(
        self,
        *,
        out_trade_no: str,
        total_amount_cents: int,
        subject: str,
        return_url: str | None = None,
        notify_url: str | None = None,
        expires_at: datetime | None = None,
        qr_pay_mode: str | None = None,
        qrcode_width: int | None = None,
    ) -> AlipayPagePayResult:
        """构造电脑网站支付（``alipay.trade.page.pay``）签名跳转链接与自动提交表单。"""

        biz_content: dict[str, Any] = {
            "out_trade_no": out_trade_no,
            "product_code": "FAST_INSTANT_TRADE_PAY",
            "total_amount": format_amount_yuan(total_amount_cents),
            "subject": sanitize_subject(subject),
        }
        if expires_at is not None:
            biz_content["time_expire"] = format_time_expire(expires_at)
        if qr_pay_mode in ("0", "1", "2", "3", "4"):
            biz_content["qr_pay_mode"] = qr_pay_mode
            if qr_pay_mode == "4" and qrcode_width and qrcode_width > 0:
                biz_content["qrcode_width"] = int(qrcode_width)

        params = self._common_params("alipay.trade.page.pay", biz_content)
        # 显式传空字符串 ""（例如 qr_pay_mode=4 iframe 内嵌）时不带 return_url，避免同步回跳挤进小框。
        effective_return = (
            self.settings.return_url.strip()
            if return_url is None
            else return_url.strip()
        )
        if effective_return:
            params["return_url"] = effective_return
        effective_notify = (notify_url or self.settings.notify_url).strip()
        if effective_notify:
            params["notify_url"] = effective_notify
        params["sign"] = self.sign_params(params)

        separator = "&" if "?" in self.settings.gateway_url else "?"
        pay_url = f"{self.settings.gateway_url}{separator}{urlencode(params, encoding='utf-8')}"
        form_action = f"{self.settings.gateway_url}{separator}charset=utf-8"
        form_html = build_auto_submit_form(self.settings.gateway_url, params)
        return AlipayPagePayResult(
            flow="page",
            out_trade_no=out_trade_no,
            pay_url=pay_url,
            form_html=form_html,
            params=params,
            form_action=form_action,
        )

    def build_wap_pay(
        self,
        *,
        out_trade_no: str,
        total_amount_cents: int,
        subject: str,
        return_url: str | None = None,
        notify_url: str | None = None,
        quit_url: str | None = None,
        expires_at: datetime | None = None,
    ) -> AlipayPagePayResult:
        """构造手机网站支付（``alipay.trade.wap.pay``）签名跳转链接与自动提交表单。"""

        biz_content: dict[str, Any] = {
            "out_trade_no": out_trade_no,
            "product_code": "QUICK_WAP_WAY",
            "total_amount": format_amount_yuan(total_amount_cents),
            "subject": sanitize_subject(subject),
        }
        if quit_url and quit_url.strip():
            biz_content["quit_url"] = quit_url.strip()[:400]
        if expires_at is not None:
            biz_content["time_expire"] = format_time_expire(expires_at)

        params = self._common_params("alipay.trade.wap.pay", biz_content)
        effective_return = (
            self.settings.return_url.strip()
            if return_url is None
            else return_url.strip()
        )
        if effective_return:
            params["return_url"] = effective_return
        effective_notify = (notify_url or self.settings.notify_url).strip()
        if effective_notify:
            params["notify_url"] = effective_notify
        params["sign"] = self.sign_params(params)

        separator = "&" if "?" in self.settings.gateway_url else "?"
        pay_url = f"{self.settings.gateway_url}{separator}{urlencode(params, encoding='utf-8')}"
        form_action = f"{self.settings.gateway_url}{separator}charset=utf-8"
        form_html = build_auto_submit_form(self.settings.gateway_url, params)
        return AlipayPagePayResult(
            flow="wap",
            out_trade_no=out_trade_no,
            pay_url=pay_url,
            form_html=form_html,
            params=params,
            form_action=form_action,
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

        body = self._post_gateway_json(
            "alipay.trade.query",
            biz_content,
            "alipay_trade_query_response",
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
            send_pay_date=parse_alipay_beijing_time(body.get("send_pay_date")),
        )

    def close_trade(
        self,
        *,
        out_trade_no: str | None = None,
        trade_no: str | None = None,
    ) -> AlipayCloseResult:
        """调用 ``alipay.trade.close`` 关闭支付宝侧尚未付款的交易，防止取消/超时后晚到支付。"""

        if not out_trade_no and not trade_no:
            raise AlipayError("out_trade_no or trade_no is required", status_code=400)

        biz_content: dict[str, Any] = {}
        if out_trade_no:
            biz_content["out_trade_no"] = out_trade_no
        if trade_no:
            biz_content["trade_no"] = trade_no

        body = self._post_gateway_json(
            "alipay.trade.close",
            biz_content,
            "alipay_trade_close_response",
        )
        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        sub_code = str(body.get("sub_code")) if body.get("sub_code") else None
        sub_msg = str(body.get("sub_msg")) if body.get("sub_msg") else None

        if code == "10000":
            return AlipayCloseResult(
                closed=True,
                already_absent=False,
                out_trade_no=str(body.get("out_trade_no") or out_trade_no or "") or None,
                trade_no=str(body.get("trade_no") or trade_no or "") or None,
                code=code,
                msg=msg,
                sub_code=sub_code,
                sub_msg=sub_msg,
            )

        if code == "40004" and sub_code in (
            "ACQ.TRADE_NOT_EXIST",
            "ACQ.TRADE_STATUS_ERROR",
        ):
            return AlipayCloseResult(
                closed=False,
                already_absent=(sub_code == "ACQ.TRADE_NOT_EXIST"),
                out_trade_no=out_trade_no,
                trade_no=trade_no,
                code=code,
                msg=msg,
                sub_code=sub_code,
                sub_msg=sub_msg,
            )

        detail = sub_msg or msg or "Alipay trade close failed"
        raise AlipayError(
            f"Alipay close error ({sub_code or code}): {detail}",
            status_code=502,
            code="alipay_close_error",
        )

    def refund_trade(
        self,
        *,
        out_trade_no: str | None = None,
        trade_no: str | None = None,
        refund_amount_cents: int,
        out_request_no: str,
        refund_reason: str | None = None,
    ) -> AlipayRefundResult:
        """调用 ``alipay.trade.refund`` 发起原路退款（以 ``out_request_no`` 保证幂等）。"""

        if not out_trade_no and not trade_no:
            raise AlipayError("out_trade_no or trade_no is required", status_code=400)
        if not out_request_no or not out_request_no.strip():
            raise AlipayError("out_request_no is required", status_code=400)

        biz_content: dict[str, Any] = {
            "refund_amount": format_amount_yuan(refund_amount_cents),
            "out_request_no": out_request_no.strip()[:64],
        }
        if out_trade_no:
            biz_content["out_trade_no"] = out_trade_no
        if trade_no:
            biz_content["trade_no"] = trade_no
        if refund_reason:
            biz_content["refund_reason"] = sanitize_subject(refund_reason, max_length=256)

        body = self._post_gateway_json(
            "alipay.trade.refund",
            biz_content,
            "alipay_trade_refund_response",
        )
        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        sub_code = str(body.get("sub_code")) if body.get("sub_code") else None
        sub_msg = str(body.get("sub_msg")) if body.get("sub_msg") else None

        if code != "10000":
            detail = sub_msg or msg or "Alipay refund failed"
            raise AlipayError(
                f"Alipay refund error ({sub_code or code}): {detail}",
                status_code=502,
                code="alipay_refund_error",
            )

        fund_change = str(body.get("fund_change") or "").strip().upper() == "Y"
        return AlipayRefundResult(
            accepted=True,
            fund_change=fund_change,
            out_trade_no=str(body.get("out_trade_no") or out_trade_no or "") or None,
            trade_no=str(body.get("trade_no") or trade_no or "") or None,
            out_request_no=out_request_no.strip(),
            refund_fee_cents=parse_amount_to_cents(body.get("refund_fee")),
            gmt_refund_pay=str(body.get("gmt_refund_pay")) if body.get("gmt_refund_pay") else None,
            code=code,
            msg=msg,
            sub_code=sub_code,
            sub_msg=sub_msg,
        )

    def query_refund(
        self,
        *,
        out_trade_no: str | None = None,
        trade_no: str | None = None,
        out_request_no: str,
    ) -> AlipayRefundQueryResult:
        """调用 ``alipay.trade.fastpay.refund.query`` 核验指定退款单的真实到账状态。"""

        if not out_trade_no and not trade_no:
            raise AlipayError("out_trade_no or trade_no is required", status_code=400)
        if not out_request_no or not out_request_no.strip():
            raise AlipayError("out_request_no is required", status_code=400)

        req_no = out_request_no.strip()[:64]
        biz_content: dict[str, Any] = {
            "out_request_no": req_no,
            "query_options": ["gmt_refund_pay"],
        }
        if out_trade_no:
            biz_content["out_trade_no"] = out_trade_no
        if trade_no:
            biz_content["trade_no"] = trade_no

        body = self._post_gateway_json(
            "alipay.trade.fastpay.refund.query",
            biz_content,
            "alipay_trade_fastpay_refund_query_response",
        )
        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        sub_code = str(body.get("sub_code")) if body.get("sub_code") else None
        sub_msg = str(body.get("sub_msg")) if body.get("sub_msg") else None

        if code != "10000":
            detail = sub_msg or msg or "Alipay refund query failed"
            raise AlipayError(
                f"Alipay refund query error ({sub_code or code}): {detail}",
                status_code=502,
                code="alipay_refund_query_error",
            )

        refund_status = str(body.get("refund_status") or "").strip().upper() or None
        refund_amount_cents = parse_amount_to_cents(body.get("refund_amount"))
        returned_req_no = str(body.get("out_request_no") or "").strip() or None
        refunded = refund_status == "REFUND_SUCCESS" or (
            refund_status is None
            and refund_amount_cents is not None
            and refund_amount_cents > 0
            and returned_req_no == req_no
        )
        return AlipayRefundQueryResult(
            refunded=refunded,
            out_trade_no=str(body.get("out_trade_no") or out_trade_no or "") or None,
            trade_no=str(body.get("trade_no") or trade_no or "") or None,
            out_request_no=returned_req_no or req_no,
            refund_status=refund_status,
            refund_amount_cents=refund_amount_cents,
            total_amount_cents=parse_amount_to_cents(body.get("total_amount")),
            gmt_refund_pay=str(body.get("gmt_refund_pay")) if body.get("gmt_refund_pay") else None,
            code=code,
            msg=msg,
            sub_code=sub_code,
            sub_msg=sub_msg,
        )

    def query_bill_download_url(
        self,
        bill_date: str,
        *,
        bill_type: str = "trade",
    ) -> AlipayBillDownloadResult:
        """调用 ``alipay.data.dataservice.bill.downloadurl.query`` 查询 T+1 日对账单下载地址。"""

        cleaned_date = (bill_date or "").strip()
        if not _BILL_DATE_RE.match(cleaned_date):
            raise AlipayError("bill_date must be in YYYY-MM-DD format", status_code=400)
        cleaned_type = (bill_type or "trade").strip() or "trade"

        body = self._post_gateway_json(
            "alipay.data.dataservice.bill.downloadurl.query",
            {"bill_type": cleaned_type, "bill_date": cleaned_date},
            "alipay_data_dataservice_bill_downloadurl_query_response",
        )
        code = str(body.get("code") or "")
        msg = str(body.get("msg") or "")
        sub_code = str(body.get("sub_code")) if body.get("sub_code") else None
        sub_msg = str(body.get("sub_msg")) if body.get("sub_msg") else None

        if code == "40004" and (sub_code or "").upper() in (
            "ISP.BILL_NOT_EXIST",
            "ISP.BILL_NOT_GENERATED",
        ):
            return AlipayBillDownloadResult(
                available=False,
                bill_date=cleaned_date,
                bill_type=cleaned_type,
                download_url=None,
                code=code,
                msg=msg,
                sub_code=sub_code,
                sub_msg=sub_msg,
            )

        if code != "10000":
            detail = sub_msg or msg or "Alipay bill download URL query failed"
            raise AlipayError(
                f"Alipay bill query error ({sub_code or code}): {detail}",
                status_code=502,
                code="alipay_bill_query_error",
            )

        download_url = str(body.get("bill_download_url") or "").strip() or None
        return AlipayBillDownloadResult(
            available=bool(download_url),
            bill_date=cleaned_date,
            bill_type=cleaned_type,
            download_url=download_url,
            code=code,
            msg=msg,
            sub_code=sub_code,
            sub_msg=sub_msg,
        )


def parse_alipay_bill_csv_bytes(raw_bytes: bytes) -> list[AlipayBillRecord]:
    """解析支付宝对账单 CSV（兼容 ZIP 压缩包与 GB18030/UTF-8 编码）。"""

    csv_payloads: list[bytes] = []
    if raw_bytes.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as archive:
            for name in archive.namelist():
                lower = name.lower()
                if not lower.endswith(".csv"):
                    continue
                # 跳过汇总表，只解析明细表（支付宝明细文件名通常不含“汇总”）。
                if "汇总" in name or "summary" in lower:
                    continue
                csv_payloads.append(archive.read(name))
    else:
        csv_payloads.append(raw_bytes)

    records: list[AlipayBillRecord] = []
    for payload in csv_payloads:
        if not payload.strip():
            continue
        text: str | None = None
        # 优先按 UTF-8（含 BOM）再按 GB18030 尝试，且必须命中合法表头列名，避免误解码静默返回空列表。
        for encoding in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                candidate = payload.decode(encoding)
            except UnicodeDecodeError:
                continue
            non_comment = [
                line
                for line in candidate.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            if not non_comment:
                text = candidate
                break
            header_line = non_comment[0]
            if "商户订单号" in header_line or "out_trade_no" in header_line:
                text = candidate
                break
        if text is None:
            raise AlipayError(
                "Unable to decode Alipay bill CSV or recognize expected header columns",
                status_code=502,
                code="alipay_bill_parse_error",
            )

        lines = [
            line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
        ]
        if not lines:
            continue

        reader = csv.DictReader(lines)
        for row in reader:
            cleaned = {
                (k or "").strip(): (v or "").strip()
                for k, v in row.items()
                if k is not None
            }
            out_trade_no = cleaned.get("商户订单号") or cleaned.get("out_trade_no") or ""
            trade_no = cleaned.get("支付宝交易号") or cleaned.get("trade_no") or ""
            if not out_trade_no:
                continue
            raw_biz = cleaned.get("业务类型") or cleaned.get("biz_type") or ""
            is_refund = "退" in raw_biz or raw_biz.lower() == "refund"
            amount_text = (
                cleaned.get("订单金额（元）")
                or cleaned.get("订单金额(元)")
                or cleaned.get("商家实收（元）")
                or cleaned.get("amount")
                or ""
            )
            # 退款行在支付宝账单中常为负数（如 -81.00），取绝对值换算为分。
            if amount_text.startswith("-"):
                amount_text = amount_text[1:].strip()
            amount_cents = parse_amount_to_cents(amount_text)
            if amount_cents is None:
                continue
            out_request_no = (
                cleaned.get("退款批次号/请求号")
                or cleaned.get("out_request_no")
                or None
            )
            completed_time = (
                cleaned.get("完成时间")
                or cleaned.get("completed_time")
                or None
            )
            records.append(
                AlipayBillRecord(
                    trade_no=trade_no,
                    out_trade_no=out_trade_no,
                    biz_type="refund" if is_refund else "trade",
                    amount_cents=amount_cents,
                    out_request_no=out_request_no or None,
                    completed_time=completed_time or None,
                )
            )
    return records


def download_and_parse_bill_csv(
    download_url: str, *, timeout_seconds: float = 30.0
) -> list[AlipayBillRecord]:
    """下载支付宝 T+1 账单文件并解析（仅允许在官方 HTTPS 白名单域名内跟随有限跳转）。"""

    current_url = (download_url or "").strip()
    max_redirects = 3
    response = None
    for _ in range(max_redirects + 1):
        if not _is_allowed_bill_download_url(current_url):
            raise AlipayError(
                f"Disallowed Alipay bill download URL: {current_url!r}",
                status_code=502,
                code="alipay_invalid_bill_url",
            )
        try:
            response = http_gateway.request(
                "GET",
                current_url,
                timeout=timeout_seconds,
                follow_redirects=False,
            )
        except HttpTransportError as exc:
            raise AlipayError(
                f"Unable to download Alipay bill: {exc.message}",
                status_code=exc.status_code,
                code="alipay_bill_download_error",
            ) from exc
        if 300 <= response.status < 400:
            location = (response.headers.get("location") or "").strip()
            if not location:
                raise AlipayError(
                    f"Redirect HTTP {response.status} missing Location header downloading Alipay bill",
                    status_code=502,
                    code="alipay_bill_download_error",
                )
            current_url = location
            continue
        break
    else:
        raise AlipayError(
            "Too many redirects downloading Alipay bill",
            status_code=502,
            code="alipay_bill_download_error",
        )

    assert response is not None
    if response.status >= 300:
        raise AlipayError(
            f"Unexpected HTTP {response.status} downloading Alipay bill",
            status_code=502,
            code="alipay_bill_download_error",
        )
    return parse_alipay_bill_csv_bytes(response.body)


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


def validate_payment_runtime_config() -> None:
    """应用启动期支付安全护栏校验（网关白名单、沙箱禁真实交付、生产必填项告警）。"""

    if not is_alipay_enabled():
        return

    validate_gateway_url(config.ALIPAY_GATEWAY_URL, is_sandbox=config.ALIPAY_IS_SANDBOX)

    if (
        config.ALIPAY_IS_SANDBOX
        and (config.STEAM_GAME_DELIVERY_ENABLED or config.STEAM_AWARD_DELIVERY_ENABLED)
        and not config.STEAM_ALLOW_SANDBOX_REAL_DELIVERY
    ):
        raise RuntimeError(
            "Unsafe payment configuration: Alipay sandbox mode is active while real Steam "
            "delivery (STEAM_GAME_DELIVERY_ENABLED / STEAM_AWARD_DELIVERY_ENABLED) is enabled. "
            "Disable delivery switches in sandbox mode or explicitly set "
            "STEAM_ALLOW_SANDBOX_REAL_DELIVERY=true."
        )

    if not config.ALIPAY_IS_SANDBOX:
        if not config.ALIPAY_SELLER_ID:
            raise RuntimeError(
                "Unsafe payment configuration: Production Alipay mode requires "
                "ALIPAY_SELLER_ID to be configured to verify callback payee identity."
            )
        if not _is_public_https_url(config.ALIPAY_NOTIFY_URL):
            raise RuntimeError(
                "Unsafe payment configuration: Production Alipay mode requires "
                "ALIPAY_NOTIFY_URL to be a public HTTPS URL "
                f"(got {config.ALIPAY_NOTIFY_URL!r})."
            )
        if not _is_public_https_url(config.ALIPAY_FRONTEND_URL):
            raise RuntimeError(
                "Unsafe payment configuration: Production Alipay mode requires "
                "ALIPAY_FRONTEND_URL to be a public HTTPS URL "
                f"(got {config.ALIPAY_FRONTEND_URL!r})."
            )
    else:
        if not config.ALIPAY_NOTIFY_URL:
            logger.warning(
                "Alipay sandbox mode is active with empty ALIPAY_NOTIFY_URL; "
                "relying on return_url and active sync fallback only."
            )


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
