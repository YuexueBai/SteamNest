"""社区奖励定价管理接口（使用共享密钥 ``X-Admin-Token`` 鉴权）。

与 ``admin_console.py`` 的管理员账号 Bearer Token 体系区分：
- 本模块仅负责社区奖励的定价与免费模式配置（``/admin/awards/*``）；
- 未配置 ``STEAM_ADMIN_TOKEN`` 时返回 503，密钥错误返回 401。
"""

import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

import app.award_orders as award_orders
from app.config import STEAM_ADMIN_TOKEN
from app.database import get_db
from app.models import AwardPricing
from app.schemas import AwardPricingOut, AwardPricingUpdate

router = APIRouter(prefix="/admin/awards", tags=["awards-admin"])


def require_award_admin_token(
    x_admin_token: str | None = Header(default=None, alias="X-Admin-Token"),
) -> None:
    if not STEAM_ADMIN_TOKEN:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Award admin API is not configured",
        )
    if not x_admin_token or not secrets.compare_digest(
        x_admin_token.encode("utf-8"), STEAM_ADMIN_TOKEN.encode("utf-8")
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid admin token",
        )


@router.get(
    "/pricing",
    response_model=AwardPricingOut,
    dependencies=[Depends(require_award_admin_token)],
)
def get_award_pricing(db: Session = Depends(get_db)) -> AwardPricing:
    return award_orders.get_pricing(db)


@router.put(
    "/pricing",
    response_model=AwardPricingOut,
    dependencies=[Depends(require_award_admin_token)],
)
def update_award_pricing(
    payload: AwardPricingUpdate,
    db: Session = Depends(get_db),
) -> AwardPricing:
    """修改免费模式开关与每 1000 点价格；仅影响新创建的订单。"""

    return award_orders.update_pricing(
        db,
        free_mode=payload.free_mode,
        price_cents_per_1000_points=payload.price_cents_per_1000_points,
        currency=payload.currency,
    )
