"""echocn 人工策展名单缓存（启动非阻塞加载 + 每日刷新）。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
from datetime import datetime
from difflib import SequenceMatcher
from typing import Optional

import requests
from bs4 import BeautifulSoup, Comment

from config import Config
from core.campaign_judge import parse_size_mb

logger = logging.getLogger(__name__)

try:
    import zhconv

    def _norm_text(s: str) -> str:
        return zhconv.convert((s or "").lower(), "zh-cn").strip()
except ImportError:
    def _norm_text(s: str) -> str:
        return (s or "").lower().strip()


FUZZY_SCORE_MIN = 0.6
WORKSHOP_ID_RE = re.compile(r"[?&]id=(\d+)")


def _field_similarity(kw: str, field_text: str) -> float:
    """计算关键词与字段相似度，防极短字段靠 `field in kw` 拿到 1.0 满分。"""
    if not kw or not field_text:
        return 0.0
    if kw == field_text:
        return 1.0
    if kw in field_text:
        # 关键词是字段的子串：根据覆盖度微调，但保持高分（>= 0.85）
        ratio = len(kw) / len(field_text)
        return round(0.85 + 0.15 * min(1.0, ratio), 3)
    if field_text in kw and len(field_text) >= 4 and (len(field_text) / len(kw)) >= 0.5:
        ratio = len(field_text) / len(kw)
        return round(0.85 + 0.15 * min(1.0, ratio), 3)
    return round(SequenceMatcher(None, kw, field_text).ratio(), 3)


class CuratedEntry:
    __slots__ = (
        "title_zh", "title_original", "version", "workshop_id",
        "link_type", "link_url", "uploaded_at", "uploader",
        "file_size_human", "file_size_mb", "tags", "chapters",
    )

    def __init__(self, **kwargs):
        for k in self.__slots__:
            if k in ("tags", "chapters"):
                setattr(self, k, list(kwargs.get(k) or []))
            elif k == "file_size_mb":
                val = kwargs.get(k)
                if val is None and kwargs.get("file_size_human"):
                    val = parse_size_mb(str(kwargs.get("file_size_human")))
                setattr(self, k, val)
            else:
                setattr(self, k, kwargs.get(k, ""))

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in self.__slots__}


class CuratedStore:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._lock = threading.RLock()
        self._entries: list[CuratedEntry] = []
        self._meta: dict = {"last_fetch": "", "sha256": "", "total": 0}
        self._stop_event = threading.Event()
        self._refresh_thread: Optional[threading.Thread] = None

    def start(self, force_refresh: bool = False, blocking: bool = False) -> None:
        """启动加载。默认非阻塞，避免首次拉取卡死插件初始化或 MCP 握手。"""
        loaded = self._load_cache()
        if loaded and not force_refresh:
            self._schedule_refresh()
            return
        if blocking:
            self.refresh_blocking()
            self._schedule_refresh()
            return

        def _initial_fetch() -> None:
            try:
                self.refresh_blocking()
            except Exception as e:
                logger.warning(f"initial curated refresh failed: {e}")

        threading.Thread(
            target=_initial_fetch, name="curated-init", daemon=True
        ).start()
        self._schedule_refresh()

    def stop(self) -> None:
        self._stop_event.set()

    def _load_cache(self) -> bool:
        cache_path = self.cfg.curated_cache_path()
        meta_path = self.cfg.curated_meta_path()
        if not cache_path.is_file() or not meta_path.is_file():
            return False
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            entries = [
                CuratedEntry(**e)
                for e in json.loads(cache_path.read_text(encoding="utf-8"))
            ]
            with self._lock:
                self._entries = entries
                self._meta = meta
            last = meta.get("last_fetch", "")
            if last:
                last_dt = datetime.fromisoformat(last)
                age_hours = (datetime.now() - last_dt).total_seconds() / 3600
                if age_hours > self.cfg.curated_refresh_interval_hours * 2:
                    logger.info(
                        f"Curated cache stale ({age_hours:.1f}h), loaded old cache and will refresh"
                    )
                    return False
            logger.info(f"Curated cache loaded: {len(entries)} entries")
            return True
        except Exception as e:
            logger.warning(f"Curated cache load failed: {e}")
            return False

    def refresh_blocking(self) -> dict:
        try:
            html = self._fetch_html()
            entries = self._parse_html(html)
            serialized = [e.to_dict() for e in entries]
            sha = hashlib.sha256(
                json.dumps(
                    serialized, ensure_ascii=False, sort_keys=True
                ).encode("utf-8")
            ).hexdigest()
            meta = {
                "last_fetch": datetime.now().isoformat(timespec="seconds"),
                "sha256": sha,
                "total": len(entries),
            }
            with self._lock:
                self._entries = entries
                self._meta = meta
                self._save_cache_locked(serialized, meta)
            logger.info(
                f"Curated list refreshed: {len(entries)} entries, sha={sha[:8]}"
            )
            return dict(meta)
        except Exception as e:
            logger.error(f"Curated refresh failed: {e}")
            with self._lock:
                return {
                    "last_fetch": self._meta.get("last_fetch", ""),
                    "sha256": self._meta.get("sha256", ""),
                    "total": len(self._entries),
                    "error": str(e),
                }

    def _fetch_html(self) -> str:
        session = requests.Session()
        if self.cfg.proxies:
            session.proxies.update(self.cfg.proxies)
        session.headers.update({"User-Agent": "Mozilla/5.0 l4d2-map/0.4"})
        r = session.get(
            self.cfg.echocn_url, timeout=self.cfg.request_timeout_seconds
        )
        r.raise_for_status()
        r.encoding = r.apparent_encoding or "utf-8"
        return r.text

    def _parse_html(self, html: str) -> list[CuratedEntry]:
        soup = BeautifulSoup(html, "lxml")
        rows = soup.select("table#mapTable tbody tr")
        entries: list[CuratedEntry] = []
        for row in rows:
            try:
                entry = self._parse_row(row)
                if entry:
                    entries.append(entry)
            except Exception as e:
                logger.debug(f"row parse skip: {e}")
        return entries

    def _parse_row(self, row) -> Optional[CuratedEntry]:
        cells = row.find_all("td")
        if len(cells) < 7:
            return None

        title_zh = cells[1].get_text(strip=True) if len(cells) > 1 else ""
        title_original = cells[2].get_text(strip=True) if len(cells) > 2 else ""
        version = cells[3].get_text(strip=True) if len(cells) > 3 else ""

        link = ""
        link_type = "none"
        if len(cells) > 4:
            anchor = cells[4].find("a")
            if anchor:
                link = anchor.get("href", "")
                if "steamcommunity.com" in link:
                    link_type = "steam"
                elif "gamemaps.com" in link:
                    link_type = "gamemaps"
                else:
                    link_type = "other"

        workshop_id = ""
        if link_type == "steam":
            m = WORKSHOP_ID_RE.search(link)
            if m:
                workshop_id = m.group(1)

        uploaded_at = cells[5].get_text(strip=True) if len(cells) > 5 else ""
        uploader = cells[6].get_text(strip=True) if len(cells) > 6 else ""

        # 精确读取 HTML Comment 中的文件大小，不再误抓正文文本
        file_size_human = ""
        for comment in row.find_all(string=lambda t: isinstance(t, Comment)):
            txt = str(comment).strip()
            m = re.search(r"(\d+(?:\.\d+)?\s*(?:Mb|Gb|Kb))", txt, re.IGNORECASE)
            if m:
                file_size_human = m.group(1)
                break

        tags: list[str] = []
        tag_idx = 7
        if len(cells) > tag_idx:
            for tag_span in cells[tag_idx].select("span.tag"):
                cls = " ".join(tag_span.get("class", []))
                m = re.search(r"tag-(\S+)", cls)
                if m:
                    tags.append(m.group(1))

        chapters: list[str] = []
        chapter_idx = 8
        if len(cells) > chapter_idx:
            chapter_container = cells[chapter_idx].find(
                class_="chapter-full"
            ) or cells[chapter_idx].find(class_="search-data")
            if chapter_container:
                for li in chapter_container.find_all("li"):
                    chapters.append(li.get_text(strip=True))

        return CuratedEntry(
            title_zh=title_zh,
            title_original=title_original,
            version=version,
            link_type=link_type,
            link_url=link,
            workshop_id=workshop_id,
            uploaded_at=uploaded_at,
            uploader=uploader,
            file_size_human=file_size_human,
            file_size_mb=parse_size_mb(file_size_human),
            tags=tags,
            chapters=chapters,
        )

    def _save_cache_locked(self, serialized: list[dict], meta: dict) -> None:
        cache_path = self.cfg.curated_cache_path()
        meta_path = self.cfg.curated_meta_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        cache_tmp = cache_path.with_suffix(".tmp")
        cache_tmp.write_text(
            json.dumps(serialized, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(cache_tmp, cache_path)

        meta_tmp = meta_path.with_suffix(".tmp")
        meta_tmp.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(meta_tmp, meta_path)

    def _schedule_refresh(self) -> None:
        if self._refresh_thread and self._refresh_thread.is_alive():
            return
        interval = self.cfg.curated_refresh_interval_hours * 3600

        def _loop():
            while not self._stop_event.wait(interval):
                try:
                    self.refresh_blocking()
                except Exception as e:
                    logger.warning(f"scheduled refresh error: {e}")

        self._refresh_thread = threading.Thread(
            target=_loop, name="curated-refresh", daemon=True
        )
        self._refresh_thread.start()

    def fuzzy_search(
        self,
        keyword: str,
        limit: int = 20,
        tag: str = "",
    ) -> list[tuple["CuratedEntry", float]]:
        """模糊搜索，返回 [(entry, score)] 按相似度降序。先过滤 tag 再截断 limit。"""
        kw = _norm_text(keyword)
        if not kw:
            return []
        tag_l = (tag or "").lower().strip()
        with self._lock:
            entries = list(self._entries)

        def _fuzzy_score(e: CuratedEntry) -> float:
            title_fields = [
                _norm_text(e.title_zh),
                _norm_text(e.title_original),
            ]
            best = max(
                (_field_similarity(kw, f) for f in title_fields if f),
                default=0.0,
            )
            # 章节仅做精确包含匹配，避免短章节名误拉高无关地图分数
            if best < FUZZY_SCORE_MIN and len(kw) >= 4 and e.chapters:
                for ch in e.chapters:
                    ch_norm = _norm_text(ch)
                    if ch_norm and kw in ch_norm:
                        best = max(best, 0.75)
                        break
            return best

        scored: list[tuple[CuratedEntry, float]] = []
        for e in entries:
            if tag_l and not any(t.lower() == tag_l for t in e.tags):
                continue
            s = _fuzzy_score(e)
            if s >= FUZZY_SCORE_MIN:
                scored.append((e, s))
        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored[:limit]

    def query(
        self,
        keyword: str = "",
        tag: str = "",
        limit: int = 20,
    ) -> tuple[list[dict], str]:
        """查询策展名单。"""
        with self._lock:
            meta_fetch = self._meta.get("last_fetch", "")

        tag_l = (tag or "").lower().strip()
        if keyword:
            pairs = self.fuzzy_search(keyword, limit=limit, tag=tag_l)
            return ([e.to_dict() for e, _ in pairs], meta_fetch)

        with self._lock:
            filtered = [
                e
                for e in self._entries
                if (not tag_l) or any(t.lower() == tag_l for t in e.tags)
            ]
        filtered.sort(key=lambda e: e.uploaded_at or "", reverse=True)
        return ([e.to_dict() for e in filtered[:limit]], meta_fetch)

    def find_by_workshop_id(self, workshop_id: str) -> Optional[CuratedEntry]:
        if not workshop_id:
            return None
        wid = str(workshop_id).strip()
        with self._lock:
            for e in self._entries:
                if e.workshop_id == wid:
                    return e
        return None

    def find_by_title(self, title: str) -> Optional[CuratedEntry]:
        if not title:
            return None
        target = _norm_text(title)
        with self._lock:
            entries = list(self._entries)
        for e in entries:
            if (
                _norm_text(e.title_zh) == target
                or _norm_text(e.title_original) == target
            ):
                return e
        for e in entries:
            if (
                target in _norm_text(e.title_zh)
                or target in _norm_text(e.title_original)
            ):
                return e
        return None

    def stats(self) -> dict:
        with self._lock:
            return {
                "total": len(self._entries),
                "last_fetch": self._meta.get("last_fetch", ""),
                "sha256": self._meta.get("sha256", ""),
            }
