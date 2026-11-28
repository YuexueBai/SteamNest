"""Steam 社区奖励购买与赠送接口（需求 10）。

收礼人固定为当前登录账号绑定的 SteamID；奖励默认整套、允许逐项取消勾选，
按所选奖励的 Steam 点数计价。测试期 free_mode 默认免单，收费路径复用现有
STEAM_PAYMENT_MODE（mock / callback）。
"""

import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from sqlalchemy.orm import Session

import app.award_orders as award_orders
from app.config import STEAM_PAYMENT_CALLBACK_SECRET, STEAM_PAYMENT_MODE
from app.database import get_db
from app.dependencies import get_current_user
from app.models import AwardOrder, User
from app.schemas import (
    AwardOfferOut,
    AwardOrderCreate,
    AwardOrderOut,
    AwardShowcaseOut,
    PaymentCallbackIn,
)
from app.steam_service import SteamServiceError

router = APIRouter(prefix="/steam/awards", tags=["awards"])


def _http_error(exc: SteamServiceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/catalog", response_model=AwardShowcaseOut)
def get_award_catalog(
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """公开目录：无需登录，返回定价、奖励目录与服务账号可购买状态。"""

    # 与进程内 30 秒缓存一致；Steam 读取失败时由 build_showcase 回退最近快照。
    response.headers["Cache-Control"] = "public, max-age=30"
    try:
        return award_orders.build_showcase(db)
    except SteamServiceError as exc:
        raise _http_error(exc) from exc


@router.get("/offer", response_model=AwardOfferOut)
def get_award_offer(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """预览当前绑定 Steam 账号仍可获得的社区奖励、服务账号点数与价格。"""

    try:
        return award_orders.build_offer(db, current_user.id)
    except SteamServiceError as exc:
        raise _http_error(exc) from exc


@router.get("/orders", response_model=list[AwardOrderOut])
def list_award_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[AwardOrder]:
    """当前账号的奖励订单（最新在前），顺带取消超时未支付订单。"""

    award_orders.expire_pending_orders(db, user_id=current_user.id)
    return award_orders.list_orders(db, current_user.id)


@router.post(
    "/orders", response_model=AwardOrderOut, status_code=status.HTTP_201_CREATED
)
def create_award_order(
    payload: AwardOrderCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """创建奖励订单；免费模式立即交付，收费模式进入待支付。"""

    try:
        return award_orders.create_order(
            db,
            current_user.id,
            payload.provider_steam_id,
            payload.reactionids,
        )
    except SteamServiceError as exc:
        raise _http_error(exc) from exc


@router.post("/orders/payment-callback", response_model=AwardOrderOut)
def award_order_payment_callback(
    payload: PaymentCallbackIn,
    x_payment_secret: str | None = Header(default=None, alias="X-Payment-Secret"),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """外部支付系统回调：确认付款后立即交付社区奖励。"""

    if not STEAM_PAYMENT_CALLBACK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment callback is not configured",
        )
    if not x_payment_secret or not secrets.compare_digest(
        x_payment_secret, STEAM_PAYMENT_CALLBACK_SECRET
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid payment callback secret",
        )

    order = db.get(AwardOrder, payload.order_id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Order not found"
        )
    try:
        return award_orders.mark_paid(db, order, payload.payment_reference)
    except SteamServiceError as exc:
        raise _http_error(exc) from exc


@router.post("/orders/{order_id}/pay", response_model=AwardOrderOut)
def pay_award_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """mock 支付模式下确认支付并立即交付。"""

    if STEAM_PAYMENT_MODE != "mock":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Payment must be confirmed by the payment provider",
        )

    try:
        order = award_orders.get_order(db, current_user.id, order_id)
        return award_orders.mark_paid(db, order, "mock")
    except SteamServiceError as exc:
        raise _http_error(exc) from exc


@router.post("/orders/{order_id}/retry", response_model=AwardOrderOut)
def retry_award_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """先对账再只重试 pending/failed 项，已 sent 项不会重复赠送。"""

    try:
        return award_orders.retry_delivery(db, current_user.id, order_id)
    except SteamServiceError as exc:
        raise _http_error(exc) from exc


@router.post("/orders/{order_id}/cancel", response_model=AwardOrderOut)
def cancel_award_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """取消尚未支付的订单并释放点数占用。"""

    try:
        return award_orders.cancel_order(db, current_user.id, order_id)
    except SteamServiceError as exc:
        raise _http_error(exc) from exc
