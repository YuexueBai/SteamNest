"""Steam 商店只读目录：搜索、推荐、详情与可购项（版本 / 捆绑包 / DLC）解析。"""

from concurrent.futures import ThreadPoolExecutor
import json
import re

from app.core.config import (
    STEAM_STORE_BASE,
    STEAM_STORE_COUNTRY,
    STEAM_STORE_LANGUAGE,
    STEAM_WEB_API_BASE,
)
from app.core.domain_types import parse_optional_int
from app.integrations.steam import http as steam_http
from app.integrations.steam.http import SteamServiceError


# 商店接口：storesearch / featuredcategories / appdetails 是商店页面自身使用的
# 公开接口（无需 API Key），返回当前地区的实时价格。
_STORE_SEARCH_URL = f"{STEAM_STORE_BASE}/api/storesearch/"
_STORE_FEATURED_URL = f"{STEAM_STORE_BASE}/api/featuredcategories"
_STORE_APP_DETAILS_URL = f"{STEAM_STORE_BASE}/api/appdetails"
_STORE_BROWSE_GET_ITEMS_URL = f"{STEAM_WEB_API_BASE}/IStoreBrowseService/GetItems/v1/"
_STORE_BROWSE_BATCH_SIZE = 80
_STORE_ASSET_CDN_BASE = "https://shared.fastly.steamstatic.com/store_item_assets/"
_FEATURED_CATEGORIES = ("top_sellers", "new_releases", "specials")

_STORE_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?store\.steampowered\.com/(app|sub|bundle)/(\d+)",
    re.IGNORECASE,
)
_STORE_PREFIX_RE = re.compile(
    r"^\s*(app|sub|package|bundle)\s*[:/\s]+\s*(\d+)\s*$",
    re.IGNORECASE,
)

_COUNTRY_CURRENCY_MAP: dict[str, str] = {
    "CN": "CNY",
    "US": "USD",
    "GB": "GBP",
    "UK": "GBP",
    "DE": "EUR",
    "FR": "EUR",
    "IT": "EUR",
    "ES": "EUR",
    "NL": "EUR",
    "JP": "JPY",
    "HK": "HKD",
    "TW": "TWD",
    "KR": "KRW",
    "CA": "CAD",
    "AU": "AUD",
    "NZ": "NZD",
    "SG": "SGD",
    "MY": "MYR",
    "TH": "THB",
    "ID": "IDR",
    "PH": "PHP",
    "VN": "VND",
    "IN": "INR",
    "RU": "RUB",
    "UA": "UAH",
    "BR": "BRL",
    "MX": "MXN",
    "PL": "PLN",
    "CH": "CHF",
    "NO": "NOK",
    "TR": "TRY",
}

# --- 游戏目录与商店价格 ---


def _store_params(extra: dict[str, object] | None = None) -> dict[str, object]:
    params: dict[str, object] = {"cc": STEAM_STORE_COUNTRY, "l": STEAM_STORE_LANGUAGE}
    if extra:
        params.update(extra)
    return params


def _as_int(value: object) -> int | None:
    return parse_optional_int(value)


def _discount_percent(initial: int | None, final: int | None, explicit: object = None) -> int | None:
    if (percent := _as_int(explicit)) is not None:
        return percent
    if initial and final is not None and initial > 0 and final < initial:
        return round((initial - final) * 100 / initial)
    return None


def _normalize_price(
    *,
    currency: object,
    initial: object,
    final: object,
    discount: object = None,
    initial_formatted: object = None,
    final_formatted: object = None,
) -> dict | None:
    """把各商店接口的差异字段统一成前端使用的价格结构（金额单位为分）。"""

    initial_cents = _as_int(initial)
    final_cents = _as_int(final)
    if initial_cents is None and final_cents is None:
        return None
    return {
        "currency": str(currency) if currency else None,
        "initial_cents": initial_cents,
        "final_cents": final_cents,
        "discount_percent": _discount_percent(initial_cents, final_cents, discount),
        "initial_formatted": str(initial_formatted) if initial_formatted else None,
        "final_formatted": str(final_formatted) if final_formatted else None,
    }


