"""filter.json 状态库读写 + eligibility 判断。

核心保障：
1. 黑名单优先级永远高于去重名单（不可被 dedup_active/expired 或 force=True 绕过）
2. 读写全程加锁，且基于文件 mtime_ns 自动热重载，不会覆盖人工编辑
3. 黑名单子串匹配防空串与短标题误杀
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional


# 黑名单子串匹配最短长度门槛（防止短条目误杀无关地图）
BLACKLIST_SUBSTRING_MIN_LEN = 4


def _sanitize_title(s: str) -> str:
    if not s:
        return ""
    s = s.lower().strip()
    s = re.sub(r"\s+", " ", s)
    s = re.sub(r"[（）\(\)\[\]\【\】.,;:'\"!?\\/_\-]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _matches_blacklist(
    entry: str,
    title_clean: str,
    wid_str: str,
) -> bool:
    raw = str(entry or "").strip()
    if not raw:
        return False
    # 允许直接在 blacklist 中填纯数字 workshop_id
    if wid_str and raw.isdigit() and raw == wid_str:
        return True
    if not title_clean:
        return False
    bl_clean = _sanitize_title(raw)
    if not bl_clean:
        return False
    if bl_clean == title_clean:
        return True
    # 仅允许黑名单条目是目标标题的子串（如黑名单 "Death Town" 命中 "Death Town (fixed)"），
    # 不反向用 title_clean in bl_clean，避免短标题如 "Helm" 误命中 "Jade Helm - (backrooms)"
    if len(bl_clean) >= BLACKLIST_SUBSTRING_MIN_LEN and bl_clean in title_clean:
        return True
    return False


class FilterStore:
    def __init__(self, filter_path: str, dedup_days: int = 75):
        if not filter_path or not str(filter_path).strip():
            raise ValueError("filter_json_path 不能为空")
        self.path = Path(filter_path)
        self.dedup_days = dedup_days
        self._lock = threading.RLock()
        self._cache: Optional[dict] = None
        self._mtime_ns: Optional[int] = None

    def _file_mtime_ns(self) -> Optional[int]:
        try:
            if self.path.is_file():
                return self.path.stat().st_mtime_ns
        except OSError:
            pass
        return None

    def _load_locked(self) -> dict:
        disk_mtime = self._file_mtime_ns()
        if self._cache is not None and disk_mtime == self._mtime_ns:
            return self._cache
        if disk_mtime is None:
            if self._cache is None:
                self._cache = {
                    "updated_at": datetime.now().isoformat(timespec="seconds"),
                    "blacklist": [],
                    "dedup_75days": [],
                }
            self._mtime_ns = None
            return self._cache
        self._cache = json.loads(self.path.read_text(encoding="utf-8"))
        self._mtime_ns = disk_mtime
        return self._cache

    def _flush_locked(self) -> None:
        assert self._cache is not None
        self._cache["updated_at"] = datetime.now().isoformat(
            timespec="seconds"
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._cache, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)
        self._mtime_ns = self._file_mtime_ns()

    def check_eligibility(
        self,
        workshop_id: Optional[str] = None,
        title: Optional[str] = None,
    ) -> dict:
        """检查单张图是否可下载。零网络调用；黑名单永远优先于去重名单。"""
        with self._lock:
            data = self._load_locked()
            blacklist = list(data.get("blacklist") or [])
            dedup = list(data.get("dedup_75days") or [])

        wid_str = str(workshop_id).strip() if workshop_id else ""
        title_clean = _sanitize_title(title or "")

        # 1. 黑名单最高优先级：即使该图已在 dedup 中，拉黑后也绝不可绕过
        if wid_str or title_clean:
            for bl in blacklist:
                if _matches_blacklist(bl, title_clean, wid_str):
                    return {
                        "state": "blacklisted",
                        "days_remaining": None,
                        "source": f"blacklist: {bl}",
                    }

        # 2. 按 workshop_id 查去重名单
        if wid_str:
            for entry in dedup:
                if str(entry.get("workshop_id") or "").strip() == wid_str:
                    # 顺带用去重记录里的标题复核一次黑名单（覆盖仅传 workshop_id 场景）
                    rec_title_clean = _sanitize_title(entry.get("map", ""))
                    if rec_title_clean:
                        for bl in blacklist:
                            if _matches_blacklist(bl, rec_title_clean, wid_str):
                                return {
                                    "state": "blacklisted",
                                    "days_remaining": None,
                                    "source": f"blacklist: {bl}",
                                }
                    return self._entry_to_result(entry)

        # 3. 按标题查去重名单
        if title_clean:
            for entry in dedup:
                if _sanitize_title(entry.get("map", "")) == title_clean:
                    return self._entry_to_result(entry)

        return {
            "state": "allowed",
            "days_remaining": None,
            "source": None,
        }

    def _entry_to_result(self, entry: dict) -> dict:
        status = entry.get("status", "active")
        if status == "expired":
            return {
                "state": "dedup_expired",
                "days_remaining": 0,
                "source": entry.get("source", ""),
            }
        expires = entry.get("expires")
        days_remaining = None
        if expires:
            try:
                exp_date = datetime.fromisoformat(expires)
                now = datetime.now()
                if exp_date <= now:
                    return {
                        "state": "dedup_expired",
                        "days_remaining": 0,
                        "source": entry.get("source", ""),
                    }
                days_remaining = max(0, (exp_date - now).days)
            except (ValueError, TypeError):
                pass
        return {
            "state": "dedup_active",
            "days_remaining": days_remaining,
            "source": entry.get("source", ""),
        }

    def add_downloaded(
        self,
        title: str,
        workshop_id: str,
        source: str = "downloaded",
    ) -> dict:
        """添加到 dedup 名单（已存在则更新）。"""
        with self._lock:
            data = self._load_locked()
            dedup = data.setdefault("dedup_75days", [])
            now = datetime.now()
            expires = now + timedelta(days=self.dedup_days)
            wid_str = str(workshop_id).strip() if workshop_id else ""
            title_clean = _sanitize_title(title)

            for entry in dedup:
                existing_title = _sanitize_title(entry.get("map", ""))
                existing_wid = str(entry.get("workshop_id") or "").strip()
                if (wid_str and existing_wid == wid_str) or (
                    title_clean and existing_title == title_clean
                ):
                    entry["map"] = title
                    if wid_str:
                        entry["workshop_id"] = wid_str
                    entry["added"] = now.date().isoformat()
                    entry["expires"] = expires.date().isoformat()
                    entry["status"] = "active"
                    entry["source"] = source
                    self._flush_locked()
                    return dict(entry)

            new_entry = {
                "map": title,
                "workshop_id": wid_str,
                "added": now.date().isoformat(),
                "expires": expires.date().isoformat(),
                "status": "active",
                "source": source,
            }
            dedup.append(new_entry)
            self._flush_locked()
            return dict(new_entry)

    def list_recent(
        self,
        limit: int = 10,
        source_filter: Optional[str] = None,
    ) -> list[dict]:
        with self._lock:
            data = self._load_locked()
            dedup = list(data.get("dedup_75days") or [])
        if source_filter:
            dedup = [e for e in dedup if e.get("source") == source_filter]
        dedup.sort(
            key=lambda e: e.get("added", ""),
            reverse=True,
        )
        return dedup[:limit]

    def list_blacklist(self) -> list[str]:
        with self._lock:
            data = self._load_locked()
            return list(data.get("blacklist") or [])

    def add_blacklist(self, target: str) -> bool:
        """添加黑名单条目（支持标题或 workshop_id），返回是否新增。"""
        val = (target or "").strip()
        if not val:
            return False
        with self._lock:
            data = self._load_locked()
            bl = data.setdefault("blacklist", [])
            if val not in bl:
                bl.append(val)
                self._flush_locked()
                return True
            return False

    def remove_blacklist(self, target: str) -> bool:
        """移除黑名单条目（精确或归一化匹配），返回是否移除成功。"""
        val = (target or "").strip()
        if not val:
            return False
        val_clean = _sanitize_title(val)
        with self._lock:
            data = self._load_locked()
            bl = data.setdefault("blacklist", [])
            before = len(bl)
            bl[:] = [
                item
                for item in bl
                if item != val and _sanitize_title(item) != val_clean
            ]
            if len(bl) != before:
                self._flush_locked()
                return True
            return False
