"""vpk 下载（三级容错 + 原子校验 + 体积上限保护 + 绕过系统代理）。"""
from __future__ import annotations

import logging
import os
import re
import struct
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import requests

from config import Config

logger = logging.getLogger(__name__)


_path_locks: dict[str, threading.Lock] = {}
_path_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    key = str(path)
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _path_locks[key] = lock
        return lock


VPK_MAGIC_V1 = b"\x34\x12\xaa\x55"
VPK_MAGIC_V2 = b"\x35\x12\xaa\x55"
MIN_VPK_BYTES = 1024  # 允许合法小体积导航/补丁/脚本依赖 VPK（原 1MB 会误杀）
MAX_FILENAME_UTF8_BYTES = 180


def _truncate_utf8(s: str, max_bytes: int) -> str:
    encoded = s.encode("utf-8")
    if len(encoded) <= max_bytes:
        return s
    return encoded[:max_bytes].decode("utf-8", errors="ignore").rstrip(". _-")


def sanitize_filename(
    title: str, workshop_id: str = "", *, prefix_id: bool = False
) -> str:
    """净化文件名并防超长；默认只用地图标题作文件名。

    - 默认生成 `{title}.vpk`，与工坊标题一致，不带数字 ID 前缀
    - `prefix_id=True` 仅用于兼容查找旧版 `{workshop_id}_{title}.vpk` 文件
    - 按 UTF-8 字节截断，避免 Linux ext4 255 字节文件名上限报错
    """
    raw = (title or "").strip()
    if raw:
        name = raw.replace(".", "_")
        for ch in '<>:"/\\|?*\r\n\t':
            name = name.replace(ch, " ")
        name = re.sub(r"\s+", " ", name).strip(". ")
    else:
        name = ""

    wid = str(workshop_id or "").strip()
    if prefix_id and wid:
        prefix = f"{wid}_"
        stem = prefix + _truncate_utf8(name or "map", MAX_FILENAME_UTF8_BYTES - len(prefix))
    else:
        stem = _truncate_utf8(name or "unknown", MAX_FILENAME_UTF8_BYTES)
    return (stem or "unknown") + ".vpk"


def validate_vpk(file_path: Path) -> tuple[bool, str]:
    """VPK 文件基础校验（大小 + 魔数 + header 版本/目录大小合理性）。"""
    try:
        size = file_path.stat().st_size
    except OSError:
        return False, "文件不存在"
    if size < MIN_VPK_BYTES:
        return False, f"文件过小 ({size} B)，疑似非真实 vpk"
    try:
        with open(file_path, "rb") as f:
            header = f.read(12)
    except OSError as e:
        return False, f"读取失败: {e}"
    if len(header) < 12:
        return False, "文件头不完整"
    magic = header[:4]
    if magic not in (VPK_MAGIC_V1, VPK_MAGIC_V2):
        return False, f"VPK 魔数不匹配: {magic.hex()}"
    version, tree_size = struct.unpack("<II", header[4:12])
    if version not in (1, 2):
        return False, f"VPK 版本号异常: {version}"
    if tree_size == 0 or tree_size > size:
        return False, f"VPK 目录区长度异常: tree_size={tree_size}, file_size={size}"
    return True, "ok"


class DownloadLimitExceeded(RuntimeError):
    """下载体积超过服务器安全上限。"""