def fetch_store_search(term: str) -> list[dict]:
    """按关键词搜索 Steam 商店，返回带价格的候选游戏。"""

    payload = steam_http._get_json(_STORE_SEARCH_URL, _store_params({"term": term}))
    if not isinstance(payload, dict):
        raise SteamServiceError("Steam returned an invalid search response", status_code=502)

    results: list[dict] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        # storesearch 也会返回合辑/套装（type=sub/bundle），只有 app 能按 appid 赠送。
        if item.get("type") not in (None, "app"):
            continue
        app_id = _as_int(item.get("id"))
        name = str(item.get("name") or "").strip()
        if app_id is None or app_id <= 0 or not name:
            continue

        raw_price = item.get("price") if isinstance(item.get("price"), dict) else {}
        results.append(
            {
                "app_id": app_id,
                "name": name,
                "image_url": item.get("tiny_image") or item.get("header_image"),
                "price": _normalize_price(
                    currency=raw_price.get("currency"),
                    initial=raw_price.get("initial"),
                    final=raw_price.get("final"),
                ),
            }
        )
    return results


def fetch_featured_games() -> list[dict]:
    """读取 Steam 商店首页的热销、新品与特惠，作为默认推荐列表。"""

    payload = steam_http._get_json(_STORE_FEATURED_URL, {"cc": STEAM_STORE_COUNTRY, "l": STEAM_STORE_LANGUAGE})
    if not isinstance(payload, dict):
        raise SteamServiceError("Steam returned an invalid featured response", status_code=502)

    results: list[dict] = []
    seen: set[int] = set()
    for category in _FEATURED_CATEGORIES:
        section = payload.get(category)
        items = section.get("items") if isinstance(section, dict) else None
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            # type=0 表示单项应用；合辑/套装无法按 appid 赠送。
            if item.get("type") not in (None, 0):
                continue
            app_id = _as_int(item.get("id"))
            name = str(item.get("name") or "").strip()
            if app_id is None or app_id <= 0 or app_id in seen or not name:
                continue
            seen.add(app_id)
            results.append(
                {
                    "app_id": app_id,
                    "name": name,
                    "image_url": item.get("large_capsule_image")
                    or item.get("header_image")
                    or item.get("small_capsule_image"),
                    "price": _normalize_price(
                        currency=item.get("currency"),
                        initial=item.get("original_price"),
                        final=item.get("final_price"),
                        discount=item.get("discount_percent"),
                    ),
                    "category": category,
                }
            )
    return results


def fetch_game_details(app_id: int) -> dict:
    """读取单个游戏的详情与实时价格（下单时用于快照订单金额）。"""

    payload = steam_http._get_json(
        _STORE_APP_DETAILS_URL,
        _store_params({"appids": app_id}),
    )
    entry = payload.get(str(app_id)) if isinstance(payload, dict) else None
    if not isinstance(entry, dict) or not entry.get("success"):
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=404,
            code="app_unavailable",
        )

    data = entry.get("data")
    if not isinstance(data, dict):
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=502,
            code="app_unavailable",
        )

    price_overview = data.get("price_overview")
    price = None
    if isinstance(price_overview, dict) and not data.get("is_free"):
        price = _normalize_price(
            currency=price_overview.get("currency"),
            initial=price_overview.get("initial"),
            final=price_overview.get("final"),
            discount=price_overview.get("discount_percent"),
            initial_formatted=price_overview.get("initial_formatted"),
            final_formatted=price_overview.get("final_formatted"),
        )

    release_date = data.get("release_date") if isinstance(data.get("release_date"), dict) else {}
    # 自动购买需要 package id（addtocart 用 subid）。保留目录里每个 sub 的价格，
    # 便于下单后按订单价格挑选对应的 package，而不是盲买第一个。
    currency = (price or {}).get("currency") if price else None
    packages: list[dict] = []
    seen_packages: set[int] = set()
    for group in data.get("package_groups") or []:
        if not isinstance(group, dict):
            continue
        for sub in group.get("subs") or []:
            if not isinstance(sub, dict):
                continue
            package_id = _as_int(sub.get("packageid"))
            if package_id is None or package_id in seen_packages:
                continue
            seen_packages.add(package_id)
            packages.append(
                {
                    "package_id": package_id,
                    "final_cents": _as_int(sub.get("price_in_cents_with_discount")),
                    "currency": currency,
                }
            )
    for value in data.get("packages") or []:
        package_id = _as_int(value)
        if package_id is None or package_id in seen_packages:
            continue
        seen_packages.add(package_id)
        packages.append(
            {"package_id": package_id, "final_cents": None, "currency": currency}
        )

    dlc_ids: list[int] = []
    seen_dlc: set[int] = set()
    for raw_dlc in data.get("dlc") or []:
        dlc_id = _as_int(raw_dlc)
        if dlc_id is not None and dlc_id > 0 and dlc_id not in seen_dlc:
            seen_dlc.add(dlc_id)
            dlc_ids.append(dlc_id)

    fullgame = data.get("fullgame") if isinstance(data.get("fullgame"), dict) else {}
    fullgame_app_id = _as_int(fullgame.get("appid"))

    return {
        "app_id": app_id,
        "name": str(data.get("name") or "").strip() or f"App {app_id}",
        "type": str(data.get("type") or "").strip() or None,
        "is_free": bool(data.get("is_free")),
        "short_description": data.get("short_description") or None,
        "header_image": data.get("header_image") or None,
        "developers": ", ".join(str(item) for item in data.get("developers") or []) or None,
        "publishers": ", ".join(str(item) for item in data.get("publishers") or []) or None,
        "release_date": release_date.get("date") or None,
        "price": price,
        "packages": packages,
        "dlc": dlc_ids,
        "fullgame_app_id": fullgame_app_id,
    }


