"""公开只读功能开关接口（``GET /features``），供用户端决定是否渲染付费服务界面。"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.domains.account.features import get_feature_map
from app.core.schemas import FeatureStatesOut

router = APIRouter(tags=["features"])


@router.get("/features", response_model=FeatureStatesOut)
def list_features(db: Session = Depends(get_db)) -> FeatureStatesOut:
    """无需登录；只暴露开关布尔值，不含敏感信息。"""

    return FeatureStatesOut(features=get_feature_map(db))
