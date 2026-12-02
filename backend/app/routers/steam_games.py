"""Steam 游戏商店浏览与游戏赠送订单路由（``/steam/games*``, ``/steam/orders*``）。"""

import hashlib

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.orm import Session

import app.game_orders as game_orders
import app.service_accounts as service_accounts
import app.steam_service as steam_service
from app import cache as redis_store
from app.config import (
    STEAM_PAYMENT_MODE,
    STEAM_STORE_COUNTRY,
    STEAM_STORE_LANGUAGE,
)
from app.database import get_db
from app.dependencies import get_current_user
from app.domain_types import FeatureKey, WalletBalanceStatus, unknown_wallet_balance
from app.features import require_feature
from app.framework.contracts import verify_payment_callback_secret
from app.models import GameOrder, User
from app.schemas import (
    GameOrderCreate,
    GameOrderOut,
    PaymentCallbackIn,
    SteamGameDetailOut,
    SteamGameListOut,
    SteamGamePriceOut,
    SteamGameSummaryOut,
)
from app.steam_service import SteamServiceError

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
    return SteamGameSummaryOut(
        app_id=app_id,
        name=name,
        image_url=image_url,
        price=SteamGamePriceOut(**price) if price else None,
        purchasable=purchasable,
        purchase_block_reason=reason,
        category=category,
    )


@router.get("/games/featured", response_model=SteamGameListOut)
def list_featured_games(
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGameListOut:
    """Steam 商店热销/新品/特惠，作为游戏选择页的默认推荐。"""

    cache_key = (
        f"steamnest:cache:steam:featured:"
        f"{STEAM_STORE_COUNTRY}:{STEAM_STORE_LANGUAGE}"
    )
    items = redis_store.get_or_set_json(
        cache_key, steam_service.fetch_featured_games
    )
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
    current_user: User = Depends(get_current_user),
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGameListOut:
    """按关键词实时搜索 Steam 商店游戏；关键词为空时返回空列表。"""

    term = query.strip()
    if not term:
        return SteamGameListOut(games=[], total=0, source="steam")

    balance = _wallet_availability_for_provider(db, provider_steam_id)
    digest = hashlib.sha256(term.lower().encode("utf-8")).hexdigest()[:16]
    search_key = (
        f"steamnest:cache:steam:search:"
        f"{STEAM_STORE_COUNTRY}:{STEAM_STORE_LANGUAGE}:{digest}"
    )
    items = redis_store.get_or_set_json(
        search_key,
        lambda: steam_service.fetch_store_search(term),
    )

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


@router.get("/games/{app_id}", response_model=SteamGameDetailOut)
def get_game_detail(
    app_id: int,
    provider_steam_id: str | None = None,
    current_user: User = Depends(get_current_user),
    _feature: None = _require_game_shop,
    db: Session = Depends(get_db),
) -> SteamGameDetailOut:
    """读取单个游戏的详情与实时价格。"""

    if app_id <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid app_id"
        )

    detail_key = (
        f"steamnest:cache:steam:app:{app_id}:"
        f"{STEAM_STORE_COUNTRY}:{STEAM_STORE_LANGUAGE}"
    )
    details = redis_store.get_or_set_json(
        detail_key,
        lambda: steam_service.fetch_game_details(app_id),
    )

    purchasable, reason = _evaluate_purchasable_state(
        details.get("price"),
        _wallet_availability_for_provider(db, provider_steam_id),
    )
    return SteamGameDetailOut(
        **details,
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
        payload.app_id,
        payload.message or None,
        payload.signature or None,
        payload.provider_steam_id,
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
    background.add_task(game_orders.deliver_order_by_id, order.id)
    return order


@router.post("/orders/{order_id}/pay", response_model=GameOrderOut)
def pay_game_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> GameOrder:
    """确认支付并立即触发服务账号赠送。

    默认的 mock 模式用于本地验收；生产环境应设置 ``STEAM_PAYMENT_MODE=callback``，
    由外部支付系统调用 ``/steam/orders/payment-callback`` 确认付款。
    """

    if STEAM_PAYMENT_MODE != "mock":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment must be confirmed by the payment provider",
        )

    order = game_orders.get_order(db, current_user.id, order_id)
    return game_orders.mark_paid(db, order, "mock")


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