def parse_store_input(raw: str) -> tuple[str, int] | None:
    """解析用户输入的 Steam 商店链接或显式标识，普通搜索词返回 None。"""

    text = str(raw or "").strip()
    if not text:
        return None
    match = _STORE_URL_RE.search(text)
    if match is None:
        match = _STORE_PREFIX_RE.match(text)
    if match is None:
        return None
    kind = match.group(1).lower()
    entity_id = _as_int(match.group(2))
    if entity_id is None or entity_id <= 0:
        return None
    if kind in ("sub", "package"):
        return ("package", entity_id)
    if kind == "bundle":
        return ("bundle", entity_id)
    return ("app", entity_id)


def _infer_browse_currency(formatted: object = None) -> str:
    country = (STEAM_STORE_COUNTRY or "CN").strip().upper()
    if country in _COUNTRY_CURRENCY_MAP:
        return _COUNTRY_CURRENCY_MAP[country]
    text = str(formatted or "").strip()
    if "HK$" in text:
        return "HKD"
    if "NT$" in text:
        return "TWD"
    if "€" in text:
        return "EUR"
    if "£" in text:
        return "GBP"
    if "¥" in text or "￥" in text:
        return "CNY"
    if "$" in text:
        return "USD"
    return "CNY"


def _browse_item_image_url(item: dict) -> str | None:
    assets = item.get("assets") if isinstance(item.get("assets"), dict) else {}
    fmt = str(assets.get("asset_url_format") or "").strip()
    if fmt:
        if not fmt.startswith(("http://", "https://")):
            fmt = f"{_STORE_ASSET_CDN_BASE}{fmt.lstrip('/')}"
        for key in ("header", "main_capsule", "small_capsule", "library_capsule", "capsule"):
            filename = str(assets.get(key) or "").strip()
            if filename:
                return fmt.replace("${FILENAME}", filename)
    app_id = _as_int(item.get("appid"))
    if app_id is not None and app_id > 0:
        return f"{_STORE_ASSET_CDN_BASE}steam/apps/{app_id}/header.jpg"
    return None


def _browse_purchase_option_price(po: dict) -> dict | None:
    if not isinstance(po, dict):
        return None
    final_cents = _as_int(po.get("final_price_in_cents"))
    if final_cents is None:
        return None
    original_cents = _as_int(po.get("original_price_in_cents"))
    before_bundle_cents = _as_int(po.get("price_before_bundle_discount"))
    initial_cents = (
        original_cents if original_cents is not None else before_bundle_cents
    )
    if initial_cents is None:
        initial_cents = final_cents
    final_formatted = po.get("formatted_final_price")
    initial_formatted = (
        po.get("formatted_original_price")
        or po.get("formatted_price_before_bundle_discount")
    )
    discount = _as_int(po.get("combined_discount_pct"))
    if discount is None:
        discount = _as_int(po.get("discount_pct"))
    if discount is None:
        discount = _as_int(po.get("bundle_discount_pct"))
    return _normalize_price(
        currency=_infer_browse_currency(final_formatted),
        initial=initial_cents,
        final=final_cents,
        discount=discount,
        initial_formatted=initial_formatted,
        final_formatted=final_formatted,
    )


