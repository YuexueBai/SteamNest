"""Steam 游戏商店浏览与游戏赠送订单路由（``/steam/games*``, ``/steam/orders*``）。"""

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.orm import Session

import app.domains.games.orders as game_orders
import app.domains.games.pricing as game_pricing
import app.integrations.steam.accounts as service_accounts
import app.integrations.steam.store as steam_store
import app.integrations.steam.store_cache as steam_store_cache
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.domain_types import FeatureKey, WalletBalanceStatus, unknown_wallet_balance
from app.domains.account.features import require_feature
from app.framework.contracts import verify_payment_callback_secret
from app.core.models import GameOrder, User
from app.core.schemas import (
    GameOrderCreate,
    GameOrderOut,
    GamePricingOut,
    PaymentCallbackIn,
    SteamBundleIncludedItemOut,
    SteamGameDetailOut,
    SteamGameListOut,
    SteamGamePriceOut,
    SteamGameSummaryOut,
    SteamGiftQuoteIn,
    SteamGiftQuoteOut,
    SteamPurchaseOptionOut,
    SteamQuotedPackageOut,
    SteamStorePageOptionGroupsOut,
    SteamStorePageOptionsOut,
    SteamStoreResolveIn,
)
from app.integrations.steam.http import SteamServiceError

router = APIRouter(prefix="/steam", tags=["steam"])

_require_game_shop = Depends(require_feature(FeatureKey.GAME_SHOP))


def _wallet_availability_for_provider(
    db: Session, provider_steam_id: str | None
) -> dict:
    """所选服务账号的余额与可用余额；未配置或已被禁用时按未知处理，不阻塞目录浏览。

    ``balance_cents`` 仍是钱包原始余额；``available_cents`` 额外扣除本站未释放的预扣，
    用于判断现在还能不能再下一单。前端只展示原始余额。
    """

    try:
        account = service_accounts.resolve_account(provider_steam_id)
    except SteamServiceError:
        return unknown_wallet_balance()
    if account is None:
        return unknown_wallet_balance()
    balance = service_accounts.cached_wallet_balance(account)
    cents = balance.get("balance_cents")
    if balance.get("balance_status") != WalletBalanceStatus.READY or cents is None:
        return balance
    held = game_orders.reserved_cents(
        db,
        account.steam_id,
        game_orders.currency_code(balance.get("balance_currency")),
    )
    return {
        **balance,
        "reserved_cents": held,
        "available_cents": max(0, int(cents) - held),
    }


def _evaluate_purchasable_state(
    price: dict | None, balance: dict
) -> tuple[bool | None, str | None]:
    """判断服务账号可用余额能否覆盖当前价格；余额未知时返回 (None, None) 保持可点击。

    服务账号钱包与商店在同一地区部署，这里直接比较最小货币单位；币种不一致时
    由下单接口做最终校验，不在浏览阶段误禁用。
    """

    if not price:
        return None, None
    final_cents = price.get("final_cents")
    if final_cents is None:
        return None, None
    available = balance.get("available_cents")
    if available is None:
        available = balance.get("balance_cents")
    if balance.get("balance_status") != WalletBalanceStatus.READY or available is None:
        return None, None
    if available >= int(final_cents):
        return True, None
    return False, "insufficient_balance"


def _build_game_summary(
    *,
    app_id: int,
    name: str,
    image_url: str | None,
    price: dict | None,
    category: str | None,
    balance: dict,
) -> SteamGameSummaryOut:
    purchasable, reason = _evaluate_purchasable_state(price, balance)
    enriched_price = game_pricing.enrich_game_price(price)
    return SteamGameSummaryOut(
        app_id=app_id,
        name=name,
        image_url=image_url,
        price=SteamGamePriceOut(**enriched_price) if enriched_price else None,
        purchasable=purchasable,
        purchase_block_reason=reason,
        category=category,
    )


@router.get("/games/pricing", response_model=GamePricingOut)
def get_game_pricing() -> GamePricingOut:
    """公开游戏折扣配置：前端展示当前站内打折系数，无需登录。"""

    snapshot = game_pricing.get_game_pricing()
    return GamePricingOut(
        rate_bps=snapshot.rate_bps,
        rate=snapshot.rate,
        label=snapshot.label,
        mode=snapshot.mode,
    )


