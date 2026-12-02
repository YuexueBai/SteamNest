"""Steam 头像本地缓存（基于框架层 `AsyncMediaPipeline`）。

对外保留原有公开常量与函数签名，内部全部委托给内存镜像 + 防抖刷盘 + 异步下载管线：
- `cached_url` / `cached_name`：O(1) 纯内存读取，零磁盘 I/O
- `localize_url`：默认非阻塞，未命中时后台异步下载落盘，请求先返远端 URL
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from app.framework.media import AsyncMediaPipeline

KIND_USERS = "users"
KIND_PROVIDERS = "providers"
KINDS = (KIND_USERS, KIND_PROVIDERS)

SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"
MAX_BYTES = int(os.getenv("AVATAR_MAX_BYTES", str(2 * 1024 * 1024)))
FETCH_TIMEOUT_SECONDS = float(os.getenv("AVATAR_FETCH_TIMEOUT_SECONDS", "10"))
PUBLIC_BASE = os.getenv("AVATAR_PUBLIC_BASE", "/avatars").rstrip("/") or "/avatars"

AVATAR_STORAGE_DIR = Path(
    os.getenv("AVATAR_STORAGE_DIR")
    or (Path(__file__).resolve().parents[2] / "avatars")
).expanduser()

_pipeline = AsyncMediaPipeline(
    storage_dir=AVATAR_STORAGE_DIR,
    public_base=PUBLIC_BASE,
    kinds=KINDS,
    schema_version=SCHEMA_VERSION,
    manifest_name=MANIFEST_NAME,
    max_bytes=MAX_BYTES,
    fetch_timeout=FETCH_TIMEOUT_SECONDS,
)


def ensure_storage() -> Path:
    return _pipeline.ensure_storage()


def read_manifest() -> dict[str, Any]:
    return _pipeline.read_manifest()


def cached_url(kind: str, steam_id: str) -> str | None:
    return _pipeline.cached_url(kind, steam_id)


def cached_name(kind: str, steam_id: str) -> str | None:
    return _pipeline.cached_name(kind, steam_id)


def save_name(kind: str, steam_id: str, name: str | None) -> None:
    _pipeline.save_name(kind, steam_id, name)


def save_avatar(
    kind: str,
    steam_id: str,
    source_url: str | None,
    name: str | None = None,
) -> str | None:
    return _pipeline.save_sync(kind, steam_id, source_url, name)


def localize_url(
    kind: str,
    steam_id: str,
    source_url: str | None,
    name: str | None = None,
    *,
    blocking: bool = False,
) -> str | None:
    """把远端头像换成本地路径；默认非阻塞后台下载，不拖慢业务接口。"""

    if not source_url:
        return None
    if blocking:
        return _pipeline.save_sync(kind, steam_id, source_url, name) or source_url
    return _pipeline.localize_nonblocking(kind, steam_id, source_url, name)


def shutdown() -> None:
    _pipeline.shutdown()