def _extract_browse_included_items(item: dict) -> list[dict]:
    raw_included = item.get("included_items")
    entries: list[dict] = []
    if isinstance(raw_included, dict):
        for bucket_key in ("included_apps", "included_packages"):
            bucket = raw_included.get(bucket_key)
            if isinstance(bucket, list):
                entries.extend(x for x in bucket if isinstance(x, dict))
    elif isinstance(raw_included, list):
        entries.extend(x for x in raw_included if isinstance(x, dict))

    result: list[dict] = []
    seen: set[tuple[int | None, int | None, str]] = set()
    for entry in entries:
        app_id = _as_int(entry.get("appid"))
        package_id = _as_int(entry.get("packageid"))
        name = str(entry.get("name") or "").strip()
        if not name:
            if app_id:
                name = f"App {app_id}"
            elif package_id:
                name = f"Package {package_id}"
            else:
                continue
        dedupe_key = (app_id, package_id, name)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        result.append(
            {
                "app_id": app_id,
                "package_id": package_id,
                "name": name,
            }
        )
    return result


def fetch_store_browse_items(
    ids: list[dict[str, int]],
    *,
    include_basic_info: bool = True,
    include_assets: bool = True,
    include_all_purchase_options: bool = True,
    include_included_items: bool = False,
    include_release: bool = False,
    included_data_request: dict[str, object] | None = None,
) -> list[dict]:
    """调用 ``IStoreBrowseService/GetItems/v1/`` 批量获取商店条目与全部购买项。"""

    if not ids:
        return []

    data_request: dict[str, object] = {
        "include_basic_info": include_basic_info,
        "include_assets": include_assets,
        "include_all_purchase_options": include_all_purchase_options,
        "include_included_items": include_included_items,
        "include_release": include_release,
    }
    if included_data_request:
        data_request["included_data_request"] = included_data_request

    items: list[dict] = []
    for index in range(0, len(ids), _STORE_BROWSE_BATCH_SIZE):
        chunk = ids[index : index + _STORE_BROWSE_BATCH_SIZE]
        input_payload = {
            "ids": chunk,
            "context": {
                "language": STEAM_STORE_LANGUAGE,
                "country_code": STEAM_STORE_COUNTRY,
                "steam_realm": 1,
            },
            "data_request": data_request,
        }
        payload = steam_http._get_json(
            _STORE_BROWSE_GET_ITEMS_URL,
            {
                "input_json": json.dumps(
                    input_payload, ensure_ascii=False, separators=(",", ":")
                )
            },
        )
        if not isinstance(payload, dict):
            raise SteamServiceError(
                "Steam returned an invalid store browse response", status_code=502
            )
        response = payload.get("response")
        store_items = (
            response.get("store_items") if isinstance(response, dict) else None
        )
        if isinstance(store_items, list):
            items.extend(entry for entry in store_items if isinstance(entry, dict))
    return items


def _pick_default_option_key(
    editions: list[dict], bundles: list[dict], dlcs: list[dict]
) -> str | None:
    for group in (editions, bundles, dlcs):
        for option in group:
            if option.get("is_giftable"):
                return str(option["option_key"])
    for group in (editions, bundles, dlcs):
        if group:
            return str(group[0]["option_key"])
    return None


def _build_bundle_option_from_po(
    po: dict,
    *,
    parent_app_id: int | None,
    fallback_name: str,
    image_url: str | None,
    included_items: list[dict] | None = None,
) -> dict | None:
    bundle_id = _as_int(po.get("bundleid"))
    if bundle_id is None or bundle_id <= 0:
        return None
    price = _browse_purchase_option_price(po)
    final_cents = (price or {}).get("final_cents")
    if price is None or final_cents is None or final_cents <= 0:
        return None
    must_as_set = bool(po.get("must_purchase_as_set"))
    bundle_type = "must_purchase_together" if must_as_set else "complete_the_set"
    option_kind = "bundle_mpt" if must_as_set else "bundle_cts"
    name = str(po.get("purchase_option_name") or fallback_name).strip() or f"Bundle {bundle_id}"
    return {
        "option_key": f"bundle:{bundle_id}",
        "item_type": "bundle",
        "option_kind": option_kind,
        "package_id": None,
        "bundle_id": bundle_id,
        "target_app_id": None,
        "parent_app_id": parent_app_id,
        "name": name,
        "image_url": image_url,
        "price": price,
        "is_giftable": bool(po.get("user_can_purchase_as_gift", True)),
        "requires_base_game": False,
        "requires_recipient_quote": True,
        "bundle_type": bundle_type,
        "bundle_discount_pct": _as_int(po.get("bundle_discount_pct")),
        "included_items": list(included_items or []),
    }