@router.get("/games/featured", response_model=SteamGameListOut)
def list_featured_games(
    provider_steam_id: str | None = None,
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGameListOut:
    """Steam 商店热销/新品/特惠（无需登录），每日后台拉取一次，用户访问直接读多级持久化缓存。"""

    items = steam_store_cache.get_featured_games(db=db)
    balance = _wallet_availability_for_provider(db, provider_steam_id)
    games = [
        _build_game_summary(
            app_id=item["app_id"],
            name=item["name"],
            image_url=item.get("image_url"),
            price=item.get("price"),
            category=item.get("category"),
            balance=balance,
        )
        for item in items
    ]
    return SteamGameListOut(games=games, total=len(games), source="steam")


@router.get("/games", response_model=SteamGameListOut)
def list_games(
    query: str = "",
    provider_steam_id: str | None = None,
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGameListOut:
    """按关键词搜索 Steam 商店游戏（无需登录，L1+L2+SWR+Singleflight）；关键词为空时返回空列表。"""

    term = query.strip()
    if not term:
        return SteamGameListOut(games=[], total=0, source="steam")

    balance = _wallet_availability_for_provider(db, provider_steam_id)
    items = steam_store_cache.get_store_search(term)

    games = [
        _build_game_summary(
            app_id=item["app_id"],
            name=item["name"],
            image_url=item.get("image_url"),
            price=item.get("price"),
            category=None,
            balance=balance,
        )
        for item in items
    ]
    return SteamGameListOut(games=games, total=len(games), source="steam")


def _build_purchase_option(
    option: dict, balance: dict
) -> SteamPurchaseOptionOut:
    raw_price = option.get("price")
    is_giftable = bool(option.get("is_giftable", True))
    if not is_giftable:
        purchasable: bool | None = False
        reason: str | None = "not_giftable"
    else:
        purchasable, reason = _evaluate_purchasable_state(raw_price, balance)
    enriched_price = game_pricing.enrich_game_price(raw_price)
    included_items = [
        SteamBundleIncludedItemOut(
            app_id=item.get("app_id"),
            package_id=item.get("package_id"),
            name=item["name"],
        )
        for item in option.get("included_items") or []
        if isinstance(item, dict) and item.get("name")
    ]
    return SteamPurchaseOptionOut(
        option_key=str(option["option_key"]),
        item_type=option["item_type"],
        option_kind=option["option_kind"],
        package_id=option.get("package_id"),
        bundle_id=option.get("bundle_id"),
        target_app_id=option.get("target_app_id"),
        parent_app_id=option.get("parent_app_id"),
        name=str(option["name"]),
        image_url=option.get("image_url"),
        price=SteamGamePriceOut(**enriched_price) if enriched_price else None,
        is_giftable=is_giftable,
        requires_base_game=bool(option.get("requires_base_game", False)),
        requires_recipient_quote=bool(option.get("requires_recipient_quote", False)),
        bundle_type=option.get("bundle_type"),
        bundle_discount_pct=option.get("bundle_discount_pct"),
        included_items=included_items,
        purchasable=purchasable,
        purchase_block_reason=reason,
    )


def _enrich_store_page_options(
    raw_page: dict, balance: dict
) -> SteamStorePageOptionsOut:
    raw_groups = raw_page.get("groups") if isinstance(raw_page.get("groups"), dict) else {}
    editions = [
        _build_purchase_option(item, balance)
        for item in raw_groups.get("editions") or []
        if isinstance(item, dict)
    ]
    bundles = [
        _build_purchase_option(item, balance)
        for item in raw_groups.get("bundles") or []
        if isinstance(item, dict)
    ]
    dlcs = [
        _build_purchase_option(item, balance)
        for item in raw_groups.get("dlcs") or []
        if isinstance(item, dict)
    ]
    return SteamStorePageOptionsOut(
        app_id=int(raw_page.get("app_id") or 0),
        name=str(raw_page.get("name") or ""),
        header_image=raw_page.get("header_image"),
        short_description=raw_page.get("short_description"),
        store_url=raw_page.get("store_url"),
        is_multi_option=bool(raw_page.get("is_multi_option")),
        default_option_key=raw_page.get("default_option_key"),
        preselected_option_key=raw_page.get("preselected_option_key"),
        groups=SteamStorePageOptionGroupsOut(
            editions=editions,
            bundles=bundles,
            dlcs=dlcs,
        ),
    )


@router.post("/games/resolve", response_model=SteamStorePageOptionsOut)
def resolve_store_input(
    payload: SteamStoreResolveIn,
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamStorePageOptionsOut:
    """解析用户粘贴的 Steam 商店链接（/app/、/sub/、/bundle/，无需登录）并返回该页全部可购项。"""

    parsed = steam_store.parse_store_input(payload.input)
    if parsed is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Steam store link or item identifier",
        )
    entity_type, entity_id = parsed
    raw_page = steam_store_cache.get_store_entity_options(entity_type, entity_id)
    balance = _wallet_availability_for_provider(db, payload.provider_steam_id)
    return _enrich_store_page_options(raw_page, balance)


@router.post("/games/quote", response_model=SteamGiftQuoteOut)
def quote_game_option(
    payload: SteamGiftQuoteIn,
    current_user: User = Depends(get_current_user),
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGiftQuoteOut:
    """按当前绑定收礼账号实时试算价格（CTS 捆绑包按库扣减）并预检拥有/本体资格。"""

    quoted = game_orders.quote_gift_option(
        db,
        current_user.id,
        item_type=payload.item_type,
        package_id=payload.package_id,
        bundle_id=payload.bundle_id,
        app_id=payload.app_id,
        target_app_id=payload.target_app_id,
        option_name=payload.option_name,
        list_price_cents=payload.list_price_cents,
        service_steam_id=payload.provider_steam_id,
        refresh=payload.refresh,
    )
    raw_price = quoted.get("price")
    raw_packages = quoted.get("included_packages") or []
    return SteamGiftQuoteOut(
        giftable=bool(quoted.get("giftable")),
        block_reason=quoted.get("block_reason"),
        block_message=quoted.get("block_message"),
        required_app_id=quoted.get("required_app_id"),
        quote_id=quoted.get("quote_id"),
        expires_at=quoted.get("expires_at"),
        price=SteamGamePriceOut(**raw_price) if isinstance(raw_price, dict) else None,
        base_cents=quoted.get("base_cents"),
        discount_cents=quoted.get("discount_cents"),
        list_price_cents=quoted.get("list_price_cents"),
        deducted_cents=quoted.get("deducted_cents"),
        included_packages=[
            SteamQuotedPackageOut(**pkg)
            for pkg in raw_packages
            if isinstance(pkg, dict) and pkg.get("package_id")
        ],
        purchasable=quoted.get("purchasable"),
        purchase_block_reason=quoted.get("purchase_block_reason"),
    )


@router.get("/games/{app_id}/options", response_model=SteamStorePageOptionsOut)
def get_game_options(
    app_id: int,
    provider_steam_id: str | None = None,
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamStorePageOptionsOut:
    """读取单个 Steam 商店页的全部可购项（版本 / 捆绑包 / DLC，无需登录）并附加余额状态。"""

    if app_id <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid app_id"
        )

    raw_page = steam_store_cache.get_store_page_options(app_id)
    balance = _wallet_availability_for_provider(db, provider_steam_id)
    return _enrich_store_page_options(raw_page, balance)


@router.get("/games/{app_id}", response_model=SteamGameDetailOut)
def get_game_detail(
    app_id: int,
    provider_steam_id: str | None = None,
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGameDetailOut:
    """读取单个游戏的详情与价格（无需登录，走 L1+L2+SWR 缓存）。"""

    if app_id <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid app_id"
        )

    details = steam_store_cache.get_game_details(app_id)

    purchasable, reason = _evaluate_purchasable_state(
        details.get("price"),
        _wallet_availability_for_provider(db, provider_steam_id),
    )
    enriched_price = game_pricing.enrich_game_price(details.get("price"))
    return SteamGameDetailOut(
        **{**details, "price": enriched_price},
        purchasable=purchasable,
        purchase_block_reason=reason,
    )


@router.get("/orders", response_model=list[GameOrderOut])
def list_game_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[GameOrder]:
    """当前账号的购买/赠送订单（最新在前），顺带取消已超时的未支付订单。"""

    game_orders.expire_pending_orders(db, user_id=current_user.id)
    return game_orders.list_orders(db, current_user.id)


@router.post(
    "/orders",
    response_model=GameOrderOut,
    status_code=status.HTTP_201_CREATED,
)
def create_game_order(
    payload: GameOrderCreate,
    current_user: User = Depends(get_current_user),
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> GameOrder:
    """选择游戏并创建待支付订单，同时按所选服务账号的钱包余额预扣。"""

    return game_orders.create_order(
        db,
        current_user.id,
        app_id=payload.app_id,
        service_steam_id=payload.provider_steam_id,
        item_type=payload.item_type,
        package_id=payload.package_id,
        bundle_id=payload.bundle_id,
        target_app_id=payload.target_app_id,
        option_name=payload.option_name,
        quote_id=payload.quote_id,
    )


@router.post(
    "/orders/payment-callback",
    response_model=GameOrderOut,
    dependencies=[Depends(verify_payment_callback_secret)],
)
def game_order_payment_callback(
    payload: PaymentCallbackIn,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> GameOrder:
    """外部支付系统回调：确认付款后立即返回，赠送/扣款在后台完成。

    回调不依赖站点登录态，通过共享密钥（``STEAM_PAYMENT_CALLBACK_SECRET``）鉴权。
    """

    order = db.get(GameOrder, payload.order_id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Order not found"
        )

    order = game_orders.mark_paid(
        db, order, payload.payment_reference, deliver=False
    )
    if game_orders.is_delivery_enabled():
        background.add_task(game_orders.deliver_order_by_id, order.id)
    else:
        order = game_orders.record_delivery_disabled(db, order)
    return order


@router.post("/orders/{order_id}/gift", response_model=GameOrderOut)
def retry_game_delivery(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GameOrder:
    """已支付但赠送失败的订单可以重试赠送。"""

    return game_orders.retry_delivery(db, current_user.id, order_id)


@router.post("/orders/{order_id}/cancel", response_model=GameOrderOut)
def cancel_game_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GameOrder:
    """取消尚未支付的订单并释放预扣余额。"""

    return game_orders.cancel_order(db, current_user.id, order_id)
