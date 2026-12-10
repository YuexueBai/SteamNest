"""Steam 现代购物车结账与高危非幂等扣款赠送。

Steam 已下线旧版 /api/getcart/ 与库存礼物副本流程；现行直发礼物流使用：
  1. POST IAccountCartService/DeleteCart/v1/        清空服务账号购物车（1 次调用）
  2. POST IAccountCartService/AddItemsToCart/v1/    加购并绑定收礼人（响应直接带实时价格）
  3. POST checkout.steampowered.com/checkout/inittransaction  初始化钱包直发礼物交易
  4. GET  checkout.steampowered.com/checkout/getfinalprice/   复核最终实扣金额与可支付状态
  5. POST checkout.steampowered.com/checkout/finalizetransaction  完成钱包扣款并直接送出礼物
  6. GET  store.steampowered.com/account/history/  以账户账单为权威核验交易状态（交易状态接口仅兜底）
调用方必须把提交后无法确认的失败视为「未完成」，保留订单与预扣，绝不自动重复扣款。
"""

from collections.abc import Callable
from dataclasses import dataclass
import json
import logging
import time
from http.cookiejar import Cookie, CookieJar
from urllib.parse import urlencode, urlparse
from urllib.request import Request

from app.core.config import (
    STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS,
    STEAM_HTTP_TIMEOUT_SECONDS,
    STEAM_STORE_BASE,
    STEAM_WEB_API_BASE,
)
from app.core.domain_types import is_valid_steam_id64
from app.framework.http_client import build_url as _build_url
from app.integrations.steam import billing as steam_billing
from app.integrations.steam import http as steam_http
from app.integrations.steam import store as steam_store
from app.integrations.steam.http import SteamServiceError

logger = logging.getLogger(__name__)


_STORE_HOST = urlparse(STEAM_STORE_BASE).hostname or "store.steampowered.com"

# 结账页面与商店页分开部署；自动购买同时兼容 checkout 与 store 两个入口。
_STEAM_CHECKOUT_BASE = "https://checkout.steampowered.com"

def _store_cookie_jar(session_id: str, login_secure: str) -> CookieJar:
    jar = CookieJar()
    for name, value in (
        ("sessionid", session_id),
        ("steamLoginSecure", login_secure),
    ):
        jar.set_cookie(
            Cookie(
                version=0,
                name=name,
                value=value,
                port=None,
                port_specified=False,
                domain=_STORE_HOST,
                domain_specified=True,
                domain_initial_dot=False,
                path="/",
                path_specified=True,
                secure=STEAM_STORE_BASE.startswith("https://"),
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    return jar

# --- 自动购买（现代 Steam 购物车 IAccountCartService + 直发礼物结账） ---
# Steam 已下线旧版 /api/getcart/ 与库存礼物副本流程；现行直发礼物流使用：
#   1. POST IAccountCartService/DeleteCart/v1/        清空服务账号购物车（1 次调用）
#   2. POST IAccountCartService/AddItemsToCart/v1/    加购并绑定收礼人（响应直接带实时价格）
#   3. POST checkout.steampowered.com/checkout/inittransaction  初始化钱包直发礼物交易
#   4. GET  checkout.steampowered.com/checkout/getfinalprice/   复核最终实扣金额与可支付状态
#   5. POST checkout.steampowered.com/checkout/finalizetransaction  完成钱包扣款并直接送出礼物
#   6. GET  store.steampowered.com/account/history/  以账户账单为权威核验交易状态（交易状态接口仅兜底）
# 调用方必须把提交后无法确认的失败视为「未完成」，保留订单与预扣，绝不自动重复扣款。

_ACCOUNT_CART_BASE = f"{STEAM_WEB_API_BASE}/IAccountCartService"
_STEAM_ID64_BASE = 76561197960265728

# Steam ECurrencyCode -> ISO 4217 币种代码（用于核对现代购物车与 getfinalprice 币种）。
_STEAM_CURRENCY_CODES: dict[int, str] = {
    1: "USD",
    2: "GBP",
    3: "EUR",
    4: "CHF",
    5: "RUB",
    6: "PLN",
    7: "BRL",
    8: "JPY",
    9: "NOK",
    10: "IDR",
    11: "MYR",
    12: "PHP",
    13: "SGD",
    14: "THB",
    15: "VND",
    16: "KRW",
    17: "TRY",
    18: "UAH",
    19: "MXN",
    20: "CAD",
    21: "AUD",
    22: "NZD",
    23: "CNY",
    24: "INR",
    25: "CLP",
    26: "PEN",
    27: "COP",
    28: "ZAR",
    29: "HKD",
    30: "TWD",
    31: "SAR",
    32: "AED",
    37: "KZT",
    38: "KWD",
    39: "QAR",
    40: "CRC",
    41: "UYU",
}

class SteamPurchaseUnconfirmed(SteamServiceError):
    """结账已提交但无法确认结果；调用方不得自动重试扣款。"""

    def __init__(
        self,
        detail: str,
        transid: str | None = None,
        *,
        finalize_payload: dict | None = None,
        status_payload: dict | None = None,
        billing_result: dict | None = None,
    ) -> None:
        super().__init__(detail, status_code=502, code="purchase_unconfirmed")
        self.transid = transid
        self.finalize_payload = (
            dict(finalize_payload) if isinstance(finalize_payload, dict) else None
        )
        self.status_payload = (
            dict(status_payload) if isinstance(status_payload, dict) else None
        )
        self.billing_result = (
            dict(billing_result) if isinstance(billing_result, dict) else None
        )


class SteamPurchaseNotCharged(SteamServiceError):
    """已执行一次结账提交，且经 Steam 账户账单核验确认未发生扣款。"""

    def __init__(
        self,
        detail: str,
        transid: str | None = None,
        *,
        finalize_payload: dict | None = None,
        billing_result: dict | None = None,
        code: str = "purchase_not_charged",
    ) -> None:
        super().__init__(detail, status_code=502, code=code)
        self.transid = transid
        self.finalize_payload = (
            dict(finalize_payload) if isinstance(finalize_payload, dict) else None
        )
        self.billing_result = (
            dict(billing_result) if isinstance(billing_result, dict) else None
        )


def _success_flag(value: object) -> bool:
    if isinstance(value, bool):
        return value
    try:
        return int(value) == 1
    except (TypeError, ValueError):
        return False


def _currency_code_to_iso(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if stripped.isdigit():
            return _STEAM_CURRENCY_CODES.get(int(stripped))
        return stripped.upper()
    code = steam_store._as_int(value)
    if code is None:
        return None
    return _STEAM_CURRENCY_CODES.get(code)


def _steam_id64_to_account_id(steam_id: str) -> int:
    raw = str(steam_id or "").strip()
    if not is_valid_steam_id64(raw):
        raise SteamServiceError(
            "Invalid recipient SteamID64", status_code=400, code="invalid_recipient"
        )
    account_id = int(raw) - _STEAM_ID64_BASE
    if account_id <= 0:
        raise SteamServiceError(
            "Invalid recipient SteamID64", status_code=400, code="invalid_recipient"
        )
    return account_id


# Steam 结账返回的常见结果码；未收录的保留数字，便于人工对照。
_PURCHASE_RESULT_MESSAGES = {
    2: "Steam rejected the checkout because the account data is incomplete",
    4: "The Steam store session has expired; update the service account cookies",
    9: "A gift copy for this game already exists for the recipient",
    10: "Steam does not allow this game to be purchased as a gift",
    13: "The Steam wallet currency does not match the game price",
    14: "The Steam wallet country does not support this purchase",
    24: "Recipient does not own the required base game for this DLC",
    25: "Steam wallet country mismatch; the gift cannot be purchased in this region",
    26: "The Steam wallet balance is not enough to complete the purchase",
    53: "Steam temporarily rate-limited this service account due to too many recent purchase attempts; try again later or switch service accounts",
    70: "Recipient already owns this item or part of this bundle",
    73: "Steam rejected the gift checkout parameters or currency",
}


def _purchase_detail(payload: dict, fallback: str) -> str:
    text = payload.get("specificerrortext") or payload.get("error")
    if isinstance(text, str) and text.strip():
        cleaned = steam_http._html_text(text)
        if cleaned:
            return cleaned
    detail = steam_store._as_int(payload.get("purchaseresultdetail"))
    if detail is not None and detail != 0:
        return _PURCHASE_RESULT_MESSAGES.get(
            detail, f"{fallback} (Steam result {detail})"
        )
    return fallback


def _classify_checkout_error(
    payload: dict, fallback: str, *, default_code: str = "purchase_init_failed"
) -> SteamServiceError:
    """将 Steam checkout 错误码分类为语义化的 SteamServiceError（透传 detail=24/70/10/26/53）。"""

    detail_code = steam_store._as_int(payload.get("purchaseresultdetail"))
    if detail_code == 24:
        required_app_id = steam_store._as_int(payload.get("appcausingerror"))
        params: dict[str, object] | None = (
            {"required_app_id": required_app_id}
            if required_app_id is not None and required_app_id > 0
            else None
        )
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[24],
            status_code=409,
            code="missing_base_game",
            params=params,
        )
    if detail_code == 70:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[70],
            status_code=409,
            code="recipient_already_owns",
        )
    if detail_code == 10:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[10],
            status_code=409,
            code="not_giftable",
        )
    if detail_code == 26:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[26],
            status_code=409,
            code="insufficient_balance",
        )
    if detail_code == 53:
        return SteamServiceError(
            _PURCHASE_RESULT_MESSAGES[53],
            status_code=429,
            code="steam_purchase_rate_limited",
        )
    return SteamServiceError(
        _purchase_detail(payload, fallback),
        status_code=502,
        code=default_code,
    )