def _load_store_page_sources(
    app_id: int,
) -> tuple[list[dict], dict | None, SteamServiceError | None]:
    browse_error: SteamServiceError | None = None
    browse_items: list[dict] = []

    def _load_browse() -> list[dict]:
        return fetch_store_browse_items(
            [{"appid": app_id}],
            include_basic_info=True,
            include_assets=True,
            include_all_purchase_options=True,
            include_included_items=True,
            include_release=True,
        )

    def _load_details() -> dict | None:
        from app.integrations.steam import store_cache as steam_store_cache

        try:
            return steam_store_cache.get_game_details(app_id)
        except SteamServiceError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        browse_future = pool.submit(_load_browse)
        details_future = pool.submit(_load_details)
        try:
            browse_items = browse_future.result()
        except SteamServiceError as exc:
            browse_error = exc
        details = details_future.result()
    return browse_items, details, browse_error


def _select_main_store_item(
    browse_items: list[dict],
    details: dict | None,
    app_id: int,
    browse_error: SteamServiceError | None,
) -> dict | None:
    main_item = next(
        (item for item in browse_items if _as_int(item.get("appid")) == app_id),
        browse_items[0] if browse_items else None,
    )
    if main_item is None and details is None:
        if browse_error is not None:
            raise browse_error
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=404,
            code="app_unavailable",
        )
    if main_item is not None and not main_item.get("name") and not main_item.get("purchase_options") and details is None:
        raise SteamServiceError(
            "Steam game details are not available for this app",
            status_code=404,
            code="app_unavailable",
        )
    return main_item


def _build_edition_and_bundle_options(
    *,
    main_item: dict | None,
    details: dict | None,
    app_id: int,
    main_name: str,
    main_header_image: str | None,
    is_direct_dlc: bool,
    direct_parent_app_id: int | None,
) -> tuple[list[dict], list[dict], list[int], set[int]]:
    editions: list[dict] = []
    bundles: list[dict] = []
    edition_package_ids: set[int] = set()
    seen_bundle_ids: set[int] = set()
    bundle_ids_to_fetch: list[int] = []

    raw_purchase_options = (
        main_item.get("purchase_options") if main_item else None
    ) or []
    if not raw_purchase_options and main_item and isinstance(main_item.get("best_purchase_option"), dict):
        raw_purchase_options = [main_item["best_purchase_option"]]

    for po in raw_purchase_options:
        if not isinstance(po, dict):
            continue
        pkg_id = _as_int(po.get("packageid"))
        bnd_id = _as_int(po.get("bundleid"))
        if pkg_id is not None and pkg_id > 0:
            if pkg_id in edition_package_ids:
                continue
            price = _browse_purchase_option_price(po)
            final_cents = (price or {}).get("final_cents")
            if price is None or final_cents is None or final_cents <= 0:
                continue
            edition_package_ids.add(pkg_id)
            option_name = str(po.get("purchase_option_name") or main_name).strip() or main_name
            editions.append(
                {
                    "option_key": f"package:{pkg_id}",
                    "item_type": "package",
                    "option_kind": "dlc" if is_direct_dlc else "game_edition",
                    "package_id": pkg_id,
                    "bundle_id": None,
                    "target_app_id": app_id,
                    "parent_app_id": direct_parent_app_id,
                    "name": option_name,
                    "image_url": main_header_image,
                    "price": price,
                    "is_giftable": bool(po.get("user_can_purchase_as_gift", True)),
                    "requires_base_game": is_direct_dlc,
                    "requires_recipient_quote": False,
                    "bundle_type": None,
                    "bundle_discount_pct": None,
                    "included_items": [],
                }
            )
        elif bnd_id is not None and bnd_id > 0:
            if bnd_id in seen_bundle_ids:
                continue
            bundle_option = _build_bundle_option_from_po(
                po,
                parent_app_id=app_id,
                fallback_name=main_name,
                image_url=main_header_image,
            )
            if bundle_option is not None:
                seen_bundle_ids.add(bnd_id)
                bundle_ids_to_fetch.append(bnd_id)
                bundles.append(bundle_option)

    # 若 IStoreBrowseService 未返回选项但 appdetails 有价格与 package，则做兜底回退。
    if not editions and not bundles and details and not details.get("is_free") and details.get("price"):
        fallback_pkgs = details.get("packages") or []
        if fallback_pkgs:
            pkg_id = _as_int(fallback_pkgs[0].get("package_id"))
            if pkg_id is not None and pkg_id > 0:
                edition_package_ids.add(pkg_id)
                editions.append(
                    {
                        "option_key": f"package:{pkg_id}",
                        "item_type": "package",
                        "option_kind": "dlc" if is_direct_dlc else "game_edition",
                        "package_id": pkg_id,
                        "bundle_id": None,
                        "target_app_id": app_id,
                        "parent_app_id": direct_parent_app_id,
                        "name": main_name,
                        "image_url": main_header_image,
                        "price": details["price"],
                        "is_giftable": True,
                        "requires_base_game": is_direct_dlc,
                        "requires_recipient_quote": False,
                        "bundle_type": None,
                        "bundle_discount_pct": None,
                        "included_items": [],
                    }
                )
    return editions, bundles, bundle_ids_to_fetch, edition_package_ids


