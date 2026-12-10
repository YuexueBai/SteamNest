"""统一契约、结构化错误与通用 FastAPI 依赖。

集中收敛：
- `UtcDatetime`：解决 SQLite 丢失时区问题，替代各 Schema 中重复的 `_assume_utc`
- `AppError`：支持结构化 `code` + `params`，同时向后兼容 `detail`
- `verify_payment_callback_secret`：所有订单支付回调共用的密钥校验依赖
"""

from __future__ import annotations

from datetime import datetime
import secrets
from typing import Annotated, Any

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator

from app.core.config import STEAM_PAYMENT_CALLBACK_SECRET
from app.core.security import ensure_utc


def _coerce_utc(value: object) -> object:
    if isinstance(value, datetime):
        return ensure_utc(value)
    return value


UtcDatetime = Annotated[datetime, BeforeValidator(_coerce_utc)]


class AppError(RuntimeError):
    """可直接转换为结构化 HTTP 错误的应用异常基类。"""

    def __init__(
        self,
        detail: str,
        status_code: int = 500,
        *,
        upstream_status: int | None = None,
        code: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code
        self.upstream_status = upstream_status
        self.code = code
        self.params = params


def register_exception_handlers(app: FastAPI) -> None:
    """为 AppError（含 SteamServiceError 子类）注册统一的 JSON 响应格式。"""

    @app.exception_handler(AppError)
    async def _handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        body: dict[str, Any] = {"detail": exc.detail}
        if exc.code:
            body["code"] = exc.code
        if exc.params:
            body["params"] = exc.params
        return JSONResponse(status_code=exc.status_code, content=body)


def verify_payment_callback_secret(
    x_payment_secret: str | None = Header(default=None, alias="X-Payment-Secret"),
) -> None:
    """所有外部支付回调接口共用的密钥校验依赖。"""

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
