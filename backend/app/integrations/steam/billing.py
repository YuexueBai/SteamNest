"""Steam 服务账号钱包余额与购买历史权威核验（只读对账）。"""

import re
from html import unescape
from http.cookiejar import CookieJar
from urllib.request import Request

from app.core.config import STEAM_STORE_BASE
from app.integrations.steam import http as steam_http
from app.integrations.steam.http import SteamServiceError


_STORE_CURRENCY_SYMBOLS = {
    "¥": "CNY",
    "￥": "CNY",
    "$": "USD",
    "€": "EUR",
    "£": "GBP",
    "₽": "RUB",
    "₩": "KRW",
    "₹": "INR",
    "R$": "BRL",
}
_WALLET_BALANCE_RE = re.compile(
    r'id="header_wallet_balance"[^>]*>([^<]*)<', re.IGNORECASE
)
_WALLET_AMOUNT_RE = re.compile(r"\d[\d,.\s]*")


def _parse_wallet_amount(text: str) -> tuple[int | None, str | None]:
    """把账户页的余额文案拆成最小货币单位与币种。

    英文账户页使用 ``$1,234.56``；中文页可能是 ``¥ 1,234.56``。没有小数点时
    按整数元处理。无法解析时返回 ``(None, symbol)``，由调用方决定是否降级。
    """

    cleaned = unescape(text).replace("\xa0", " ").strip()
    match = _WALLET_AMOUNT_RE.search(cleaned)
    if match is None:
        return None, None

    number = match.group(0).strip().rstrip(".,")
    symbol = cleaned.replace(match.group(0), "").strip() or None
    currency = _STORE_CURRENCY_SYMBOLS.get(symbol or "", symbol)

    if "," in number and "." in number:
        # 英文格式：逗号是千分位，点是小数点。
        normalized = number.replace(",", "")
    elif "," in number:
        # 只有逗号：``1,50`` 视为小数，``1,234`` 视为千分位。
        head, _, tail = number.rpartition(",")
        normalized = f"{head}.{tail}" if len(tail) in (1, 2) else number.replace(",", "")
    else:
        normalized = number

    try:
        cents = round(float(normalized) * 100)
    except ValueError:
        return None, currency
    return cents, currency


def fetch_wallet_balance(
    session_id: str,
    login_secure: str,
    *,
    cookie_jar: CookieJar | None = None,
    timeout: float | None = None,
) -> dict:
    """读取服务账号的 Steam 钱包余额。

    Steam 没有公开的钱包余额 API，账户页顶部的 ``#header_wallet_balance`` 是
    最直接的来源。``?l=english`` 让金额格式稳定为 ``1,234.56``；币种从符号
    反推，未知符号原样返回。会话失效或页面没有余额时抛出 503，由路由降级为
    ``balance_status=unknown``，不影响其它服务账号展示。
    """

    from app.integrations.steam import checkout as steam_checkout

    jar = cookie_jar if cookie_jar is not None else steam_checkout._store_cookie_jar(session_id, login_secure)
    request = Request(
        f"{STEAM_STORE_BASE}/account/?l=english",
        headers={
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
            "User-Agent": steam_http._BROWSER_USER_AGENT,
        },
        method="GET",
    )
    body, final_url = steam_http._request(request, timeout=timeout, cookie_jar=jar)
    text = body.decode("utf-8", errors="replace")

    match = _WALLET_BALANCE_RE.search(text)
    if match is None:
        # 未登录时账户页会跳转登录；区分会话失效与页面结构变化，便于排查。
        if "/login" in (final_url or ""):
            raise SteamServiceError(
                "Steam service store session is not signed in",
                status_code=503,
                code="service_session_invalid",
            )
        raise SteamServiceError(
            "Steam account page did not expose a wallet balance",
            status_code=503,
            code="wallet_balance_unavailable",
        )

    formatted = unescape(match.group(1)).replace("\xa0", " ").strip()
    if not formatted:
        raise SteamServiceError(
            "Steam account page returned an empty wallet balance",
            status_code=503,
            code="wallet_balance_unavailable",
        )

    cents, currency = _parse_wallet_amount(formatted)
    return {
        "balance_formatted": formatted,
        "balance_cents": cents,
        "balance_currency": currency,
        "has_wallet": True,
    }

_ACCOUNT_HISTORY_URL = f"{STEAM_STORE_BASE}/account/history/?l=english"
_HISTORY_ROW_RE = re.compile(
    r'<tr\b[^>]*class="[^"]*\bwallet_table_row\b[^"]*"[^>]*>.*?</tr>',
    re.IGNORECASE | re.DOTALL,
)
_HISTORY_TRANSID_RE = re.compile(r"transid=(\d+)", re.IGNORECASE)
_HISTORY_RECIPIENT_RE = re.compile(
    r"steamcommunity\.com/profiles/(\d{17})", re.IGNORECASE
)
_HISTORY_SIGNED_MONEY_RE = re.compile(r"([+-])?\s*[^\d+-]*(\d[\d,]*(?:\.\d{1,2})?)")