def _load_dlc_and_bundle_browse(
    dlc_ids: list[int],
    bundle_ids_to_fetch: list[int],
) -> tuple[list[dict], list[dict]]:
    dlc_browse_items: list[dict] = []
    bundle_browse_items: list[dict] = []
    if not dlc_ids and not bundle_ids_to_fetch:
        return dlc_browse_items, bundle_browse_items

    def _load_dlcs() -> list[dict]:
        if not dlc_ids:
            return []
        try:
            return fetch_store_browse_items(
                [{"appid": d} for d in dlc_ids],
                include_basic_info=True,
                include_assets=True,
                include_all_purchase_options=True,
                include_included_items=False,
                include_release=False,
            )
        except SteamServiceError:
            return []

    def _load_bundles() -> list[dict]:
        if not bundle_ids_to_fetch:
            return []
        try:
            return fetch_store_browse_items(
                [{"bundleid": b} for b in bundle_ids_to_fetch],
                include_basic_info=True,
                include_assets=True,
                include_all_purchase_options=True,
                include_included_items=True,
                include_release=False,
                included_data_request={"include_basic_info": True},
            )
        except SteamServiceError:
            return []

    with ThreadPoolExecutor(max_workers=2) as pool:
        dlc_future = pool.submit(_load_dlcs)
        bundle_future = pool.submit(_load_bundles)
        dlc_browse_items = dlc_future.result()
        bundle_browse_items = bundle_future.result()
    return dlc_browse_items, bundle_browse_items


def _merge_bundle_details(
    bundles: list[dict],
    bundle_browse_items: list[dict],
) -> None:
    if not bundle_browse_items:
        return
    bundle_map: dict[int, dict] = {}
    for item in bundle_browse_items:
        bid = _as_int(item.get("id")) or _as_int(item.get("bundleid"))
        if bid is not None and bid > 0:
            bundle_map[bid] = item
    for bundle_option in bundles:
        bid = bundle_option.get("bundle_id")
        detail_item = bundle_map.get(bid) if bid is not None else None
        if detail_item is not None:
            bundle_option["included_items"] = _extract_browse_included_items(detail_item)
            bundle_img = _browse_item_image_url(detail_item)
            if bundle_img:
                bundle_option["image_url"] = bundle_img


def _build_dlc_options(
    dlc_ids: list[int],
    dlc_browse_items: list[dict],
    edition_package_ids: set[int],
    app_id: int,
) -> list[dict]:
    dlc_by_id: dict[int, dict] = {}
    for item in dlc_browse_items:
        did = _as_int(item.get("appid")) or _as_int(item.get("id"))
        if did is not None and did > 0:
            dlc_by_id[did] = item

    dlcs: list[dict] = []
    seen_dlc_package_ids: set[int] = set()
    ordered_dlc_ids = [d for d in dlc_ids if d in dlc_by_id] + [
        d for d in dlc_by_id if d not in dlc_ids
    ]
    for dlc_appid in ordered_dlc_ids:
        dlc_item = dlc_by_id[dlc_appid]
        if dlc_item.get("is_free") is True:
            continue
        candidates: list[dict] = []
        best_po = dlc_item.get("best_purchase_option")
        if isinstance(best_po, dict):
            candidates.append(best_po)
        for po in dlc_item.get("purchase_options") or []:
            if isinstance(po, dict):
                candidates.append(po)

        chosen_po: dict | None = None
        chosen_pkg_id: int | None = None
        chosen_price: dict | None = None
        for po in candidates:
            pkg_id = _as_int(po.get("packageid"))
            if pkg_id is None or pkg_id <= 0:
                continue
            # 排除已在主游戏版本中出现过的 packageid（如主游戏豪华版/Dark Arisen 版）。
            if pkg_id in edition_package_ids or pkg_id in seen_dlc_package_ids:
                continue
            price = _browse_purchase_option_price(po)
            final_cents = (price or {}).get("final_cents")
            if price is None or final_cents is None or final_cents <= 0:
                continue
            chosen_po = po
            chosen_pkg_id = pkg_id
            chosen_price = price
            break

        if chosen_po is None or chosen_pkg_id is None or chosen_price is None:
            continue
        seen_dlc_package_ids.add(chosen_pkg_id)
        dlc_name = (
            str(
                dlc_item.get("name")
                or chosen_po.get("purchase_option_name")
                or f"DLC {dlc_appid}"
            ).strip()
        )
        dlcs.append(
            {
                "option_key": f"package:{chosen_pkg_id}",
                "item_type": "package",
                "option_kind": "dlc",
                "package_id": chosen_pkg_id,
                "bundle_id": None,
                "target_app_id": dlc_appid,
                "parent_app_id": app_id,
                "name": dlc_name,
                "image_url": _browse_item_image_url(dlc_item),
                "price": chosen_price,
                "is_giftable": bool(chosen_po.get("user_can_purchase_as_gift", True)),
                "requires_base_game": True,
                "requires_recipient_quote": False,
                "bundle_type": None,
                "bundle_discount_pct": None,
                "included_items": [],
            }
        )
    return dlcs


