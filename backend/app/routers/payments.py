"""支付宝支付接入路由（``/payments/*``）。

HTTP 接入层只负责依赖注入、请求体读取与响应映射；支付编排位于
``app.domains.payments.checkout`` / ``app.domains.payments.callbacks``。
"""

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Request, status
from fastapi.responses import PlainTextResponse, RedirectResponse
from sqlalchemy.orm import Session

import app.domains.account.email_verification as email_verification
import app.domains.payments.callbacks as payment_callbacks
import app.domains.payments.checkout as payment_checkout
from app.core import config
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.models import User
from app.core.schemas import (
    AlipayCheckoutOut,
    AlipayCheckoutRequest,
    AlipaySyncOut,
    PaymentConfigOut,
)
from app.framework.contracts import AppError
from app.framework.metrics import metrics_registry

router = APIRouter(prefix="/payments", tags=["payments"])


async def _read_raw_request_body(request: Request) -> bytes:
    """流式读取并限制原始请求体大小，同时施加 IP 限流，防止匿名大包消耗内存/CPU。"""

    client_ip = email_verification.extract_client_ip(request) or "unknown"
    payment_checkout._enforce_rate_limit(
        f"notify:ip:{client_ip}", config.ALIPAY_NOTIFY_RATE_LIMIT_PER_MINUTE
    )

    max_bytes = int(config.ALIPAY_NOTIFY_MAX_BODY_BYTES)
    content_length = request.headers.get("content-length")
    if content_length and content_length.strip().isdigit():
        if int(content_length.strip()) > max_bytes:
            metrics_registry.record_payment_event("notify_payload_too_large")
            raise AppError(
                "Alipay notify payload exceeds maximum allowed size",
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                code="payload_too_large",
            )

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            metrics_registry.record_payment_event("notify_payload_too_large")
            raise AppError(
                "Alipay notify payload exceeds maximum allowed size",
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                code="payload_too_large",
            )
        chunks.append(chunk)
    return b"".join(chunks)


@router.get("/config", response_model=PaymentConfigOut)
def get_payment_config() -> PaymentConfigOut:
    """公开支付配置：告知前端支付模式、PC 展示模式、沙箱环境标记及最终交货开关状态。"""

    return payment_checkout.get_payment_config_out()


@router.post("/alipay/checkout", response_model=AlipayCheckoutOut)
def create_alipay_checkout(
    payload: AlipayCheckoutRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AlipayCheckoutOut:
    """为指定待支付订单发起支付宝官方收银台下单（电脑网站支付 / 手机网站支付）。"""

    return payment_checkout.create_alipay_checkout_out(
        payload, request, current_user, db
    )


@router.post(
    "/alipay/orders/{order_type}/{order_id}/sync",
    response_model=AlipaySyncOut,
)
def sync_alipay_order(
    order_type: Literal["game", "award"],
    order_id: int,
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AlipaySyncOut:
    """向支付宝主动查单；确认已支付后幂等落库并触发后台履约。"""

    return payment_callbacks.sync_alipay_order_status(
        order_type, order_id, background, current_user, db
    )


@router.get("/alipay/return")
def alipay_return(
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """支付宝同步回跳：RSA2 验签 + 主动查单复核 + 幂等确认付款 + 重定向回前端账号中心。"""

    return payment_callbacks.process_alipay_return(request, background, db)


@router.post("/alipay/notify", response_class=PlainTextResponse)
def alipay_notify(
    background: BackgroundTasks,
    raw_body: bytes = Depends(_read_raw_request_body),
    db: Session = Depends(get_db),
    content_type: str | None = Header(default=None, alias="Content-Type"),
) -> PlainTextResponse:
    """支付宝服务器异步通知：线程池内完成 RSA2 验签 + 核对商户/金额 + 原子入账，履约与晚到退款全异步。"""

    return payment_callbacks.process_alipay_notify(
        raw_body,
        content_type if isinstance(content_type, str) else None,
        background,
        db,
    )