def _extract_history_cell(row_html: str, class_token: str) -> tuple[str, str]:
    """抽取账单行中指定 class 的 <td>，返回 ``(class_attr, inner_html)``。"""

    match = re.search(
        rf'<td\b[^>]*class="([^"]*\b{re.escape(class_token)}\b[^"]*)"[^>]*>(.*?)</td>',
        row_html,
        re.IGNORECASE | re.DOTALL,
    )
    if not match:
        return "", ""
    return match.group(1), match.group(2)


def _parse_signed_money_cents(text: str | None) -> int | None:
    """解析 Steam 账单中的带符号金额文本（如 '-¥ 228.00' -> -22800，'+¥ 69.00' -> 6900）。"""

    if not text:
        return None
    cleaned = steam_http._html_text(text) or ""
    if not cleaned:
        return None
    match = _HISTORY_SIGNED_MONEY_RE.search(cleaned)
    if not match:
        return None
    sign = -1 if match.group(1) == "-" else 1
    number_str = match.group(2).replace(",", "")
    if "." in number_str:
        from app.integrations.steam import checkout as steam_checkout

        cents = steam_checkout._money_to_cents(number_str)
    else:
        try:
            cents = int(number_str) * 100
        except ValueError:
            cents = None
    if cents is None:
        return None
    return sign * cents


def parse_account_purchase_history(html: str) -> tuple[list[dict[str, object]], bool]:
    """解析 Steam 商店账户账单页（``/account/history/?l=english``）。

    返回 ``(entries, table_found)``。``table_found`` 表示页面确实是有效的账单页
    （用于区分「有效账单里查无此交易」与「抓到了登录页/错误页」）。
    """

    if not html:
        return [], False
    rows = _HISTORY_ROW_RE.findall(html)
    table_found = bool(rows) or ("wallet_history_table" in html)
    entries: list[dict[str, object]] = []

    for row_html in rows:
        transid_match = _HISTORY_TRANSID_RE.search(row_html)
        transid = transid_match.group(1) if transid_match else None

        _, date_inner = _extract_history_cell(row_html, "wht_date")
        items_cls, items_inner = _extract_history_cell(row_html, "wht_items")
        type_cls, type_inner = _extract_history_cell(row_html, "wht_type")
        total_cls, total_inner = _extract_history_cell(row_html, "wht_total")
        _, change_inner = _extract_history_cell(row_html, "wht_wallet_change")
        _, balance_inner = _extract_history_cell(row_html, "wht_wallet_balance")

        first_item_div = re.search(r"<div\b[^>]*>(.*?)</div>", items_inner, re.IGNORECASE | re.DOTALL)
        item_title = (
            (steam_http._html_text(first_item_div.group(1)) or "")
            if first_item_div
            else (steam_http._html_text(items_inner) or "")
        )
        recipient_match = _HISTORY_RECIPIENT_RE.search(items_inner)
        recipient_steam_id = recipient_match.group(1) if recipient_match else None

        type_divs = re.findall(r"<div\b[^>]*>(.*?)</div>", type_inner, re.IGNORECASE | re.DOTALL)
        type_text = (steam_http._html_text(type_divs[0]) or "") if type_divs else (steam_http._html_text(type_inner) or "")
        payment_match = re.search(
            r'<div\b[^>]*class="[^"]*wth_payment[^"]*"[^>]*>(.*?)</div>',
            type_inner,
            re.IGNORECASE | re.DOTALL,
        )
        payment_text = (steam_http._html_text(payment_match.group(1)) or "") if payment_match else ""

        total_text = steam_http._html_text(total_inner) or ""
        wallet_change_text = steam_http._html_text(change_inner) or ""
        wallet_balance_text = steam_http._html_text(balance_inner) or ""
        wallet_change_cents = _parse_signed_money_cents(wallet_change_text)
        total_cents = _parse_signed_money_cents(total_text)
        if total_cents is not None:
            total_cents = abs(total_cents)

        status_divs = re.findall(
            r'<div\b[^>]*class="[^"]*(?:wth_status|wht_status|wth_item_refunded)[^"]*"[^>]*>(.*?)</div>',
            row_html,
            re.IGNORECASE | re.DOTALL,
        )
        status_texts = [steam_http._html_text(s) or "" for s in status_divs]
        status_tokens = " ".join(
            [type_text, payment_text, total_text] + status_texts
        ).lower()
        cls_tokens = f"{items_cls} {type_cls} {total_cls}".lower()

        is_refund_row = (
            type_text.strip().lower() == "refund"
            or "wallet credit" in payment_text.lower()
        )
        is_refunded_mark = (
            "wht_refunded" in cls_tokens
            or "wht_item_refunded" in cls_tokens
            or any("refund" in s.lower() for s in status_texts)
        )
        is_failed = any(
            word in status_tokens for word in ("failed", "canceled", "cancelled", "declined")
        )
        is_pending = any(word in status_tokens for word in ("pending", "processing"))
        is_gift = (
            "gift" in type_text.lower()
            or "gift sent to" in (steam_http._html_text(items_inner) or "").lower()
        )
        is_charged_purchase = (
            not is_refund_row
            and not is_failed
            and not is_pending
            and (
                (wallet_change_cents is not None and wallet_change_cents < 0)
                or "purchase" in type_text.lower()
            )
        )

        entries.append(
            {
                "transid": transid,
                "date": steam_http._html_text(date_inner) or "",
                "item_title": item_title,
                "recipient_steam_id": recipient_steam_id,
                "type": type_text,
                "payment": payment_text,
                "total_text": total_text,
                "total_cents": total_cents,
                "wallet_change_text": wallet_change_text,
                "wallet_change_cents": wallet_change_cents,
                "wallet_balance_text": wallet_balance_text,
                "is_gift": is_gift,
                "is_refund_row": is_refund_row,
                "is_refunded_mark": is_refunded_mark,
                "is_failed": is_failed,
                "is_pending": is_pending,
                "is_charged_purchase": is_charged_purchase,
            }
        )
    return entries, table_found