def fetch_store_page_options(app_id: int) -> dict:
    """聚合 Steam 商店单页全部可购项（游戏版本 / 捆绑包 / 页内 DLC）。"""

    if app_id <= 0:
        raise SteamServiceError("Invalid app_id", status_code=400, code="invalid_app_id")

    browse_items, details, browse_error = _load_store_page_sources(app_id)
    main_item = _select_main_store_item(browse_items, details, app_id, browse_error)

    main_name = (
        str((main_item or {}).get("name") or (details or {}).get("name") or "").strip()
        or f"App {app_id}"
    )
    main_header_image = (
        (details or {}).get("header_image")
        or (_browse_item_image_url(main_item) if main_item else None)
    )
    basic_info = (
        main_item.get("basic_info")
        if main_item and isinstance(main_item.get("basic_info"), dict)
        else {}
    )
    short_description = (
        (details or {}).get("short_description")
        or basic_info.get("short_description")
        or None
    )

    is_direct_dlc = (
        (_as_int((main_item or {}).get("type")) == 4)
        or ((details or {}).get("type") == "dlc")
    )
    direct_parent_app_id = (
        (details or {}).get("fullgame_app_id") if is_direct_dlc else app_id
    )

    editions, bundles, bundle_ids_to_fetch, edition_package_ids = (
        _build_edition_and_bundle_options(
            main_item=main_item,
            details=details,
            app_id=app_id,
            main_name=main_name,
            main_header_image=main_header_image,
            is_direct_dlc=is_direct_dlc,
            direct_parent_app_id=direct_parent_app_id,
        )
    )

    dlc_ids = list((details or {}).get("dlc") or [])
    dlc_browse_items, bundle_browse_items = _load_dlc_and_bundle_browse(
        dlc_ids, bundle_ids_to_fetch
    )
    _merge_bundle_details(bundles, bundle_browse_items)
    dlcs = _build_dlc_options(dlc_ids, dlc_browse_items, edition_package_ids, app_id)

    total_options = len(editions) + len(bundles) + len(dlcs)
    default_option_key = _pick_default_option_key(editions, bundles, dlcs)
    return {
        "app_id": app_id,
        "name": main_name,
        "header_image": main_header_image,
        "short_description": short_description,
        "store_url": f"{STEAM_STORE_BASE}/app/{app_id}/",
        "is_multi_option": total_options > 1,
        "default_option_key": default_option_key,
        "preselected_option_key": None,
        "groups": {
            "editions": editions,
            "bundles": bundles,
            "dlcs": dlcs,
        },
    }


