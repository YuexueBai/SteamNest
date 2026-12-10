"""基础设施状态与事件统计（Docker Compose 的 Nginx / Redis / Kafka 验收入口）。"""

from fastapi import APIRouter

from app.infra import redis_store as cache
from app.infra import events
from app.core.config import (
    KAFKA_CONSUMER_GROUP,
    KAFKA_DLQ_TOPIC,
    KAFKA_EVENTS_TOPIC,
)
from app.framework.metrics import metrics_registry

router = APIRouter(prefix="/system", tags=["system"])


@router.get("/status")
def system_status() -> dict[str, object]:
    """公开只读：只暴露连通性与事件计数，不包含业务隐私字段。"""

    redis_ok = cache.ping()
    kafka_ok = events.kafka_available()
    summary = cache.event_summary(limit=0) if redis_ok else {}

    degraded = (cache.configured() and not redis_ok) or (
        events.kafka_configured() and not kafka_ok
    )
    return {
        "status": "degraded" if degraded else "ok",
        "redis": {
            "configured": cache.configured(),
            "ok": redis_ok,
        },
        "kafka": {
            "configured": events.kafka_configured(),
            "ok": kafka_ok,
            "events_topic": KAFKA_EVENTS_TOPIC,
            "dlq_topic": KAFKA_DLQ_TOPIC,
            "consumer_group": KAFKA_CONSUMER_GROUP,
        },
        "events": {
            "counts": summary.get("counts", {}),
            "last": summary.get("last"),
        },
    }


@router.get("/metrics")
def system_metrics() -> dict[str, object]:
    """公开只读：返回各路由模板 P50/P95/P99 耗时与上游 Steam 耗时占比（不含隐私字段）。"""

    return metrics_registry.snapshot()