def _money_to_cents(value: object) -> int | None:
    """解析 Steam 结账金额为最小货币单位（分）。

    ``checkout/getfinalprice`` 返回的 ``total`` / ``base`` / ``steamAccountTotal``
    本身就是整型分（如 ``3500`` 或 ``"3500"``）；仅在字符串包含小数点（如 ``"35.00"``）
    时才按主货币单位乘以 100。
    """

    if value in (None, "", 0, "0", False):
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip().replace(",", "")
    if not text:
        return 0
    try:
        if "." in text:
            return int(round(float(text) * 100))
        return int(text)
    except (TypeError, ValueError):
        return None


def _quoted_total_cents(payload: dict) -> int | None:
    """优先取 Steam 返回的 ``total`` / ``steamAccountTotal``，否则按分项求和。"""

    for direct_key in ("total", "steamAccountTotal"):
        if direct_key in payload and payload.get(direct_key) not in (None, ""):
            parsed = _money_to_cents(payload.get(direct_key))
            if parsed is not None:
                return parsed

    parts = [
        _money_to_cents(payload.get(key))
        for key in ("base", "tax", "shipping", "importfee", "recyclingfee")
    ]
    if any(part is None for part in parts):
        return None
    discount = _money_to_cents(payload.get("discount"))
    if discount is None:
        return None
    return sum(parts) - discount


def _purchase_request_json(
    url: str,
    *,
    method: str = "POST",
    form: dict[str, object] | None = None,
    params: dict[str, object] | None = None,
    jar: CookieJar,
    timeout: float | None = None,
    idempotent: bool | None = None,
) -> dict:
    """带结账/商店 CookieJar 的 JSON 请求；登录跳转与非 JSON 响应统一视为失败。

    所有 POST 结账请求（inittransaction / finalizetransaction）默认 ``idempotent=False``，
    严禁底层 HTTP 连接池在断连时透明重发。
    """

    host = urlparse(url).hostname or _STORE_HOST
    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "Origin": f"https://{host}",
        "Referer": f"https://{host}/checkout/?accountcart=1"
        if host == urlparse(_STEAM_CHECKOUT_BASE).hostname
        else f"{STEAM_STORE_BASE}/",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": steam_http._BROWSER_USER_AGENT,
    }
    data = urlencode(form, encoding="utf-8").encode("utf-8") if form is not None else None
    request = Request(
        _build_url(url, params),
        data=data,
        headers=headers,
        method=method,
    )
    effective_idempotent = (
        idempotent if idempotent is not None else (method.upper() in ("GET", "HEAD"))
    )
    body, final_url = steam_http._request(
        request,
        timeout=timeout,
        cookie_jar=jar,
        idempotent=effective_idempotent,
    )
    if "/login" in (final_url or "") or "login.steampowered.com" in (final_url or ""):
        raise SteamServiceError(
            "Steam store session is invalid or expired; update the service account cookies",
            status_code=502,
            code="service_session_invalid",
        )
    text = body.decode("utf-8", errors="replace")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SteamServiceError(
            "Steam checkout returned a non-JSON response",
            status_code=502,
            code="checkout_invalid_response",
        ) from exc
    if not isinstance(payload, dict):
        raise SteamServiceError(
            "Steam checkout returned an unexpected response",
            status_code=502,
            code="checkout_invalid_response",
        )
    return payload