def fetch_store_entity_options(entity_type: str, entity_id: int) -> dict:
    """按解析后的实体类型（app / package / bundle）返回商店可购项目录。"""

    if entity_id <= 0:
        raise SteamServiceError(
            "Invalid Steam store link or item identifier",
            status_code=400,
            code="invalid_store_input",
        )

    if entity_type == "app":
        return fetch_store_page_options(entity_id)

    if entity_type == "package":
        items = fetch_store_browse_items(
            [{"packageid": entity_id}],
            include_basic_info=True,
            include_assets=True,
            include_all_purchase_options=True,
            include_included_items=True,
            included_data_request={"include_basic_info": True},
        )
        item = items[0] if items else None
        if not isinstance(item, dict) or not item.get("name"):
            raise SteamServiceError(
                "Steam package details are not available",
                status_code=404,
                code="package_unavailable",
            )
        included = _extract_browse_included_items(item)
        first_app_id = next(
            (entry["app_id"] for entry in included if entry.get("app_id")),
            0,
        )
        po = item.get("best_purchase_option") if isinstance(item.get("best_purchase_option"), dict) else None
        if po is None:
            for candidate in item.get("purchase_options") or []:
                if isinstance(candidate, dict) and _as_int(candidate.get("packageid")) == entity_id:
                    po = candidate
                    break
        if po is None and (item.get("purchase_options") or []):
            first_po = item["purchase_options"][0]
            if isinstance(first_po, dict):
                po = first_po
        price = _browse_purchase_option_price(po) if po else None
        name = str(item.get("name") or f"Package {entity_id}").strip()
        image_url = _browse_item_image_url(item)
        if not image_url and first_app_id:
            image_url = f"{_STORE_ASSET_CDN_BASE}steam/apps/{first_app_id}/header.jpg"
        option_key = f"package:{entity_id}"
        editions: list[dict] = []
        if price is not None and (price.get("final_cents") or 0) > 0:
            editions.append(
                {
                    "option_key": option_key,
                    "item_type": "package",
                    "option_kind": "package",
                    "package_id": entity_id,
                    "bundle_id": None,
                    "target_app_id": first_app_id or None,
                    "parent_app_id": first_app_id or None,
                    "name": str((po or {}).get("purchase_option_name") or name).strip(),
                    "image_url": image_url,
                    "price": price,
                    "is_giftable": bool((po or {}).get("user_can_purchase_as_gift", True)),
                    "requires_base_game": False,
                    "requires_recipient_quote": False,
                    "bundle_type": None,
                    "bundle_discount_pct": None,
                    "included_items": included,
                }
            )
        return {
            "app_id": first_app_id,
            "name": name,
            "header_image": image_url,
            "short_description": None,
            "store_url": f"{STEAM_STORE_BASE}/sub/{entity_id}/",
            "is_multi_option": False,
            "default_option_key": option_key if editions else None,
            "preselected_option_key": option_key if editions else None,
            "groups": {
                "editions": editions,
                "bundles": [],
                "dlcs": [],
            },
        }

    if entity_type == "bundle":
        items = fetch_store_browse_items(
            [{"bundleid": entity_id}],
            include_basic_info=True,
            include_assets=True,
            include_all_purchase_options=True,
            include_included_items=True,
            included_data_request={"include_basic_info": True},
        )
        item = items[0] if items else None
        if not isinstance(item, dict) or not item.get("name"):
            raise SteamServiceError(
                "Steam bundle details are not available",
                status_code=404,
                code="bundle_unavailable",
            )
        included = _extract_browse_included_items(item)
        first_app_id = next(
            (entry["app_id"] for entry in included if entry.get("app_id")),
            0,
        )
        po = item.get("best_purchase_option") if isinstance(item.get("best_purchase_option"), dict) else None
        if po is None:
            for candidate in item.get("purchase_options") or []:
                if isinstance(candidate, dict) and _as_int(candidate.get("bundleid")) == entity_id:
                    po = candidate
                    break
        if po is None and (item.get("purchase_options") or []):
            first_po = item["purchase_options"][0]
            if isinstance(first_po, dict):
                po = first_po
        if po is not None and _as_int(po.get("bundleid")) is None:
            po = {**po, "bundleid": entity_id}
        name = str(item.get("name") or f"Bundle {entity_id}").strip()
        image_url = _browse_item_image_url(item)
        if not image_url and first_app_id:
            image_url = f"{_STORE_ASSET_CDN_BASE}steam/apps/{first_app_id}/header.jpg"
        bundle_option = (
            _build_bundle_option_from_po(
                po,
                parent_app_id=first_app_id or None,
                fallback_name=name,
                image_url=image_url,
                included_items=included,
            )
            if po is not None
            else None
        )
        option_key = f"bundle:{entity_id}"
        bundles = [bundle_option] if bundle_option is not None else []
        return {
            "app_id": first_app_id,
            "name": name,
            "header_image": image_url,
            "short_description": None,
            "store_url": f"{STEAM_STORE_BASE}/bundle/{entity_id}/",
            "is_multi_option": False,
            "default_option_key": option_key if bundles else None,
            "preselected_option_key": option_key if bundles else None,
            "groups": {
                "editions": [],
                "bundles": bundles,
                "dlcs": [],
            },
        }

    raise SteamServiceError(
        "Invalid Steam store link or item identifier",
        status_code=400,
        code="invalid_store_input",
    )
