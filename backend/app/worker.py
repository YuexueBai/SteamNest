"""Kafka 事件消费者。

消费 ``KAFKA_EVENTS_TOPIC``，把事件写入 Redis（计数 / 最近事件），用于
``/system/status`` 与 ``/admin/events`` 的可观测性；无法解析或处理失败的消息
转发到 ``KAFKA_DLQ_TOPIC``，避免阻塞后续事件。

启动方式（容器内与 backend 使用同一镜像）::

    python -m app.worker

退出码：未配置 Kafka 或缺少 confluent-kafka 时返回 2，正常收到 SIGTERM 返回 0。
"""

from __future__ import annotations

import json
import logging
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Any

from app import cache
from app.config import (
    KAFKA_BOOTSTRAP_SERVERS,
    KAFKA_CONSUMER_GROUP,
    KAFKA_DLQ_TOPIC,
    KAFKA_EVENTS_TOPIC,
)

logger = logging.getLogger("steamnest.worker")

_stop = threading.Event()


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
    logger.info(
        "consumed event_id=%s event_type=%s payload_keys=%s",
        event_id,
        event_type,
        sorted((envelope.get("payload") or {}).keys()),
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
        try:
            dlq_producer.flush(3)
        except Exception:  # noqa: BLE001
            pass
        cache.close()
        logger.info("worker stopped")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
