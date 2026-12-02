"""异步媒体本地化管线（内存镜像 + 防抖刷盘 + 后台去重下载）。

彻底移除业务主路径（如 build_offer / build_showcase）中的同步图片下载与高频磁盘读写：
- 启动/首次访问读盘一次建立内存镜像，所有读操作 O(1) 纯内存返回
- 写入仅更新内存并按防抖窗口原子 `os.replace` 合并刷盘
- 图片下载异步去重入队，请求主路径立即返回已有本地缓存或远端 URL
"""

from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Callable

from app.framework.http_client import HttpTransportError, http_gateway

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def detect_image_kind(buffer: bytes) -> tuple[str, str] | None:
    if buffer.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if buffer.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if buffer[:4] == b"RIFF" and buffer[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None


class AsyncMediaPipeline:
    """通用静态媒体缓存管线（支持多分类目录 + manifest.json 版本哈希）。"""

    def __init__(
        self,
        *,
        storage_dir: Path,
        public_base: str,
        kinds: tuple[str, ...],
        schema_version: int = 1,
        manifest_name: str = "manifest.json",
        max_bytes: int = 2 * 1024 * 1024,
        fetch_timeout: float = 10.0,
        flush_delay_seconds: float = 0.4,
        max_workers: int = 4,
    ) -> None:
        self.storage_dir = storage_dir
        self.public_base = public_base.rstrip("/") or "/avatars"
        self.kinds = kinds
        self.schema_version = schema_version
        self.manifest_name = manifest_name
        self.max_bytes = max_bytes
        self.fetch_timeout = fetch_timeout
        self.flush_delay_seconds = flush_delay_seconds

        self._lock = threading.RLock()
        self._storage_ready = False
        self._manifest: dict[str, Any] | None = None
        self._manifest_mtime_ns: int = -1
        self._dirty = False
        self._flush_timer: threading.Timer | None = None
        self._inflight: set[tuple[str, str, str]] = set()
        self._max_workers = max_workers
        self._pool: ThreadPoolExecutor | None = None
        atexit.register(self.shutdown)

    def _get_pool(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(
                    max_workers=self._max_workers, thread_name_prefix="media-dl"
                )
            return self._pool

    def _manifest_path(self) -> Path:
        return self.storage_dir / self.manifest_name

    def _version_of(self, entries: dict[str, Any]) -> str:
        payload = json.dumps(
            {kind: entries.get(kind, {}) for kind in self.kinds},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]

    def _empty_manifest(self) -> dict[str, Any]:
        base: dict[str, Any] = {kind: {} for kind in self.kinds}
        return {
            "schema": self.schema_version,
            "version": self._version_of(base),
            "generated_at": _now_iso(),
            **base,
        }

    def ensure_storage(self) -> Path:
        with self._lock:
            if self._storage_ready and self._manifest_path().exists():
                return self.storage_dir
            for kind in self.kinds:
                (self.storage_dir / kind).mkdir(parents=True, exist_ok=True)
            manifest_path = self._manifest_path()
            if not manifest_path.exists():
                empty = self._empty_manifest()
                self._write_disk_locked(empty)
                self._manifest = empty
            self._storage_ready = True
        return self.storage_dir

    def _load_manifest_locked(self) -> dict[str, Any]:
        self.ensure_storage()
        path = self._manifest_path()
        try:
            mtime_ns = path.stat().st_mtime_ns
        except OSError:
            mtime_ns = -1

        if self._manifest is not None and (
            self._dirty or mtime_ns == self._manifest_mtime_ns
        ):
            return self._manifest

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}

        manifest = self._empty_manifest()
        if isinstance(raw, dict):
            manifest["generated_at"] = str(
                raw.get("generated_at") or manifest["generated_at"]
            )
            for kind in self.kinds:
                entries = raw.get(kind)
                if isinstance(entries, dict):
                    manifest[kind] = {
                        str(item_id): entry
                        for item_id, entry in entries.items()
                        if isinstance(entry, dict)
                        and (entry.get("path") or entry.get("name"))
                    }
        manifest["version"] = self._version_of(manifest)
        self._manifest = manifest
        self._manifest_mtime_ns = mtime_ns
        return manifest

    def _write_disk_locked(self, manifest: dict[str, Any]) -> None:
        manifest["schema"] = self.schema_version
        manifest["version"] = self._version_of(manifest)
        manifest["generated_at"] = _now_iso()
        path = self._manifest_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, path)
        try:
            self._manifest_mtime_ns = path.stat().st_mtime_ns
        except OSError:
            self._manifest_mtime_ns = -1
        self._dirty = False

    def _schedule_flush_locked(self) -> None:
        self._dirty = True
        if self.flush_delay_seconds <= 0:
            if self._manifest is not None:
                self._write_disk_locked(self._manifest)
            return
        if self._flush_timer is not None and self._flush_timer.is_alive():
            return
        timer = threading.Timer(self.flush_delay_seconds, self.flush)
        timer.daemon = True
        self._flush_timer = timer
        timer.start()

    def flush(self) -> None:
        with self._lock:
            self._flush_timer = None
            if self._dirty and self._manifest is not None:
                try:
                    self._write_disk_locked(self._manifest)
                except OSError as exc:
                    logger.warning("Flushing media manifest failed: %s", exc)

    def read_manifest(self) -> dict[str, Any]:
        with self._lock:
            manifest = self._load_manifest_locked()
            return json.loads(json.dumps(manifest))

    def _public_url(self, relative_path: str) -> str:
        return f"{self.public_base}/{relative_path.lstrip('/')}"

    def _file_for(self, entry: dict[str, Any]) -> Path:
        return self.storage_dir / str(entry.get("path") or "")

    def cached_url(self, kind: str, item_id: str) -> str | None:
        with self._lock:
            manifest = self._load_manifest_locked()
            entry = manifest.get(kind, {}).get(str(item_id))
            if not entry or not entry.get("path"):
                return None
            rel = str(entry["path"])
        if not (self.storage_dir / rel).is_file():
            return None
        return self._public_url(rel)

    def cached_name(self, kind: str, item_id: str) -> str | None:
        with self._lock:
            manifest = self._load_manifest_locked()
            entry = manifest.get(kind, {}).get(str(item_id))
            if not entry:
                return None
            name = entry.get("name")
            return str(name) if name else None

    def save_name(self, kind: str, item_id: str, name: str | None) -> None:
        if kind not in self.kinds:
            raise ValueError(f"unsupported media kind: {kind}")
        key = str(item_id or "").strip()
        text = str(name or "").strip()
        if not key or not text:
            return
        with self._lock:
            manifest = self._load_manifest_locked()
            entry = manifest[kind].get(key)
            if entry is None:
                manifest[kind][key] = {
                    "name": text,
                    "path": "",
                    "updated_at": _now_iso(),
                }
            elif entry.get("name") != text:
                entry["name"] = text
                entry["updated_at"] = _now_iso()
            else:
                return
            self._schedule_flush_locked()

    def _download(self, url: str) -> tuple[bytes, str, str] | None:
        try:
            resp = http_gateway.request(
                "GET",
                url,
                headers={
                    "User-Agent": "SteamNestAvatarCache/1.0",
                    "Accept": "image/png,image/jpeg,image/webp,image/*;q=0.8",
                },
                timeout=self.fetch_timeout,
            )
        except HttpTransportError as exc:
            logger.info("Downloading media %s failed: %s", url, exc.message)
            return None

        buffer = resp.body
        if len(buffer) > self.max_bytes:
            logger.info("Media %s exceeds %s bytes, skipping", url, self.max_bytes)
            return None
        detected = detect_image_kind(buffer)
        if detected is None:
            logger.info("Media %s is not a supported image", url)
            return None
        content_type, ext = detected
        return buffer, content_type, ext

    def _prune_previous(self, kind: str, item_id: str, keep: set[str]) -> None:
        directory = self.storage_dir / kind
        try:
            files = sorted(
                (
                    item
                    for item in directory.iterdir()
                    if item.is_file() and item.name.startswith(f"{item_id}-")
                ),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return
        keep_names = {Path(name).name for name in keep}
        for item in files:
            if item.name in keep_names:
                continue
            try:
                item.unlink()
            except OSError:
                pass

    def save_sync(
        self,
        kind: str,
        item_id: str,
        source_url: str | None,
        name: str | None = None,
    ) -> str | None:
        if kind not in self.kinds:
            raise ValueError(f"unsupported media kind: {kind}")
        key = str(item_id or "").strip()
        if not source_url or not key:
            return None

        with self._lock:
            manifest = self._load_manifest_locked()
            entry = manifest[kind].get(key)
            if (
                entry
                and entry.get("source_url") == source_url
                and entry.get("path")
                and self._file_for(entry).is_file()
            ):
                if name and entry.get("name") != name:
                    entry["name"] = name
                    entry["updated_at"] = _now_iso()
                    self._schedule_flush_locked()
                return self._public_url(str(entry["path"]))

        downloaded = self._download(source_url)
        if downloaded is None:
            return self.cached_url(kind, key)

        buffer, content_type, extension = downloaded
        digest = hashlib.sha256(buffer).hexdigest()
        relative_path = f"{kind}/{key}-{digest[:8]}.{extension}"
        absolute = self.storage_dir / relative_path

        with self._lock:
            absolute.parent.mkdir(parents=True, exist_ok=True)
            if not absolute.is_file():
                tmp = absolute.with_name(
                    f"{absolute.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                )
                tmp.write_bytes(buffer)
                os.replace(tmp, absolute)

            manifest = self._load_manifest_locked()
            previous_path = manifest[kind].get(key, {}).get("path")
            manifest[kind][key] = {
                "name": name or manifest[kind].get(key, {}).get("name"),
                "path": relative_path,
                "sha256": digest,
                "bytes": len(buffer),
                "content_type": content_type,
                "source_url": source_url,
                "updated_at": _now_iso(),
            }
            self._schedule_flush_locked()

        keep = {relative_path}
        if previous_path:
            keep.add(str(previous_path))
        self._prune_previous(kind, key, keep)
        return self._public_url(relative_path)

    def localize_nonblocking(
        self,
        kind: str,
        item_id: str,
        source_url: str | None,
        name: str | None = None,
    ) -> str | None:
        """非阻塞本地化：命中直接返回本地 URL；未命中则异步入队下载并先返回现有本地/远端 URL。"""

        if kind not in self.kinds:
            raise ValueError(f"unsupported media kind: {kind}")
        key = str(item_id or "").strip()
        if not source_url or not key:
            return self.cached_url(kind, key) if key else None

        existing_url: str | None = None
        with self._lock:
            manifest = self._load_manifest_locked()
            entry = manifest[kind].get(key)
            if entry and entry.get("path") and self._file_for(entry).is_file():
                existing_url = self._public_url(str(entry["path"]))
                if entry.get("source_url") == source_url:
                    if name and entry.get("name") != name:
                        entry["name"] = name
                        entry["updated_at"] = _now_iso()
                        self._schedule_flush_locked()
                    return existing_url
            if name:
                if entry is None:
                    manifest[kind][key] = {
                        "name": name,
                        "path": "",
                        "updated_at": _now_iso(),
                    }
                    self._schedule_flush_locked()
                elif entry.get("name") != name:
                    entry["name"] = name
                    entry["updated_at"] = _now_iso()
                    self._schedule_flush_locked()

            flight_key = (kind, key, source_url)
            if flight_key not in self._inflight:
                self._inflight.add(flight_key)
                self._get_pool().submit(
                    self._run_async_download, flight_key, kind, key, source_url, name
                )

        return existing_url or source_url

    def _run_async_download(
        self,
        flight_key: tuple[str, str, str],
        kind: str,
        key: str,
        source_url: str,
        name: str | None,
    ) -> None:
        try:
            self.save_sync(kind, key, source_url, name)
        except Exception:  # noqa: BLE001 - 后台下载失败不影响主流程
            logger.exception("Async media download failed for %s/%s", kind, key)
        finally:
            with self._lock:
                self._inflight.discard(flight_key)

    def shutdown(self) -> None:
        self.flush()
        with self._lock:
            pool = self._pool
            self._pool = None
        if pool is not None:
            pool.shutdown(wait=False)
