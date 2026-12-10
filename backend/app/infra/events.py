"""Kafka 领域事件发布（可选基础设施）。

``KAFKA_BOOTSTRAP_SERVERS`` 为空时不创建 producer，``publish_event`` 直接返回
False，业务流程只写数据库。配置后使用 confluent-kafka 的同步 Producer：
``produce`` 入队后立即 ``poll(0)``，投递结果由回调记录日志，不阻塞 HTTP 请求。
事件里只放业务 ID / 状态 / 金额，禁止放密码、Token、Cookie 等敏感字段。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from app.core.config import (
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_CLIENT_ID,
    KAFKA_EVENTS_TOPIC,
)

logger = logging.getLogger("steamnest.events")

EVENT_VERSION = 1

# 事件类型常量：worker / 前端 / 下游系统按这些字符串做分流。
USER_REGISTERED = "user.registered"
USER_LOGGED_IN = "user.logged_in"
USER_LOGGED_OUT = "user.logged_out"
EMAIL_VERIFICATION_SENT = "auth.email_verification_sent"
STEAM_BOUND = "steam.bound"
STEAM_UNBOUND = "steam.unbound"
FRIEND_REQUEST_UPDATED = "friend_request.updated"
GAME_ORDER_CREATED = "game_order.created"
GAME_ORDER_PAID = "game_order.paid"
GAME_ORDER_GIFTED = "game_order.gifted"
GAME_ORDER_FAILED = "game_order.failed"
GAME_ORDER_CANCELLED = "game_order.cancelled"
GAME_ORDER_REFUNDED = "game_order.refunded"
AWARD_ORDER_CREATED = "award_order.created"
AWARD_ORDER_PAID = "award_order.paid"
AWARD_ORDER_DELIVERY_REQUESTED = "award_order.delivery_requested"
AWARD_ORDER_DELIVERED = "award_order.delivered"
AWARD_ORDER_PARTIALLY_DELIVERED = "award_order.partially_delivered"
AWARD_ORDER_FAILED = "award_order.failed"
AWARD_ORDER_CANCELLED = "award_order.cancelled"
AWARD_ORDER_REFUNDED = "award_order.refunded"
PAYMENT_ALERT = "payment.alert"
FEATURE_UPDATED = "feature.updated"

_producer: Any = None
_producer_lock = threading.Lock()
_health_checked_at = 0.0
_health_ok = False
_HEALTH_CACHE_SECONDS = 10.0


def kafka_configured() -> bool:
    return bool(KAFKA_BOOTSTRAP_SERVERS)


def _build_producer() -> Any:
    try:
        from confluent_kafka import Producer
    except ImportError:
        logger.warning("confluent-kafka is not installed; Kafka events are disabled")
        return None

    try:
        return Producer(
            {
                "bootstrap.servers": KAFKA_BOOTSTRAP_SERVERS,
                "client.id": KAFKA_CLIENT_ID,
                # 幂等生产 + all 确认，避免重试导致重复/丢事件。
                "acks": "all",
                "enable.idempotence": True,
                "message.timeout.ms": 5000,
                "queue.buffering.max.messages": 10000,
                "linger.ms": 5,
            }
        )
    except Exception as exc:  # noqa: BLE001 - 事件发布失败不能影响主流程
        logger.warning("Unable to initialize Kafka producer: %s", exc)
        return None


def _get_producer() -> Any:
    global _producer
    if not kafka_configured():
        return None
    if _producer is not None:
        return _producer
    with _producer_lock:
        if _producer is None:
            _producer = _build_producer()
    return _producer


def _on_delivery(error: Any, message: Any) -> None:
    if error is not None:
        logger.warning(
            "Kafka delivery failed (key=%s): %s",
            getattr(message, "key", lambda: None)(),
            error,
        )
    else:
        logger.debug(
            "Kafka delivered key=%s to %s[%s]@%s",
            message.key(),
            message.topic(),
            message.partition(),
            message.offset(),
        )


def publish_event(
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    key: str | int | None = None,
) -> bool:
    """发布一条领域事件；任何失败都只记录日志并返回 False。"""

    producer = _get_producer()
    if producer is None:
        return False

    envelope = {
        "event_id": uuid.uuid4().hex,
        "event_type": event_type,
        "version": EVENT_VERSION,
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "source": KAFKA_CLIENT_ID,
        "payload": payload or {},
    }

    try:
        producer.produce(
            KAFKA_EVENTS_TOPIC,
            key=str(key) if key is not None else None,
            value=json.dumps(envelope, ensure_ascii=False, separators=(",", ":")),
            on_delivery=_on_delivery,
        )
        producer.poll(0)
        return True
    except BufferError:
        logger.warning("Kafka producer queue is full; dropped event %s", event_type)
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("Unable to publish Kafka event %s: %s", event_type, exc)
        return False


def kafka_available(*, force: bool = False) -> bool:
    """读取 broker 元数据判断连通性；结果缓存 10 秒，避免状态接口拖慢请求。"""

    global _health_checked_at, _health_ok
    producer = _get_producer()
    if producer is None:
        return False

    now = time.monotonic()
    if not force and now - _health_checked_at < _HEALTH_CACHE_SECONDS:
        return _health_ok
    try:
        _health_ok = bool(producer.list_topics(timeout=1.0).brokers)
    except Exception:  # noqa: BLE001
        _health_ok = False
    _health_checked_at = now
    return _health_ok


def close_producer() -> None:
    """应用退出时尽力把缓冲中的事件刷出去。"""

    global _producer
    producer = _producer
    _producer = None
    if producer is not None:
        try:
            producer.flush(5)
        except Exception:  # noqa: BLE001
            pass
