"""Steam 社区奖励购买与赠送接口（``/steam/awards/*``）。

收礼人固定为当前登录账号绑定的 SteamID；奖励默认整套、允许逐项取消勾选，
按所选奖励的 Steam 点数计价。
- 浏览目录/报价/下单受 ``community_rewards`` 功能开关控制
- 历史订单列表、支付、取消、重试始终开放（与 ``game_shop`` 开关策略一致）
"""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

import app.award_orders as award_orders
from app.config import STEAM_PAYMENT_MODE
from app.database import get_db
from app.dependencies import get_current_user
from app.domain_types import FeatureKey
from app.features import require_feature
from app.framework.contracts import verify_payment_callback_secret
from app.models import AwardOrder, User
from app.schemas import (
    AwardOfferOut,
    AwardOrderCreate,
    AwardOrderOut,
    AwardShowcaseOut,
    PaymentCallbackIn,
)

router = APIRouter(prefix="/steam/awards", tags=["awards"])

_require_community_rewards = Depends(require_feature(FeatureKey.COMMUNITY_REWARDS))


@router.get(
    "/catalog",
    response_model=AwardShowcaseOut,
    dependencies=[_require_community_rewards],
)
def get_award_catalog(
    response: Response,
    db: Session = Depends(get_db),
) -> dict:
    """公开目录：无需登录，返回定价、奖励目录与服务账号可购买状态。"""

    response.headers["Cache-Control"] = "public, max-age=30"
    return award_orders.build_showcase(db)


@router.get(
    "/offer",
    response_model=AwardOfferOut,
    dependencies=[_require_community_rewards],
)
def get_award_offer(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """预览当前绑定 Steam 账号仍可获得的社区奖励、服务账号点数与价格。"""

    return award_orders.build_offer(db, current_user.id)


@router.get("/orders", response_model=list[AwardOrderOut])
def list_award_orders(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[AwardOrder]:
    """当前账号的奖励订单（最新在前），顺带取消超时未支付订单。"""

    award_orders.expire_pending_orders(db, user_id=current_user.id)
    return award_orders.list_orders(db, current_user.id)


@router.get("/orders/{order_id}", response_model=AwardOrderOut)
def get_award_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """按主键轻量查询单笔奖励订单，供前端异步履约期间退避轮询使用。"""

    return award_orders.get_order(db, current_user.id, order_id)


@router.post(
    "/orders",
    response_model=AwardOrderOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[_require_community_rewards],
)
def create_award_order(
    payload: AwardOrderCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """创建奖励订单；免费模式立即派发异步交付，收费模式进入待支付。"""

    return award_orders.create_order(
        db,
        current_user.id,
        payload.provider_steam_id,
        payload.reactionids,
    )


@router.post(
    "/orders/payment-callback",
    response_model=AwardOrderOut,
    dependencies=[Depends(verify_payment_callback_secret)],
)
def award_order_payment_callback(
    payload: PaymentCallbackIn,
    db: Session = Depends(get_db),
) -> AwardOrder:
    """外部支付系统回调：确认付款后立即交付社区奖励。"""

    order = db.get(AwardOrder, payload.order_id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Order not found"
        )
    return award_orders.mark_paid(db, order, payload.payment_reference)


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

    order = award_orders.get_order(db, current_user.id, order_id)
    return award_orders.mark_paid(db, order, "mock")


@router.post("/orders/{order_id}/retry", response_model=AwardOrderOut)
def retry_award_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """先对账再只重试 pending/failed 项，已 sent 项不会重复赠送。"""

    return award_orders.retry_delivery(db, current_user.id, order_id)


@router.post("/orders/{order_id}/cancel", response_model=AwardOrderOut)
def cancel_award_order(
    order_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AwardOrder:
    """取消尚未支付的订单并释放点数占用。"""

    return award_orders.cancel_order(db, current_user.id, order_id)