class Downloader:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.timeout = cfg.download_timeout_seconds
        self.max_retries = cfg.download_max_retries
        self.max_download_mb = cfg.max_download_mb

    def _make_session(self) -> requests.Session:
        # 显式关闭 trust_env，保证大文件下载不吃系统 HTTP_PROXY/HTTPS_PROXY
        sess = requests.Session()
        sess.trust_env = False
        return sess

    def download(
        self,
        url: str,
        save_path: Path,
        referer: str = "https://zhrradiant.com/tools/l4d2-workshop",
        progress_cb: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> dict:
        """三级容错下载，带 per-path 锁。"""
        with _lock_for(save_path):
            return self._download_locked(url, save_path, referer, progress_cb)

    def _download_locked(
        self,
        url: str,
        save_path: Path,
        referer: str = "https://zhrradiant.com/tools/l4d2-workshop",
        progress_cb: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> dict:
        attempts: list[dict] = []
        save_path.parent.mkdir(parents=True, exist_ok=True)

        proxies = list(self.cfg.download_proxies)
        for proxy_base in proxies:
            attempt_info = {"line": f"proxy:{proxy_base}", "ok": False}
            try:
                proxy_url = f"{proxy_base}?url={quote(url, safe='')}"
                ok, msg, size = self._download_one(
                    proxy_url, save_path, referer=referer, progress_cb=progress_cb
                )
                attempt_info.update({"ok": ok, "msg": msg, "size_mb": round(size, 2)})
                if ok:
                    attempts.append(attempt_info)
                    return self._success(save_path, size, attempt_info["line"], attempts)
            except DownloadLimitExceeded as e:
                attempt_info["msg"] = str(e)
                attempts.append(attempt_info)
                return self._failure(attempts)
            except Exception as e:
                attempt_info["msg"] = str(e)
            attempts.append(attempt_info)

        for attempt in range(self.max_retries):
            attempt_info = {
                "line": f"direct:retry{attempt + 1}",
                "ok": False,
            }
            try:
                ok, msg, size = self._download_one(
                    url, save_path, progress_cb=progress_cb
                )
                attempt_info.update({"ok": ok, "msg": msg, "size_mb": round(size, 2)})
                if ok:
                    attempts.append(attempt_info)
                    return self._success(
                        save_path, size, attempt_info["line"], attempts
                    )
            except DownloadLimitExceeded as e:
                attempt_info["msg"] = str(e)
                attempts.append(attempt_info)
                return self._failure(attempts)
            except Exception as e:
                attempt_info["msg"] = str(e)
            attempts.append(attempt_info)
            if attempt + 1 < self.max_retries:
                time.sleep((attempt + 1) * 2)

        return self._failure(attempts)

    def _download_one(
        self,
        url: str,
        save_path: Path,
        referer: Optional[str] = None,
        progress_cb: Optional[Callable[[int, Optional[int]], None]] = None,
    ) -> tuple[bool, str, float]:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36"
            ),
        }
        if referer:
            headers["Referer"] = referer

        max_bytes = (
            self.max_download_mb * 1024 * 1024 if self.max_download_mb > 0 else 0
        )
        tmp = save_path.with_suffix(save_path.suffix + ".tmp")
        sess = self._make_session()
        try:
            with sess.get(
                url, headers=headers, stream=True, timeout=self.timeout
            ) as r:
                r.raise_for_status()
                content_len_hdr = r.headers.get("Content-Length")
                expected_bytes = (
                    int(content_len_hdr)
                    if content_len_hdr and content_len_hdr.isdigit()
                    else None
                )
                if max_bytes and expected_bytes and expected_bytes > max_bytes:
                    raise DownloadLimitExceeded(
                        f"文件体积 {expected_bytes / 1024 / 1024:.1f}MB 超过上限 {self.max_download_mb}MB"
                    )

                total = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(chunk_size=64 * 1024):
                        if chunk:
                            total += len(chunk)
                            if max_bytes and total > max_bytes:
                                raise DownloadLimitExceeded(
                                    f"下载超过上限 {self.max_download_mb}MB，已中止"
                                )
                            f.write(chunk)
                            if progress_cb:
                                progress_cb(total, expected_bytes)

            # 先校验 tmp，通过后再原子替换，避免损坏文件短暂出现在 workshop_dir
            ok, msg = validate_vpk(tmp)
            if not ok:
                return False, f"validation failed: {msg}", total / 1024 / 1024

            os.replace(tmp, save_path)
            return True, "ok", total / 1024 / 1024
        finally:
            sess.close()
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def _success(
        self, path: Path, size_mb: float, line: str, attempts: list
    ) -> dict:
        return {
            "success": True,
            "saved_path": str(path),
            "size_mb": round(size_mb, 2),
            "line_used": line,
            "attempts": attempts,
        }

    def _failure(self, attempts: list) -> dict:
        return {
            "success": False,
            "saved_path": None,
            "size_mb": 0,
            "line_used": None,
            "attempts": attempts,
        }
