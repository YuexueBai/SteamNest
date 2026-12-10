"""Kafka 事件消费者。

消费 ``KAFKA_EVENTS_TOPIC``，把事件写入 Redis（计数 / 最近事件），用于
``/system/status`` 与 ``/admin/events`` 的可观测性；无法解析或处理失败的消息
转发到 ``KAFKA_DLQ_TOPIC``，避免阻塞后续事件。

启动方式（容器内与 backend 使用同一镜像）::

    python -m app.cli.worker

退出码：未配置 Kafka 或缺少 confluent-kafka 时返回 2，正常收到 SIGTERM 返回 0。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Any

from app.infra import avatar_store
from app.domains.awards import orders as award_orders
from app.infra import redis_store as cache
from app.infra import events
from app.core.config import (
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_CONSUMER_GROUP,
    KAFKA_DLQ_TOPIC,
    KAFKA_EVENTS_TOPIC,
    STEAM_AWARD_DELIVERY_WORKERS,
)
from app.framework.http_client import http_gateway

logger = logging.getLogger("steamnest.worker")

_stop = threading.Event()
_executor_lock = threading.Lock()
_delivery_pool: ThreadPoolExecutor | None = None


def _get_delivery_pool() -> ThreadPoolExecutor:
    global _delivery_pool
    with _executor_lock:
        if _delivery_pool is None:
            _delivery_pool = ThreadPoolExecutor(
                max_workers=max(1, STEAM_AWARD_DELIVERY_WORKERS),
                thread_name_prefix="kafka-award-deliver",
            )
        return _delivery_pool


def _shutdown_delivery_pool(*, wait: bool = True) -> None:
    global _delivery_pool
    with _executor_lock:
        pool = _delivery_pool
        _delivery_pool = None
    if pool is not None:
        pool.shutdown(wait=wait, cancel_futures=False)


def _dispatch_event_action(event_type: str, payload: dict[str, Any]) -> None:
    """按事件类型触发异步履约动作（在有界线程池内执行，避免阻塞 Kafka 消费心跳）。"""

    if event_type == events.AWARD_ORDER_DELIVERY_REQUESTED:
        raw_order_id = payload.get("order_id")
        if raw_order_id is None:
            raise ValueError("award_order.delivery_requested requires payload.order_id")
        order_id = int(raw_order_id)
        _get_delivery_pool().submit(award_orders.deliver_order_by_id, order_id)
        logger.info("dispatched async award delivery for order_id=%s", order_id)


def _handle_message(raw: str | bytes) -> str:
    """处理单条事件；返回 ok / duplicate。解析失败会抛异常并进入 DLQ。"""

    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8")

    envelope = json.loads(raw)
    if not isinstance(envelope, dict):
        raise ValueError("event envelope must be a JSON object")

    event_id = str(envelope.get("event_id") or "").strip()
    event_type = str(envelope.get("event_type") or "").strip()
    if not event_id or not event_type:
        raise ValueError("event envelope requires event_id and event_type")

    if not cache.claim_event(event_id):
        return "duplicate"

    cache.record_event(event_type, envelope)
    payload = envelope.get("payload")
    if isinstance(payload, dict):
        _dispatch_event_action(event_type, payload)

    logger.info(
        "consumed event_id=%s event_type=%s payload_keys=%s",
        event_id,
        event_type,
        sorted((payload or {}).keys()) if isinstance(payload, dict) else [],
    )
    return "ok"


def _send_to_dlq(producer: Any, message: Any, error: Exception) -> None:
    value = message.value()
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", errors="replace")
    key = message.key()
    if isinstance(key, (bytes, bytearray)):
        key = key.decode("utf-8", errors="replace")

    payload = {
        "error": f"{type(error).__name__}: {error}"[:1000],
        "failed_at": datetime.now(timezone.utc).isoformat(),
        "source_topic": message.topic(),
        "source_partition": message.partition(),
        "source_offset": message.offset(),
        "key": key,
        "value": (value or "")[:10000],
    }
    try:
        producer.produce(
            KAFKA_DLQ_TOPIC,
            value=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        )
        producer.poll(0)
    except Exception:  # noqa: BLE001 - DLQ 失败只记录日志
        logger.exception("Unable to publish failed event to DLQ")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if not KAFKA_BOOTSTRAP_SERVERS:
        logger.error("KAFKA_BOOTSTRAP_SERVERS is empty; worker exits")
        return 2

    try:
        from confluent_kafka import Consumer, KafkaError, Producer
    except ImportError:
        logger.error("confluent-kafka is not installed; worker exits")
        return 2

    consumer = Consumer(
        {
            "bootstrap.servers": KAFKA_BOOTSTRAP_SERVERS,
            "group.id": KAFKA_CONSUMER_GROUP,
            "client.id": f"{KAFKA_CONSUMER_GROUP}-consumer",
            "auto.offset.reset": "earliest",
            "enable.auto.commit": False,
            "session.timeout.ms": 30000,
        }
    )
    dlq_producer = Producer(
        {
            "bootstrap.servers": KAFKA_BOOTSTRAP_SERVERS,
            "client.id": f"{KAFKA_CONSUMER_GROUP}-dlq",
            "message.timeout.ms": 5000,
        }
    )
    consumer.subscribe([KAFKA_EVENTS_TOPIC])
    logger.info(
        "worker started: topic=%s group=%s dlq=%s",
        KAFKA_EVENTS_TOPIC,
        KAFKA_CONSUMER_GROUP,
        KAFKA_DLQ_TOPIC,
    )

    def _request_stop(signum: int, _frame: Any) -> None:
        logger.info("received signal %s, shutting down", signum)
        _stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)

    try:
        while not _stop.is_set():
            try:
                message = consumer.poll(1.0)
            except Exception as exc:  # noqa: BLE001 - broker 暂时不可用时重试
                logger.warning("Kafka poll failed: %s", exc)
                time.sleep(2)
                continue

            if message is None:
                continue

            if message.error():
                if message.error().code() == KafkaError._PARTITION_EOF:
                    continue
                logger.warning("Kafka consumer error: %s", message.error())
                time.sleep(1)
                continue

            try:
                _handle_message(message.value())
            except Exception as exc:  # noqa: BLE001 - 坏消息进 DLQ 后继续消费
                logger.exception("Failed to process event; sending to DLQ")
                _send_to_dlq(dlq_producer, message, exc)
            finally:
                try:
                    consumer.commit(message=message, asynchronous=False)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Kafka commit failed: %s", exc)
    finally:
        consumer.close()
        _shutdown_delivery_pool(wait=True)
        try:
            dlq_producer.flush(3)
        except Exception:  # noqa: BLE001
            pass
        events.close_producer()
        cache.close()
        avatar_store.shutdown()
        http_gateway.close()
        logger.info("worker stopped")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