def _account_cart_post(
    endpoint: str,
    access_token: str,
    input_obj: dict[str, object] | None = None,
    *,
    timeout: float | None = None,
    idempotent: bool = False,
) -> dict:
    """调用 Steam 现代账户购物车接口 ``IAccountCartService/<endpoint>/v1/``。"""

    form: dict[str, object] = {"access_token": access_token}
    if input_obj is not None:
        form["input_json"] = json.dumps(
            input_obj, ensure_ascii=False, separators=(",", ":")
        )
    request = Request(
        f"{_ACCOUNT_CART_BASE}/{endpoint}/v1/",
        data=urlencode(form, encoding="utf-8").encode("utf-8"),
        headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "User-Agent": steam_http._BROWSER_USER_AGENT,
        },
        method="POST",
    )
    raw, _ = steam_http._request(
        request,
        timeout=timeout or STEAM_HTTP_TIMEOUT_SECONDS,
        idempotent=idempotent,
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SteamServiceError(
            "Steam account cart returned an invalid JSON response",
            status_code=502,
            code="checkout_invalid_response",
        ) from exc
    if not isinstance(payload, dict):
        raise SteamServiceError(
            "Steam account cart returned an unexpected response",
            status_code=502,
            code="checkout_invalid_response",
        )
    response = payload.get("response")
    return response if isinstance(response, dict) else {}


def delete_account_cart(
    access_token: str, *, timeout: float | None = None
) -> None:
    """清空服务账号的现代 Steam 账户购物车（单次 WebAPI 调用）。"""

    _account_cart_post("DeleteCart", access_token, timeout=timeout)


def add_gift_to_account_cart(
    access_token: str,
    *,
    package_id: int | None = None,
    bundle_id: int | None = None,
    recipient_steam_id: str,
    recipient_name: str | None = None,
    country: str = "CN",
    timeout: float | None = None,
) -> dict:
    """向现代账户购物车加入一份指定收礼人的礼物项，并返回最新购物车快照。"""

    if package_id is None and bundle_id is None:
        raise SteamServiceError(
            "Automatic purchase requires a package_id or bundle_id",
            status_code=400,
            code="purchase_item_required",
        )
    account_id_giftee = _steam_id64_to_account_id(recipient_steam_id)
    item: dict[str, object] = {
        "flags": {"is_gift": True},
        "gift_info": {
            "accountid_giftee": account_id_giftee,
            "gift_message": {
                "gifteename": (recipient_name or "").strip(),
                "message": "",
                "sentiment": "",
                "signature": "",
            },
        },
    }
    if package_id is not None:
        item["packageid"] = package_id
    if bundle_id is not None:
        item["bundleid"] = bundle_id

    response = _account_cart_post(
        "AddItemsToCart",
        access_token,
        {
            "user_country": country,
            "items": [item],
        },
        timeout=timeout,
    )
    cart = response.get("cart")
    return cart if isinstance(cart, dict) else {}


def _jar_checkout_session_id(jar: CookieJar) -> str | None:
    checkout_host = urlparse(_STEAM_CHECKOUT_BASE).hostname or "checkout.steampowered.com"
    for cookie in jar:
        if (
            cookie.name == "sessionid"
            and (cookie.domain or "").lower().lstrip(".") == checkout_host
            and cookie.value
        ):
            return cookie.value
    return None


def _bootstrap_checkout_session(
    jar: CookieJar, *, timeout: float | None = None
) -> str:
    """访问 checkout/?accountcart=1 刷新 checkout 域 Cookie 并提取 sessionid。"""

    _, final_url = steam_http.request_text_get_with_jar(
        f"{_STEAM_CHECKOUT_BASE}/checkout/?accountcart=1",
        jar,
        headers={"Referer": f"{STEAM_STORE_BASE}/cart/"},
        timeout=timeout,
    )
    lowered = (final_url or "").lower()
    if "/login/" in lowered or "login.steampowered.com" in lowered:
        raise SteamServiceError(
            "Steam checkout session is invalid or expired; update the service account cookies",
            status_code=502,
            code="service_session_invalid",
        )
    sid = _jar_checkout_session_id(jar)
    if not sid:
        raise SteamServiceError(
            "Steam checkout did not issue a sessionid; update the service account cookies",
            status_code=502,
            code="service_session_invalid",
        )
    return sid


def _extract_quoted_packages(price_payload: dict) -> list[dict]:
    """从 getfinalprice 的 alllineitems/lineitems 提取本次将实际补齐的子包清单。"""

    raw_items = price_payload.get("alllineitems") or price_payload.get("lineitems") or []
    if not isinstance(raw_items, list):
        return []
    packages: list[dict] = []
    seen: set[int] = set()
    for line in raw_items:
        if not isinstance(line, dict):
            continue
        pkg_id = steam_store._as_int(line.get("packageid"))
        if pkg_id is None or pkg_id <= 0 or pkg_id in seen:
            continue
        seen.add(pkg_id)
        base_cents = _money_to_cents(line.get("base")) or 0
        discount_cents = _money_to_cents(line.get("discount")) or 0
        packages.append(
            {
                "package_id": pkg_id,
                "base_cents": base_cents,
                "discount_cents": discount_cents,
                "final_cents": max(0, base_cents - discount_cents),
            }
        )
    return packages

def _summarize_checkout_payload(payload: dict | None) -> dict[str, object] | None:
    """抽取结账/交易状态响应中的关键审计字段，保留第一现场且避免敏感凭据泄露。"""

    if not isinstance(payload, dict):
        return None
    summary: dict[str, object] = {}
    for key in (
        "success",
        "purchaseresultdetail",
        "transid",
        "specificerrortext",
        "error",
        "appcausingerror",
        "strError",
        "status",
    ):
        if key not in payload:
            continue
        value = payload.get(key)
        if isinstance(value, str):
            summary[key] = steam_http._html_text(value)[:300]
        elif isinstance(value, (int, float, bool)) or value is None:
            summary[key] = value
        else:
            summary[key] = str(value)[:200]
    return summary


def _is_transaction_completed(status_payload: dict | None) -> bool:
    """仅当 Steam 交易状态接口明确返回 success=1 且 purchaseresultdetail=0/None 时判为已完成。"""

    if not isinstance(status_payload, dict):
        return False
    return _success_flag(status_payload.get("success")) and steam_store._as_int(
        status_payload.get("purchaseresultdetail")
    ) in (0, None)


def _query_transaction_status(
    transid: str,
    *,
    jar: CookieJar,
    country: str,
    language: str,
    timeout: float,
) -> tuple[dict | None, str | None, str | None]:
    """权威查询 Steam 结账交易状态，优先走 checkout 域（避免 store /api 返回 403）。

    返回 ``(payload, endpoint_url, error_detail)``。
    """

    candidates = (
        (
            f"{_STEAM_CHECKOUT_BASE}/checkout/gettransactionstatus/",
            {"count": 1, "transid": transid, "cc": country, "l": language},
        ),
        (
            f"{STEAM_STORE_BASE}/api/gettransactionstatus/",
            {"cc": country, "l": language, "transid": transid},
        ),
    )
    last_error: str | None = None
    last_url: str | None = None
    for url, params in candidates:
        last_url = url
        try:
            payload = _purchase_request_json(
                url,
                method="GET",
                params=params,
                jar=jar,
                timeout=timeout,
            )
            return payload, url, None
        except SteamServiceError as exc:
            last_error = f"http={exc.upstream_status or exc.status_code} detail={exc.detail}"
            # 仅当端点明确不支持（404/405）时回落到旧 store 入口；403 也尝试一次兼容路径。
            if exc.upstream_status in (403, 404, 405):
                continue
            break
    return None, last_url, last_error

@dataclass(frozen=True)
class _CartQuote:
    total_cents: int | None
    currency: str | None
    cart_subtotal_cents: int | None


@dataclass(frozen=True)
class _FinalPriceQuote:
    total_cents: int | None
    base_cents: int | None
    discount_cents: int | None
    currency: str | None
    formatted_total: str | None
    quoted_packages: list[dict]


@dataclass(frozen=True)
class _PurchaseResultContext:
    transid: str
    total_cents: int | None
    base_cents: int | None
    discount_cents: int | None
    currency: str | None
    formatted_total: str | None
    cart_subtotal_cents: int | None
    quoted_packages: list[dict]


_UNSET = object()

def _validate_purchase_request(
    *,
    package_id: int | None,
    bundle_id: int | None,
    access_token: str,
    expected_cents: int | None,
    allow_price_discovery: bool,
    dry_run: bool,
) -> bool:
    if (package_id is None) == (bundle_id is None):
        raise SteamServiceError(
            "Automatic purchase requires exactly one of package_id or bundle_id",
            status_code=400,
            code="purchase_item_required",
        )
    if allow_price_discovery:
        # 试算模式绝对不允许进入最终扣款。
        dry_run = True
    elif expected_cents is None:
        raise SteamServiceError(
            "Automatic purchase requires the order price",
            status_code=409,
            code="purchase_price_required",
        )
    if not access_token:
        raise SteamServiceError(
            "Steam store webapi token is required for account cart checkout",
            status_code=502,
            code="service_session_invalid",
        )
    return dry_run


def _prepare_gift_cart(
    *,
    package_id: int | None,
    bundle_id: int | None,
    recipient_steam_id: str,
    recipient_name: str,
    country: str,
    expected_cents: int | None,
    expected_currency: str | None,
    allow_price_discovery: bool,
    run_cart_call: Callable[[Callable[[str], object]], object],
    remaining: Callable[[], float],
    timeout_error: Callable[[], SteamServiceError],
    mark_cart_dirty: Callable[[], None],
) -> _CartQuote:
    """清空购物车、加入礼物项并按加购响应做价格/币种初检。"""

    run_cart_call(lambda tok: delete_account_cart(tok, timeout=remaining()))
    cart = run_cart_call(
        lambda tok: add_gift_to_account_cart(
            tok,
            package_id=package_id,
            bundle_id=bundle_id,
            recipient_steam_id=recipient_steam_id,
            recipient_name=recipient_name,
            country=country,
            timeout=remaining(),
        )
    )
    mark_cart_dirty()
    if not isinstance(cart, dict):
        raise SteamServiceError(
            "Steam could not add the game to the account cart",
            status_code=502,
            code="purchase_add_failed",
        )

    line_items = cart.get("line_items") or []
    if package_id is not None:
        entry = next(
            (
                item
                for item in line_items
                if isinstance(item, dict)
                and steam_store._as_int(item.get("packageid")) == package_id
            ),
            None,
        )
    else:
        entry = next(
            (
                item
                for item in line_items
                if isinstance(item, dict)
                and steam_store._as_int(item.get("bundleid")) == bundle_id
            ),
            None,
        )
    if entry is None or entry.get("is_valid") is False:
        raise SteamServiceError(
            "Steam did not expose a valid gift item in the account cart",
            status_code=502,
            code="purchase_cart_unavailable",
        )
    flags = entry.get("flags") if isinstance(entry.get("flags"), dict) else {}
    if not flags.get("is_gift"):
        raise SteamServiceError(
            "Steam did not mark the cart item as a gift",
            status_code=502,
            code="purchase_cart_unavailable",
        )

    subtotal_block = cart.get("subtotal") if isinstance(cart.get("subtotal"), dict) else {}
    cart_subtotal_cents = _money_to_cents(subtotal_block.get("amount_in_cents"))
    price_block = (
        entry.get("price_when_added")
        if isinstance(entry.get("price_when_added"), dict)
        else subtotal_block
    )
    total_cents = _money_to_cents(price_block.get("amount_in_cents"))
    if total_cents is None:
        total_cents = cart_subtotal_cents
    currency = (
        _currency_code_to_iso(price_block.get("currency_code"))
        or _currency_code_to_iso(subtotal_block.get("currency_code"))
        or expected_currency
    )
    if not allow_price_discovery:
        assert expected_cents is not None
        # 仅在涨价时中止；若因促销或 CTS 收礼人期间新购项导致更低价格则允许继续并如实记录扣款。
        if total_cents is None or total_cents > expected_cents:
            raise SteamServiceError(
                "The Steam cart price changed; automatic purchase aborted",
                status_code=409,
                code="purchase_price_changed",
            )
        if (
            expected_currency
            and isinstance(currency, str)
            and currency.strip().upper() != expected_currency.strip().upper()
        ):
            raise SteamServiceError(
                "The Steam cart currency does not match the order",
                status_code=409,
                code="purchase_currency_changed",
            )

    if remaining() <= 1.0:
        raise timeout_error()
    return _CartQuote(
        total_cents=total_cents,
        currency=currency,
        cart_subtotal_cents=cart_subtotal_cents,
    )


def _initialize_checkout_transaction(
    *,
    country: str,
    giftee_account_id: int,
    recipient_name: str,
    load_checkout: Callable[[bool], tuple[CookieJar, str]],
    remaining: Callable[[], float],
) -> tuple[CookieJar, str, str]:
    """初始化钱包直发礼物交易；结账会话过期时强制刷新并重试一次。"""

    jar, checkout_sid = load_checkout(False)
    init_form: dict[str, object] = {
        "gidShoppingCart": -1,
        "gidReplayOfTransID": -1,
        "bUseAccountCart": 1,
        "PaymentMethod": "steamaccount",
        "Country": country,
        "bUseRemainingSteamAccount": 1,
        "bIsGift": 1,
        "GifteeAccountID": giftee_account_id,
        "GifteeName": recipient_name,
        "GiftMessage": "",
        "GiftSentiment": "",
        "GiftSignature": "",
        "abortPendingTransactions": 1,
        "sessionid": checkout_sid,
    }
    init_payload = _purchase_request_json(
        f"{_STEAM_CHECKOUT_BASE}/checkout/inittransaction",
        form=init_form,
        jar=jar,
        timeout=remaining(),
    )
    if (
        not _success_flag(init_payload.get("success"))
        and steam_store._as_int(init_payload.get("purchaseresultdetail")) in (0, None)
        and not init_payload.get("transid")
    ):
        # checkout.steampowered.com 会话可能刚过期：强制刷新一次结账域会话并重试。
        jar, checkout_sid = load_checkout(True)
        init_form["sessionid"] = checkout_sid
        init_payload = _purchase_request_json(
            f"{_STEAM_CHECKOUT_BASE}/checkout/inittransaction",
            form=init_form,
            jar=jar,
            timeout=remaining(),
        )

    transid = str(init_payload.get("transid") or "").strip()
    if not _success_flag(init_payload.get("success")) or not transid:
        raise _classify_checkout_error(
            init_payload,
            "Steam could not initialize the wallet transaction",
            default_code="purchase_init_failed",
        )
    return jar, checkout_sid, transid


def _fetch_final_price_quote(
    *,
    jar: CookieJar,
    transid: str,
    giftee_account_id: int,
    expected_cents: int | None,
    expected_currency: str | None,
    allow_price_discovery: bool,
    current_total_cents: int | None,
    current_currency: str | None,
    remaining: Callable[[], float],
) -> _FinalPriceQuote:
    """获取权威结账报价并校验支付方式、币种、收礼人身份与最终总价。"""

    price_payload = _purchase_request_json(
        f"{_STEAM_CHECKOUT_BASE}/checkout/getfinalprice/",
        method="GET",
        params={
            "count": 1,
            "transid": transid,
            "purchasetype": "gift",
            "microtxnid": -1,
            "cart": -1,
            "gidReplayOfTransID": -1,
        },
        jar=jar,
        timeout=remaining(),
    )
    if not _success_flag(price_payload.get("success")) or price_payload.get(
        "purchaseresultdetail"
    ) not in (0, "0", None):
        raise _classify_checkout_error(
            price_payload,
            "Steam could not quote the final price",
            default_code="purchase_quote_failed",
        )
    if not allow_price_discovery:
        if steam_store._as_int(price_payload.get("requirecvv")) not in (None, 0):
            raise SteamServiceError(
                "Steam requires card verification; automatic wallet purchase is unavailable",
                status_code=409,
                code="purchase_payment_verification_required",
            )
        if price_payload.get("useexternalredirect") not in (None, 0, "0", False):
            raise SteamServiceError(
                "Steam requires an external payment provider; automatic wallet purchase is unavailable",
                status_code=409,
                code="purchase_external_payment_required",
            )
        if price_payload.get("hitminprovideramount") not in (None, 0, "0", False):
            raise SteamServiceError(
                "Steam requires another payment method to reach the minimum amount",
                status_code=409,
                code="purchase_minimum_payment_required",
            )
        if price_payload.get("priceOfASubChanged") is True:
            raise SteamServiceError(
                "The Steam checkout price changed; automatic purchase aborted",
                status_code=409,
                code="purchase_price_changed",
            )

    quoted_currency = _currency_code_to_iso(price_payload.get("currencycode"))
    currency = current_currency
    if (
        not allow_price_discovery
        and expected_currency
        and quoted_currency
        and quoted_currency != expected_currency.strip().upper()
    ):
        raise SteamServiceError(
            "The Steam checkout currency does not match the order",
            status_code=409,
            code="purchase_currency_changed",
        )
    if quoted_currency:
        currency = quoted_currency

    # Package 返回 lineitems，Bundle 返回 alllineitems（lineitems 为 null/缺失）。
    quoted_items = price_payload.get("lineitems") or price_payload.get("alllineitems")
    if isinstance(quoted_items, list) and quoted_items:
        matched_giftee = any(
            isinstance(item, dict)
            and steam_store._as_int(item.get("accountidgiftee")) == giftee_account_id
            for item in quoted_items
        )
        if not matched_giftee:
            raise SteamServiceError(
                "Steam checkout recipient did not match the order",
                status_code=409,
                code="purchase_recipient_mismatch",
            )

    total_cents = current_total_cents
    quoted_total = _quoted_total_cents(price_payload)
    if quoted_total is not None:
        if not allow_price_discovery and expected_cents is not None and quoted_total > expected_cents:
            raise SteamServiceError(
                "The Steam checkout total is higher than the order price; automatic purchase aborted",
                status_code=409,
                code="purchase_price_changed",
            )
        total_cents = quoted_total

    formatted_total = (
        str(
            price_payload.get("formattedTotal")
            or price_payload.get("formattedtotal")
            or ""
        ).strip()
        or None
    )
    return _FinalPriceQuote(
        total_cents=total_cents,
        base_cents=_money_to_cents(price_payload.get("base")),
        discount_cents=_money_to_cents(price_payload.get("discount")),
        currency=currency,
        formatted_total=formatted_total,
        quoted_packages=_extract_quoted_packages(price_payload),
    )


def _finalize_checkout_transaction(
    *,
    jar: CookieJar,
    checkout_sid: str,
    transid: str,
    remaining: Callable[[], float],
) -> tuple[dict | None, str | None, SteamServiceError | None]:
    """提交不可逆的 finalize；只在入口明确未受理时尝试兼容入口。"""

    finalize_form = {"sessionid": checkout_sid, "transid": transid}
    finalize_payload: dict | None = None
    finalize_endpoint: str | None = None
    last_error: SteamServiceError | None = None
    for base, path in (
        (_STEAM_CHECKOUT_BASE, "/checkout/finalizetransaction"),
        (STEAM_STORE_BASE, "/api/finalizetransaction"),
    ):
        finalize_endpoint = f"{base}{path}"
        try:
            finalize_payload = _purchase_request_json(
                finalize_endpoint,
                form=finalize_form,
                jar=jar,
                timeout=remaining(),
            )
            break
        except SteamServiceError as exc:
            last_error = exc
            # 401/403/404/405 说明这个入口没有受理交易，可以安全尝试下一个；
            # 超时/5xx/网络错误时交易可能已经提交，必须停止重发并走权威核验。
            if exc.upstream_status in (401, 403, 404, 405):
                continue
            break
    return finalize_payload, finalize_endpoint, last_error


def _build_purchase_result(
    context: _PurchaseResultContext,
    *,
    verified: bool,
    dry_run: bool,
    verification_source: str | None = None,
    billing_state: str | None = None,
    confirmed_via_status: bool | None = None,
    finalize_payload: object = _UNSET,
    total_cents: object = _UNSET,
) -> dict:
    result: dict[str, object] = {
        "transid": context.transid,
        "total_cents": context.total_cents if total_cents is _UNSET else total_cents,
        "base_cents": context.base_cents,
        "discount_cents": context.discount_cents,
        "currency": context.currency,
        "formatted_total": context.formatted_total,
        "cart_subtotal_cents": context.cart_subtotal_cents,
        "quoted_packages": context.quoted_packages,
        "verified": verified,
    }
    if verification_source is not None:
        result["verification_source"] = verification_source
    if billing_state is not None:
        result["billing_state"] = billing_state
    if confirmed_via_status is not None:
        result["confirmed_via_status"] = confirmed_via_status
    result["dry_run"] = dry_run
    result["direct_gift"] = True
    if finalize_payload is not _UNSET:
        result["finalize_payload"] = _summarize_checkout_payload(finalize_payload)
    return result


def _resolve_purchase_outcome(
    context: _PurchaseResultContext,
    *,
    jar: CookieJar,
    cookie_jar: CookieJar | None,
    country: str,
    language: str,
    finalize_payload: dict | None,
    finalize_endpoint: str | None,
    finalize_error: SteamServiceError | None,
    on_finalize_audit: Callable[[dict[str, object]], None] | None,
    remaining: Callable[[], float],
) -> dict:
    """以 Steam 账户账单为权威核验 finalize 结果；歧义一律转未确认。"""

    # 6. 权威核验：以 Steam 服务账号的真实账户账单（/account/history/?l=english）
    #    为准确认本次 transid 的实际执行状态，彻底摆脱对 finalize 响应码的死规则依赖。
    history_jar = cookie_jar if cookie_jar is not None else jar
    billing_timeout = min(max(remaining(), 5.0), 15.0)
    billing_result = steam_billing.lookup_transaction_in_account_history(
        context.transid,
        cookie_jar=history_jar,
        timeout=billing_timeout,
    )
    billing_checks = 1
    # Steam 账单落库可能有短暂延迟：首次为 not_found / pending 时短暂缓冲后复查一次。
    if billing_result.get("state") in ("not_found", "pending") and remaining() > 2.5:
        time.sleep(1.5)
        billing_result = steam_billing.lookup_transaction_in_account_history(
            context.transid,
            cookie_jar=history_jar,
            timeout=min(max(remaining(), 5.0), 15.0),
        )
        billing_checks = 2

    billing_state = str(billing_result.get("state") or "unavailable")
    finalize_ok = finalize_payload is not None and _success_flag(finalize_payload.get("success"))

    # 仅当账单暂不可读时，补充查询 checkout/gettransactionstatus/ 作为兜底信号。
    status_payload: dict | None = None
    status_url: str | None = None
    status_error: str | None = None
    status_completed = False
    if billing_state == "unavailable":
        status_timeout = min(max(remaining(), 3.0), 8.0)
        status_payload, status_url, status_error = _query_transaction_status(
            context.transid,
            jar=jar,
            country=country,
            language=language,
            timeout=status_timeout,
        )
        if (
            not finalize_ok
            and isinstance(status_payload, dict)
            and steam_store._as_int(status_payload.get("success")) == 22
            and remaining() > 2.5
        ):
            time.sleep(1.0)
            status_payload, status_url, status_error = _query_transaction_status(
                context.transid,
                jar=jar,
                country=country,
                language=language,
                timeout=min(max(remaining(), 3.0), 8.0),
            )
        status_completed = _is_transaction_completed(status_payload)

    def emit_finalize_audit(outcome: str, *, total_cents: object = _UNSET) -> None:
        billing_entry = billing_result.get("entry")
        billing_summary: dict[str, object] = {
            "state": billing_state,
            "checks": billing_checks,
            "row_count": billing_result.get("row_count"),
            "matched_rows": billing_result.get("matched_rows"),
            "error": billing_result.get("error"),
        }
        if isinstance(billing_entry, dict):
            billing_summary["entry"] = {
                "transid": billing_entry.get("transid"),
                "type": billing_entry.get("type"),
                "payment": billing_entry.get("payment"),
                "item_title": billing_entry.get("item_title"),
                "recipient_steam_id": billing_entry.get("recipient_steam_id"),
                "wallet_change_text": billing_entry.get("wallet_change_text"),
                "wallet_change_cents": billing_entry.get("wallet_change_cents"),
                "wallet_balance_text": billing_entry.get("wallet_balance_text"),
            }
        audit_record: dict[str, object] = {
            "transid": context.transid,
            "outcome": outcome,
            "finalize_endpoint": finalize_endpoint,
            "finalize_payload": _summarize_checkout_payload(finalize_payload),
            "finalize_error": (
                f"http={finalize_error.upstream_status or finalize_error.status_code} detail={finalize_error.detail}"
                if finalize_error is not None
                else None
            ),
            "billing": billing_summary,
            "status_endpoint": status_url,
            "status_payload": _summarize_checkout_payload(status_payload),
            "status_error": status_error,
            "total_cents": context.total_cents if total_cents is _UNSET else total_cents,
            "currency": context.currency,
        }
        if outcome in ("unconfirmed", "billing_not_charged"):
            logger.warning("Steam checkout finalize %s: %s", outcome, audit_record)
        elif outcome in ("confirmed_via_billing", "confirmed_via_status") and not finalize_ok:
            logger.warning(
                "Steam checkout finalize returned non-1 but confirmed (%s): %s",
                outcome,
                audit_record,
            )
        else:
            logger.info("Steam checkout finalize %s: %s", outcome, audit_record)
        if on_finalize_audit is not None:
            try:
                on_finalize_audit(audit_record)
            except Exception:  # noqa: BLE001 - 审计回调失败不能篡改资金结果判断
                logger.exception(
                    "Steam checkout finalize audit callback failed for transid=%s",
                    context.transid,
                )

    # 分支 A：Steam 账户账单确认该 transid 已扣款成交（权威真相，压倒 finalize 任意返回值）。
    if billing_state == "charged":
        billing_entry = billing_result.get("entry")
        charged_total = context.total_cents
        if isinstance(billing_entry, dict):
            charged_cents = billing_entry.get("wallet_change_cents")
            if isinstance(charged_cents, int) and charged_cents < 0:
                charged_total = abs(charged_cents)
        emit_finalize_audit("confirmed_via_billing", total_cents=charged_total)
        return _build_purchase_result(
            context,
            verified=True,
            dry_run=False,
            verification_source="account_history",
            billing_state=billing_state,
            confirmed_via_status=not finalize_ok,
            total_cents=charged_total,
            finalize_payload=finalize_payload,
        )

    # 分支 B：Steam 账户账单明确证明未扣款：
    #   1) 账单直接标注该 transid 为 failed；或
    #   2) finalize 明确返回非 1 响应（无传输断连）且两次读取有效账单均查无该 transid。
    if billing_state == "failed" or (
        billing_state == "not_found"
        and finalize_payload is not None
        and not finalize_ok
    ):
        emit_finalize_audit("billing_not_charged")
        reason_hint = (
            _purchase_detail(
                finalize_payload,
                f"finalize success={finalize_payload.get('success')}, "
                f"detail={finalize_payload.get('purchaseresultdetail')}",
            )
            if finalize_payload is not None
            else "transaction failed in Steam billing history"
        )
        detail_msg = (
            f"Steam billing history confirmed transaction {context.transid} was not charged "
            f"(billing_state={billing_state}, reason={reason_hint})"
        )
        raise SteamPurchaseNotCharged(
            detail_msg,
            transid=context.transid,
            finalize_payload=finalize_payload,
            billing_result=billing_result,
        )

    # 分支 C：账单页暂不可读（如网络抖动或纯接口单测），降级参考 finalize + gettransactionstatus。
    if billing_state == "unavailable":
        if finalize_ok:
            emit_finalize_audit("finalized")
            return _build_purchase_result(
                context,
                verified=status_completed,
                dry_run=False,
                verification_source="finalize_fallback",
                billing_state=billing_state,
                finalize_payload=finalize_payload,
            )
        if status_completed:
            emit_finalize_audit("confirmed_via_status")
            return _build_purchase_result(
                context,
                verified=True,
                dry_run=False,
                verification_source="transaction_status_fallback",
                billing_state=billing_state,
                confirmed_via_status=True,
                finalize_payload=finalize_payload,
            )

    # 分支 D：其余任何歧义情况（如传输超时/断连后账单未见、finalize=1 但账单未见、
    # 账单显示 pending / refunded / unknown、或账单不可读且 finalize 非 1），
    # 一律标记为未确认并停止，绝不盲猜、绝不自动重试扣款。
    emit_finalize_audit("unconfirmed")
    if finalize_payload is not None:
        raw_success = finalize_payload.get("success")
        raw_detail = finalize_payload.get("purchaseresultdetail")
        extra_text = _purchase_detail(
            finalize_payload,
            f"finalize success={raw_success}, purchaseresultdetail={raw_detail}",
        )
        detail_msg = (
            f"Steam checkout did not confirm transaction {context.transid} "
            f"(billing_state={billing_state}, success={raw_success}, detail={raw_detail}: {extra_text}); "
            "automatic retry stopped to prevent double charge"
        )
    else:
        err_hint = finalize_error.detail if finalize_error is not None else "no response"
        detail_msg = (
            f"Steam checkout did not confirm transaction {context.transid} "
            f"(billing_state={billing_state}, {err_hint}); "
            "automatic retry stopped to prevent double charge"
        )
    raise SteamPurchaseUnconfirmed(
        detail_msg,
        transid=context.transid,
        finalize_payload=finalize_payload,
        status_payload=status_payload,
        billing_result=billing_result,
    ) from finalize_error


def purchase_gift_copy(
    app_id: int,
    package_id: int | None = None,
    *,
    bundle_id: int | None = None,
    recipient_steam_id: str,
    recipient_name: str | None = None,
    access_token: str,
    refresh_access_token: Callable[[], str] | None = None,
    checkout_session_loader: Callable[[bool], tuple[CookieJar, str]] | None = None,
    session_id: str = "",
    login_secure: str = "",
    cookie_jar: CookieJar | None = None,
    country: str = "CN",
    language: str = "english",
    expected_cents: int | None = None,
    expected_currency: str | None = None,
    dry_run: bool = False,
    allow_price_discovery: bool = False,
    timeout: float | None = None,
    on_transid_created: Callable[[str, int | None, str | None], None] | None = None,
    on_finalize_audit: Callable[[dict[str, object]], None] | None = None,
) -> dict:
    """通过现代 Steam 账户购物车（IAccountCartService）用钱包直接购买并赠送游戏/DLC/捆绑包。

    返回 ``{"transid", "total_cents", "base_cents", "discount_cents", "currency",
    "formatted_total", "cart_subtotal_cents", "quoted_packages", "verified",
    "dry_run", "direct_gift"}``。
    ``dry_run=True`` 时会完整走完 ``DeleteCart -> AddItemsToCart -> inittransaction ->
    getfinalprice``（到最终扣款提交前一步），核对真实金额与收礼人后清空购物车，不扣款。
    结账提交后无法确认结果时抛出 ``SteamPurchaseUnconfirmed``，调用方不得重试扣款。
    """

    del app_id  # 当前购买粒度按 package_id 或 bundle_id 结账，保留签名便于日志/调用方对称。

    dry_run = _validate_purchase_request(
        package_id=package_id,
        bundle_id=bundle_id,
        access_token=access_token,
        expected_cents=expected_cents,
        allow_price_discovery=allow_price_discovery,
        dry_run=dry_run,
    )

    giftee_account_id = _steam_id64_to_account_id(recipient_steam_id)
    clean_recipient_name = (recipient_name or "").strip()

    # 整笔自动购买共享一个时间预算；超时前能安全退出的位置直接失败，已经提交结账
    # 之后超时则按「未确认」处理，绝不自动再扣一次。
    budget = timeout if timeout is not None else STEAM_GAME_AUTO_PURCHASE_TIMEOUT_SECONDS
    deadline = time.monotonic() + max(1.0, budget)

    def remaining() -> float:
        return max(0.5, deadline - time.monotonic())

    def timeout_error(pending: bool = False) -> SteamServiceError:
        detail = (
            "Steam checkout timed out before payment; the pending transaction will be aborted on retry"
            if pending
            else "Steam checkout timed out; automatic purchase aborted"
        )
        return SteamServiceError(detail, status_code=504, code="purchase_timeout")

    current_token = access_token

    def run_cart_call(fn: Callable[[str], object]) -> object:
        nonlocal current_token
        try:
            return fn(current_token)
        except SteamServiceError as exc:
            if exc.upstream_status in (401, 403) and refresh_access_token is not None:
                current_token = refresh_access_token()
                return fn(current_token)
            raise

    def safe_cleanup_cart() -> None:
        try:
            delete_account_cart(current_token, timeout=min(5.0, remaining()))
        except SteamServiceError:
            pass

    def load_checkout(force: bool) -> tuple[CookieJar, str]:
        if checkout_session_loader is not None:
            return checkout_session_loader(force)
        jar_local = (
            cookie_jar
            if cookie_jar is not None
            else _store_cookie_jar(session_id, login_secure)
        )
        sid = None if force else _jar_checkout_session_id(jar_local)
        if not sid:
            sid = _bootstrap_checkout_session(jar_local, timeout=remaining())
        return jar_local, sid

    cart_dirty = False

    def mark_cart_dirty() -> None:
        nonlocal cart_dirty
        cart_dirty = True

    try:
        # 1-2. 清空购物车、加入礼物项并做加购价格/币种初检。
        cart_quote = _prepare_gift_cart(
            package_id=package_id,
            bundle_id=bundle_id,
            recipient_steam_id=recipient_steam_id,
            recipient_name=clean_recipient_name,
            country=country,
            expected_cents=expected_cents,
            expected_currency=expected_currency,
            allow_price_discovery=allow_price_discovery,
            run_cart_call=run_cart_call,
            remaining=remaining,
            timeout_error=timeout_error,
            mark_cart_dirty=mark_cart_dirty,
        )

        # 3. 初始化钱包直发礼物交易（缓存热态零额外 HTML 请求；会话过期自动刷新一次）
        jar, checkout_sid, transid = _initialize_checkout_transaction(
            country=country,
            giftee_account_id=giftee_account_id,
            recipient_name=clean_recipient_name,
            load_checkout=load_checkout,
            remaining=remaining,
        )

        # 4. 最终提交前向 Steam 获取权威结账报价与风控/收礼人核验。
        quote = _fetch_final_price_quote(
            jar=jar,
            transid=transid,
            giftee_account_id=giftee_account_id,
            expected_cents=expected_cents,
            expected_currency=expected_currency,
            allow_price_discovery=allow_price_discovery,
            current_total_cents=cart_quote.total_cents,
            current_currency=cart_quote.currency,
            remaining=remaining,
        )
        context = _PurchaseResultContext(
            transid=transid,
            total_cents=quote.total_cents,
            base_cents=quote.base_cents,
            discount_cents=quote.discount_cents,
            currency=quote.currency,
            formatted_total=quote.formatted_total,
            cart_subtotal_cents=cart_quote.cart_subtotal_cents,
            quoted_packages=quote.quoted_packages,
        )

        if dry_run:
            # 演练/试算模式：已完整走完到最终扣款提交前，清空购物车并安全返回。
            safe_cleanup_cart()
            cart_dirty = False
            return _build_purchase_result(context, verified=False, dry_run=True)

        if remaining() <= 1.0:
            raise timeout_error(pending=False)

        # 在真正发起不可逆的 finalizetransaction 之前，通知调用方立即把 transid 落库并留痕。
        if on_transid_created is not None:
            on_transid_created(transid, context.total_cents, context.currency)

        # 5. 最终提交扣款并由 Steam 直接向收礼人发出礼物。
        finalize_payload, finalize_endpoint, finalize_error = _finalize_checkout_transaction(
            jar=jar,
            checkout_sid=checkout_sid,
            transid=transid,
            remaining=remaining,
        )

        # 一旦进入 finalizetransaction，不再在异常路径里动购物车，避免掩盖现场。
        cart_dirty = False
        return _resolve_purchase_outcome(
            context,
            jar=jar,
            cookie_jar=cookie_jar,
            country=country,
            language=language,
            finalize_payload=finalize_payload,
            finalize_endpoint=finalize_endpoint,
            finalize_error=finalize_error,
            on_finalize_audit=on_finalize_audit,
            remaining=remaining,
        )
    finally:
        if cart_dirty:
            safe_cleanup_cart()


def quote_gift_item(
    *,
    app_id: int = 0,
    package_id: int | None = None,
    bundle_id: int | None = None,
    recipient_steam_id: str,
    recipient_name: str | None = None,
    access_token: str,
    refresh_access_token: Callable[[], str] | None = None,
    checkout_session_loader: Callable[[bool], tuple[CookieJar, str]] | None = None,
    session_id: str = "",
    login_secure: str = "",
    cookie_jar: CookieJar | None = None,
    country: str = "CN",
    language: str = "english",
    timeout: float | None = None,
) -> dict:
    """按指定收礼人实时试算礼物价格与可赠资格（绝不触碰 finalizetransaction）。"""

    result = purchase_gift_copy(
        app_id,
        package_id=package_id,
        bundle_id=bundle_id,
        recipient_steam_id=recipient_steam_id,
        recipient_name=recipient_name,
        access_token=access_token,
        refresh_access_token=refresh_access_token,
        checkout_session_loader=checkout_session_loader,
        session_id=session_id,
        login_secure=login_secure,
        cookie_jar=cookie_jar,
        country=country,
        language=language,
        expected_cents=None,
        expected_currency=None,
        dry_run=True,
        allow_price_discovery=True,
        timeout=timeout,
    )
    return {
        "item_type": "bundle" if bundle_id is not None else "package",
        "package_id": package_id,
        "bundle_id": bundle_id,
        "total_cents": result.get("total_cents"),
        "base_cents": result.get("base_cents"),
        "discount_cents": result.get("discount_cents"),
        "currency": result.get("currency"),
        "formatted_total": result.get("formatted_total"),
        "quoted_packages": result.get("quoted_packages") or [],
        "cart_subtotal_cents": result.get("cart_subtotal_cents"),
    }