def fetch_account_purchase_history(
    cookie_jar: CookieJar, *, timeout: float = 15.0
) -> tuple[list[dict[str, object]], bool, str | None]:
    """拉取服务账号的 Steam 商店账单页并解析。

    返回 ``(entries, table_found, error_detail)``；绝不抛出异常掩盖外层流程。
    """

    try:
        html, final_url = steam_http.request_text_get_with_jar(
            _ACCOUNT_HISTORY_URL,
            cookie_jar,
            headers={"Referer": f"{STEAM_STORE_BASE}/account/"},
            timeout=timeout,
        )
    except SteamServiceError as exc:
        return (
            [],
            False,
            f"http={exc.upstream_status or exc.status_code} detail={exc.detail}",
        )
    except Exception as exc:  # noqa: BLE001
        return [], False, f"{type(exc).__name__}: {exc}"

    lowered_url = (final_url or "").lower()
    if "/login" in lowered_url or "login.steampowered.com" in lowered_url:
        return [], False, "redirected_to_login"

    entries, table_found = parse_account_purchase_history(html)
    if not table_found:
        return [], False, "history_table_missing"
    return entries, True, None


def lookup_transaction_in_account_history(
    transid: str,
    *,
    cookie_jar: CookieJar,
    timeout: float = 15.0,
) -> dict[str, object]:
    """以 Steam 账户账单为权威账本，按 ``transid`` 确认该笔交易的真实执行状态。

    可能返回的 ``state``：
    - ``charged``：账单中存在该 ``transid`` 的有效扣款购买记录（礼物已送出）
    - ``refunded``：账单中该 ``transid`` 已退款
    - ``failed``：账单中明确标注该 ``transid`` 失败/取消（未扣款）
    - ``pending``：账单中标注该 ``transid`` 处理中
    - ``not_found``：成功读取到有效账单页，但其中不存在该 ``transid``
    - ``unavailable``：账单页读取失败（网络异常/会话过期/页面结构异常）
    """

    clean_transid = str(transid or "").strip()
    entries, table_found, error_detail = fetch_account_purchase_history(
        cookie_jar, timeout=timeout
    )
    if not table_found:
        return {
            "state": "unavailable",
            "transid": clean_transid,
            "error": error_detail,
            "row_count": 0,
        }

    matches = [entry for entry in entries if entry.get("transid") == clean_transid]
    if not matches:
        return {
            "state": "not_found",
            "transid": clean_transid,
            "row_count": len(entries),
        }

    refund_match = next(
        (m for m in matches if m.get("is_refund_row") or m.get("is_refunded_mark")),
        None,
    )
    if refund_match is not None:
        return {
            "state": "refunded",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": refund_match,
        }

    charged_match = next((m for m in matches if m.get("is_charged_purchase")), None)
    if charged_match is not None:
        return {
            "state": "charged",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": charged_match,
        }

    failed_match = next((m for m in matches if m.get("is_failed")), None)
    if failed_match is not None:
        return {
            "state": "failed",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": failed_match,
        }

    pending_match = next((m for m in matches if m.get("is_pending")), None)
    if pending_match is not None:
        return {
            "state": "pending",
            "transid": clean_transid,
            "matched_rows": len(matches),
            "entry": pending_match,
        }

    return {
        "state": "unknown",
        "transid": clean_transid,
        "matched_rows": len(matches),
        "entry": matches[0],
    }
