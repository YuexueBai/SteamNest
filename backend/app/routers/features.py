"""公开只读功能开关（需求 9），供用户端决定是否渲染付费服务界面。"""

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.database import get_db
from app.features import FEATURE_DEFINITIONS, is_feature_enabled
from app.schemas import FeatureStatesOut

router = APIRouter(tags=["features"])


@router.get("/features", response_model=FeatureStatesOut)
def list_features(db: Session = Depends(get_db)) -> FeatureStatesOut:
    """无需登录；只暴露开关布尔值，不含敏感信息。"""

    return FeatureStatesOut(
        features={
            definition.key: is_feature_enabled(db, definition.key)
            for definition in FEATURE_DEFINITIONS
        }
    )
