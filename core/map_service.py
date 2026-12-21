"""L4D2 地图核心编排服务（框架无关，供 AstrBot 插件与 MCP 共享）。

核心特性：
- 两阶段安装：prepare_install（快速预检/判定/权限/体积风控）+ execute_install_plan（实际下载）
- 彻底修复黑名单绕过、score∈(-1,0)漏拦、简介链接乱下、双倍 curated 加分、KeyError、双写 filter 等 Bug
- 内置同机运维：已装地图查询、磁盘空间、删图/移入闲置目录、黑名单管理、按 mtime 懒同步闲置目录
- 内置去重异步任务管理器：同 workshop_id 防重下、有界历史防泄漏、支持完成回调
"""
from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Optional

from config import Config
from core.api_client import ApiClient
from core.campaign_judge import (
    MOD_TAGS,
    MOD_TITLE_PATTERNS,
    judge_campaign,
    parse_size_mb,
)
from core.curated_store import CuratedEntry, CuratedStore
from core.dead_store import DeadStore
from core.dependency_resolver import (
    _extract_description_links,
    find_series_parts as _resolve_series_parts,
    resolve_dependencies_union,
)
from core.downloader import Downloader, sanitize_filename
from core.filter_store import FilterStore

logger = logging.getLogger(__name__)

_STEAM_ID_RE = re.compile(r"[?&]id=(\d{6,})|\bid=(\d{6,})")
_RAW_ID_RE = re.compile(r"^\d{6,}$")
MAX_JOB_HISTORY = 50


def normalize_input(workshop_id: str = "", title: str = "") -> tuple[str, str]:
    """归一化用户输入：steam 链接/纯数字 → id；其余按标题处理。"""
    raw = (workshop_id or "").strip()
    if raw:
        m = _STEAM_ID_RE.search(raw)
        if m:
            wid = m.group(1) or m.group(2)
            return wid, (title or "").strip()
        if _RAW_ID_RE.match(raw):
            return raw, (title or "").strip()
    raw_title = (title or "").strip()
    if raw_title:
        m = _STEAM_ID_RE.search(raw_title)
        if m:
            wid = m.group(1) or m.group(2)
            return wid, ""
        if _RAW_ID_RE.match(raw_title):
            return raw_title, ""
    return "", (raw_title or raw).strip()


def title_match_ratio(query: str, title: str) -> float:
    """查询词与标题的相似度，防极短无关标题靠 `t in q` 拿到 1.0。"""
    q = (query or "").strip().lower()
    t = (title or "").strip().lower()
    if not q or not t:
        return 0.0
    if q == t:
        return 1.0
    if q in t:
        return round(0.85 + 0.15 * min(1.0, len(q) / len(t)), 3)
    if t in q and len(t) >= 4 and (len(t) / len(q)) >= 0.5:
        return round(0.85 + 0.15 * min(1.0, len(t) / len(q)), 3)
    return round(SequenceMatcher(None, q, t).ratio(), 3)


def confirm_dead(
    api: ApiClient,
    dead: DeadStore,
    workshop_id: str,
    mirror_detail: Optional[dict] = None,
) -> Optional[dict]:
    """死图检测：缓存命中直接返回；镜像站空壳时用 Steam 公开接口确认后标记。"""
    rec = dead.is_dead(workshop_id)
    if rec:
        return rec
    if mirror_detail is None:
        return None
    title = (mirror_detail.get("title") or "").strip()
    is_shell = (
        mirror_detail.get("is_fallback")
        or not title
        or title == "Unknown"
    )
    if not is_shell or not mirror_detail.get("id"):
        return None

    steam_client = getattr(api, "steam", None)
    if steam_client is not None and callable(getattr(steam_client, "get_file_details", None)):
        try:
            steam_item = steam_client.get_file_details(workshop_id)
        except Exception as e:
            logger.warning(f"dead confirm {workshop_id} failed: {e}")
            return None
        if steam_item:
            return None
        reason = "Steam 已删除或私密"
    else:
        reason = "镜像站 Unknown/is_fallback（物品不存在或已删除）"
    dead.mark_dead(workshop_id, reason)
    return {"detected_at": datetime.now().isoformat(timespec="seconds"), "reason": reason}


def _quick_filter_mod(item: dict) -> bool:
    raw_tags = item.get("tags") or []
    tag_names = {
        (t.get("tag") if isinstance(t, dict) else str(t))
        for t in raw_tags
        if t
    }
    if {"Models", "Textures"}.issubset(tag_names):
        return False
    if "Textures" in tag_names and "Co-op" not in tag_names:
        return False
    if "Scripts" in tag_names and "Co-op" not in tag_names:
        return False
    if len(tag_names & MOD_TAGS) >= 3:
        return False
    title_l = (item.get("title") or "").lower()
    for pattern in MOD_TITLE_PATTERNS:
        if re.search(pattern, title_l, re.IGNORECASE):
            return False
    return True


def _format_timestamp(ts: Any) -> str:
    if not ts:
        return ""
    if isinstance(ts, (int, float)) and ts > 0:
        try:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
        except Exception:
            return ""
    return str(ts)


class MapService:
    """L4D2 地图核心业务服务。"""

    def __init__(
        self,
        cfg: Config,
        *,
        api: Optional[ApiClient] = None,
        filter_store: Optional[FilterStore] = None,
        curated_store: Optional[CuratedStore] = None,
        downloader: Optional[Downloader] = None,
        dead_store: Optional[DeadStore] = None,
        start_curated: bool = True,
    ):
        self.cfg = cfg
        self.api = api or ApiClient(cfg)
        self.filter = filter_store or FilterStore(cfg.filter_json_path, cfg.dedup_days)
        self.curated = curated_store or CuratedStore(cfg)
        self.downloader = downloader or Downloader(cfg)
        self.dead = dead_store or DeadStore(cfg)

        self._idle_mtime_ns: Optional[int] = None
        self._jobs: dict[str, dict[str, Any]] = {}
        self._active_by_wid: dict[str, str] = {}
        self._jobs_lock = threading.Lock()
        self._job_executor = ThreadPoolExecutor(
            max_workers=cfg.max_concurrent_downloads,
            thread_name_prefix="l4d2-dl",
        )

        if start_curated:
            try:
                self.curated.start(blocking=False)
            except Exception as e:
                logger.warning(f"curated start failed (degraded mode): {e}")

    def shutdown(self) -> None:
        self.curated.stop()
        self._job_executor.shutdown(wait=False, cancel_futures=True)

    # ------------------------------------------------------------------ #
    # 闲置目录同步（带目录 mtime 懒触发）
    # ------------------------------------------------------------------ #

    def _maybe_sync_idle(self) -> None:
        if not self.cfg.idle_dir:
            return
        idle_path = Path(self.cfg.idle_dir)
        try:
            if not idle_path.is_dir():
                return
            mtime = idle_path.stat().st_mtime_ns
            if self._idle_mtime_ns == mtime:
                return
            self._idle_mtime_ns = mtime
            self.sync_idle_folder()
        except Exception as e:
            logger.debug(f"lazy idle sync skipped: {e}")

    def sync_idle_folder(self) -> dict[str, Any]:
        """扫描闲置目录，把未在 dedup/blacklist 的 .vpk 加入去重名单。"""
        if not self.cfg.idle_dir:
            return {
                "synced": 0,
                "skipped_duplicates": 0,
                "scanned_total": 0,
                "idle_dir": "",
                "error": "idle_dir not configured",
            }
        idle_path = Path(self.cfg.idle_dir)
        if not idle_path.is_dir():
            return {
                "synced": 0,
                "skipped_duplicates": 0,
                "scanned_total": 0,
                "idle_dir": self.cfg.idle_dir,
                "error": "idle_dir does not exist",
            }
        scanned = 0
        synced = 0
        skipped = 0
        for vpk_file in idle_path.glob("*.vpk"):
            scanned += 1
            stem = vpk_file.stem
            # 兼容 `{workshop_id}_{title}.vpk` 命名，提取 wid 与 title
            wid = ""
            title = stem
            m = re.match(r"^(\d{6,})_(.+)$", stem)
            if m:
                wid, title = m.group(1), m.group(2)
            existing = self.filter.check_eligibility(
                workshop_id=wid or None, title=title
            )
            if existing["state"] in ("dedup_active", "dedup_expired", "blacklisted"):
                skipped += 1
                continue
            self.filter.add_downloaded(title, wid, source="idle_folder")
            synced += 1
        try:
            self._idle_mtime_ns = idle_path.stat().st_mtime_ns
        except OSError:
            pass
        return {
            "synced": synced,
            "skipped_duplicates": skipped,
            "scanned_total": scanned,
            "idle_dir": self.cfg.idle_dir,
        }

    # ------------------------------------------------------------------ #
    # 资格预检 / 详情 / 系列识别
    # ------------------------------------------------------------------ #

    def check_eligibility(self, workshop_id: str = "", title: str = "") -> dict[str, Any]:
        """本地零网络资格检查（先懒同步闲置目录 → 查黑名单/死图/去重）。"""
        self._maybe_sync_idle()
        wid, title_clean = normalize_input(workshop_id, title)
        if not wid and not title_clean:
            return {"state": "not_found", "days_remaining": None, "source": "no_input"}

        # 死图先查（按 workshop_id），但黑名单优先于死图以便准确告知原因
        flt_res = self.filter.check_eligibility(
            workshop_id=wid or None, title=title_clean or None
        )
        if flt_res["state"] == "blacklisted":
            return flt_res
        if wid:
            dead_rec = self.dead.is_dead(wid)
            if dead_rec:
                return {
                    "state": "dead",
                    "days_remaining": None,
                    "source": (
                        f"dead_map: {dead_rec.get('reason', '')} "
                        f"(检测于 {dead_rec.get('detected_at', '')})"
                    ),
                }
        return flt_res

    def get_map_detail(
        self,
        target: str,
        include_description: bool = False,
    ) -> dict[str, Any]:
        """查询单图完整详情 + phase2 判定 + 章节 + 系列信息。"""
        wid, _ = normalize_input(target, "")
        if not wid:
            return {"error": "invalid_workshop_id", "id": target}

        self._maybe_sync_idle()
        dead_rec = self.dead.is_dead(wid)

        try:
            detail = self.api.get_detail_with_fallback(wid)
        except Exception as e:
            return {"error": f"detail fetch failed: {e}", "id": wid}

        if not detail:
            if not dead_rec:
                try:
                    m_detail = self.api.mirror.detail(wid)
                except Exception:
                    m_detail = None
                dead_rec = confirm_dead(self.api, self.dead, wid, m_detail)
            if dead_rec:
                return {
                    "id": wid,
                    "dead": True,
                    "dead_reason": dead_rec.get("reason", ""),
                    "eligibility": "dead",
                    "error": "not_found",
                }
            return {"error": "not_found", "id": wid}

        curated_entry = self.curated.find_by_workshop_id(wid)
        in_curated = curated_entry is not None
        curated_tags = curated_entry.tags if curated_entry else []
        curated_chapters = curated_entry.chapters if curated_entry else []

        judgment = judge_campaign(
            detail,
            in_curated_list=in_curated,
            curated_chapters=curated_chapters,
        )
        eligibility = self.filter.check_eligibility(
            workshop_id=wid, title=detail.get("title", "")
        )

        series_info = None
        try:
            series = _resolve_series_parts(self.api, wid, aggressive=False)
            if series["is_series"]:
                series_info = {
                    "base_name": series["base_name"],
                    "total_parts": series["total_parts"],
                    "current": series.get("current_part"),
                    "confidence": series["confidence"],
                }
        except Exception as e:
            logger.debug(f"series detect failed: {e}")

        dep_count = (
            len(detail.get("required_items") or [])
            + len(detail.get("children_ids") or [])
        )
        size_human = detail.get("file_size_human", "")
        size_mb = parse_size_mb(size_human)

        result: dict[str, Any] = {
            "id": str(detail.get("id") or wid),
            "title": detail.get("title", ""),
            "title_zh": curated_entry.title_zh if curated_entry else "",
            "steam_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
            "size_mb": size_mb,
            "size_human": size_human,
            "uploaded_at": _format_timestamp(
                detail.get("time_updated") or detail.get("time_created")
            ),
            "subscriptions": int(detail.get("subscriptions") or 0),
            "favorited": int(detail.get("favorited") or 0),
            "is_campaign": judgment["is_campaign"],
            "score": judgment["score"],
            "reasons": judgment["reasons"],
            "ambiguous": judgment["ambiguous"],
            "definitely_mod": judgment["definitely_mod"],
            "confidence": judgment["confidence"],
            "trust_level": judgment["trust_level"],
            "series_info": series_info,
            "dependency_count": dep_count,
            "eligibility": "dead" if dead_rec else eligibility["state"],
            "days_remaining": eligibility.get("days_remaining"),
            "in_curated_list": in_curated,
            "curated_tags": curated_tags,
            "chapters": curated_chapters,
            "dead": dead_rec is not None,
            "dead_reason": dead_rec.get("reason", "") if dead_rec else "",
        }
        if include_description:
            desc = detail.get("description") or ""
            result["description"] = desc[:500] + ("..." if len(desc) > 500 else "")
        return result

    def find_series_parts(
        self,
        workshop_id: str,
        aggressive: bool = True,
    ) -> dict[str, Any]:
        wid, _ = normalize_input(workshop_id, "")
        if not wid:
            return {"is_series": False, "status": "invalid", "parts": []}
        dead_rec = self.dead.is_dead(wid)
        if dead_rec:
            return {
                "is_series": False,
                "status": "unavailable",
                "base_name": "",
                "total_parts": None,
                "parts": [],
                "confidence": "low",
                "current_part": None,
                "reason": (
                    f"该物品在 Steam 已不可用（{dead_rec.get('reason', '')}，"
                    f"检测于 {dead_rec.get('detected_at', '')}）"
                ),
            }
        return _resolve_series_parts(self.api, wid, aggressive=aggressive)

    # ------------------------------------------------------------------ #
    # 统一找图：resolve_map & search_maps
    # ------------------------------------------------------------------ #

    def resolve_map(self, query: str, limit: int = 5) -> dict[str, Any]:
        """标题解析为工坊候选（融合策展名单 + 镜像站搜索，无双倍加分，防 KeyError）。"""
        self._maybe_sync_idle()
        query = (query or "").strip()
        if not query:
            return {"query": "", "source": "none", "items": [], "gamemaps_only": []}

        candidates: dict[str, dict[str, Any]] = {}
        gamemaps_only: list[dict[str, Any]] = []
        extra_mirror_queries: list[str] = []

        # ① echocn 人工策展名单（高质量）
        for entry, ratio in self.curated.fuzzy_search(query, limit=10):
            wid = str(entry.workshop_id or "").strip()
            if not wid:
                # 保留 gamemaps/无工坊 ID 条目，尝试用英文原名反查镜像站
                if entry.title_original and entry.title_original.lower() != query.lower():
                    extra_mirror_queries.append(entry.title_original)
                gamemaps_only.append(
                    {
                        "title_zh": entry.title_zh,
                        "title_original": entry.title_original,
                        "link_type": entry.link_type,
                        "link_url": entry.link_url,
                        "tags": entry.tags,
                        "chapters": entry.chapters,
                        "file_size_mb": entry.file_size_mb,
                    }
                )
                continue
            candidates[wid] = {
                "workshop_id": wid,
                "title": entry.title_original or entry.title_zh,
                "title_zh": entry.title_zh,
                "in_curated_list": True,
                "curated_chapters": entry.chapters,
                "curated_tags": entry.tags,
                "match_ratio": ratio,
                "source": "curated",
            }

        # ② 镜像站搜索（主关键词 + gamemaps 原名反查）
        search_terms = [query] + extra_mirror_queries[:2]
        for term in search_terms:
            try:
                data = self.api.mirror.query(
                    page=1, num=max(limit + 5, 8), sort="trend", search=term
                )
                for it in (data.get("items") or []):
                    wid = str(it.get("id") or "").strip()
                    if not wid or wid in candidates:
                        continue
                    c_entry = self.curated.find_by_workshop_id(wid)
                    cand_title = it.get("title") or ""
                    candidates[wid] = {
                        "workshop_id": wid,
                        "title": cand_title,
                        "title_zh": c_entry.title_zh if c_entry else "",
                        "in_curated_list": c_entry is not None,
                        "curated_chapters": c_entry.chapters if c_entry else [],
                        "curated_tags": c_entry.tags if c_entry else [],
                        "match_ratio": max(
                            title_match_ratio(query, cand_title),
                            title_match_ratio(term, cand_title),
                        ),
                        "source": "mirror",
                    }
            except Exception as e:
                logger.warning(f"resolve mirror search '{term}' failed: {e}")

        if not candidates:
            return {
                "query": query,
                "source": "curated_gamemaps_only" if gamemaps_only else "none",
                "items": [],
                "gamemaps_only": gamemaps_only[:limit],
            }

        # ③ 并行拉 detail + phase2 判定（不双倍加 curated 分，且预先附带 eligibility）
        def _judge(cand: dict[str, Any]) -> Optional[dict[str, Any]]:
            wid = cand["workshop_id"]
            if self.dead.is_dead(wid):
                return None
            out = {
                "workshop_id": wid,
                "title": cand["title"],
                "title_zh": cand["title_zh"],
                "steam_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
                "in_curated_list": cand["in_curated_list"],
                "curated_tags": cand.get("curated_tags") or [],
                "chapters": cand.get("curated_chapters") or [],
                "match_ratio": cand["match_ratio"],
                "source": cand["source"],
                "size_mb": None,
                "subscriptions": 0,
                "is_campaign_score": None,
                "trust_level": "low",
                "reasons": [],
            }
            try:
                detail = self.api.get_detail_with_fallback(wid)
            except Exception:
                detail = {}
            if not detail:
                return out

            real_title = detail.get("title") or out["title"]
            out["title"] = real_title
            j = judge_campaign(
                detail,
                in_curated_list=out["in_curated_list"],
                curated_chapters=out["chapters"],
            )
            elig = self.filter.check_eligibility(workshop_id=wid, title=real_title)
            out["size_mb"] = parse_size_mb(detail.get("file_size_human", ""))
            out["subscriptions"] = int(detail.get("subscriptions") or 0)
            out["is_campaign_score"] = j["score"]
            out["trust_level"] = j["trust_level"]
            out["reasons"] = j["reasons"]
            out["eligibility"] = elig["state"]
            out["days_remaining"] = elig.get("days_remaining")
            return out

        raw_list = list(candidates.values())
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(raw_list)))) as ex:
            judged = [c for c in ex.map(_judge, raw_list) if c is not None]

        scored = [c for c in judged if c.get("is_campaign_score") is not None]
        scored.sort(
            key=lambda c: (
                c.get("is_campaign_score", -99),
                c.get("match_ratio", 0),
                c.get("subscriptions", 0),
            ),
            reverse=True,
        )

        good = [
            c
            for c in scored
            if c.get("in_curated_list")
            or (c.get("is_campaign_score") or 0) >= 3
            or (c.get("match_ratio") or 0) >= 0.5
        ]
        if not good:
            good = [c for c in scored if (c.get("is_campaign_score") or 0) >= 1]

        return {
            "query": query,
            "source": "curated+mirror",
            "items": good[:limit],
            "gamemaps_only": gamemaps_only[:3],
        }

    def search_campaigns(
        self,
        keyword: str = "",
        days: int = -1,
        sort: str = "trend",
        limit: int = 10,
        include_ambiguous: bool = False,
    ) -> dict[str, Any]:
        """工坊搜索 + phase2 过滤 + 黑名单/去重/死图剔除（线程安全）。"""
        self._maybe_sync_idle()
        limit = max(1, min(30, limit))
        try:
            data = self.api.mirror.query(
                page=1,
                num=min(max(limit * 2, 16), 30),
                sort=sort,
                search=keyword or None,
                tags=["Campaigns"] if not keyword else None,
                days=days if days != -1 else None,
            )
        except Exception as e:
            return {"error": f"search failed: {e}", "items": [], "summary": {}}

        items = data.get("items") or []

        def _judge_item(item: dict) -> tuple[str, Optional[dict[str, Any]]]:
            wid = str(item.get("id") or "").strip()
            if not wid:
                return ("skip", None)
            if not _quick_filter_mod(item):
                return ("filtered_out", None)

            # 本地零网络死图预检，先于 HTTP detail！
            if self.dead.is_dead(wid):
                return ("dead", None)

            title = item.get("title") or ""
            elig = self.filter.check_eligibility(workshop_id=wid, title=title)
            if elig["state"] in ("blacklisted", "dedup_active"):
                return ("filtered_out", None)

            c_entry = self.curated.find_by_workshop_id(wid)
            in_curated = c_entry is not None

            try:
                detail = self.api.mirror.detail(wid)
                dead_rec = confirm_dead(self.api, self.dead, wid, detail)
                if dead_rec:
                    return ("dead", None)
                real_title = detail.get("title") or title
                # 拿到真实标题后再核验一次黑名单/去重
                elig2 = self.filter.check_eligibility(workshop_id=wid, title=real_title)
                if elig2["state"] in ("blacklisted", "dedup_active"):
                    return ("filtered_out", None)
                judgment = judge_campaign(
                    detail,
                    in_curated_list=in_curated,
                    curated_chapters=c_entry.chapters if c_entry else [],
                )
                score = judgment["score"]
                size_mb = parse_size_mb(detail.get("file_size_human", ""))
                uploaded_at = _format_timestamp(
                    detail.get("time_updated") or detail.get("time_created")
                )
            except Exception:
                return ("filtered_out", None)

            if judgment["definitely_mod"] or score < 1:
                return ("filtered_out", None)

            is_amb = judgment["ambiguous"]
            entry = {
                "workshop_id": wid,
                "title": real_title,
                "title_zh": c_entry.title_zh if c_entry else "",
                "steam_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
                "size_mb": size_mb,
                "uploaded_at": uploaded_at,
                "subscriptions": int(item.get("subscriptions") or 0),
                "is_campaign_score": score,
                "trust_level": judgment["trust_level"],
                "eligibility": elig2["state"],
                "in_curated_list": in_curated,
                "chapters": c_entry.chapters if c_entry else [],
                "ambiguous": is_amb,
                "likely_mod": is_amb and not in_curated,
            }
            return ("ambiguous" if is_amb else "high_confidence", entry)

        with ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(_judge_item, items))

        # 主线程汇总计数，彻底消除多线程竞态
        stats = {"high_confidence": 0, "ambiguous": 0, "filtered_out": 0, "dead": 0}
        out: list[dict[str, Any]] = []
        for bucket, entry in results:
            if bucket in stats:
                stats[bucket] += 1
            if entry is None:
                continue
            if entry["ambiguous"] and not include_ambiguous:
                continue
            if len(out) < limit:
                out.append(entry)

        return {"items": out, "summary": stats}

    def search_maps_unified(
        self,
        query: str = "",
        mode: str = "auto",
        tag: str = "",
        days: int = 7,
        limit: int = 6,
        include_ambiguous: bool = False,
    ) -> dict[str, Any]:
        """统一找图入口（供 LLM Tool 与 /map search 共用）。

        mode:
        - "auto": 有 query 时走 resolve_map（策展+镜像融合）；无 query 且有 tag 走 curated；否则走 new
        - "curated": 查询 echocn 人工策展名单
        - "new": 查询最近 N 天新增工坊战役
        - "mirror": 直接搜工坊战役
        """
        limit = max(1, min(20, limit))
        mode = (mode or "auto").strip().lower()
        q = (query or "").strip()
        t = (tag or "").strip()

        if mode == "curated" or (mode == "auto" and t):
            items, cached_at = self.curated.query(keyword=q, tag=t, limit=limit)
            return {
                "mode": "curated",
                "items": items,
                "cached_at": cached_at,
            }
        if mode == "new" or (mode == "auto" and not q):
            res = self.search_campaigns(
                keyword="",
                days=days,
                sort="new",
                limit=limit,
                include_ambiguous=include_ambiguous,
            )
            res["mode"] = "new"
            return res
        if mode == "mirror":
            res = self.search_campaigns(
                keyword=q,
                days=-1,
                sort="trend",
                limit=limit,
                include_ambiguous=include_ambiguous,
            )
            res["mode"] = "mirror"
            return res

        # mode == "auto" and q
        res = self.resolve_map(q, limit=limit)
        res["mode"] = "auto"
        return res

    # ------------------------------------------------------------------ #
    # 两阶段安装：prepare_install + execute_install_plan
    # ------------------------------------------------------------------ #

    def prepare_install(
        self,
        workshop_id: str = "",
        title: str = "",
        *,
        force: bool = False,
        auto_parts: bool = True,
        strict: bool = True,
        is_admin: bool = True,
    ) -> dict[str, Any]:
        """阶段 1（快速预检，几秒完成）：解析、黑名单/死图/去重、权限、战役判定、体积风控。

        若可执行下载，返回 {"status": "ready", "plan": {...}}；
        否则返回完整拦截/确认结果（preview_only=True）。
        """
        self._maybe_sync_idle()

        if not self.cfg.workshop_dir:
            return self._failed("", "未配置 workshop_dir（L4D2 addons/workshop 路径）")

        wid, title_text = normalize_input(workshop_id, title)
        candidates = None

        if not wid:
            if not title_text:
                return self._failed("", "请提供工坊 ID、Steam 链接或地图名称")
            resolution = self.resolve_map(title_text, limit=5)
            items = resolution.get("items") or []
            gamemaps_only = resolution.get("gamemaps_only") or []
            if not items:
                msg = "未找到匹配的工坊地图，建议提供 Steam 工坊链接"
                if gamemaps_only:
                    names = "、".join(
                        g.get("title_zh") or g.get("title_original") or ""
                        for g in gamemaps_only[:3]
                    )
                    msg = f"仅在策展名单找到非工坊源（gamemaps：{names}），工坊暂未匹配到，请提供工坊链接"
                return {
                    "status": "not_found",
                    "eligibility": "not_found",
                    "main": {"id": "", "title": title_text, "status": "skipped"},
                    "parts": [],
                    "dependencies": [],
                    "downloaded_total": 0,
                    "filter_updated": False,
                    "missing": [{"id": "", "reason": msg}],
                    "judgment": None,
                    "suggested_action": "ask_user_confirm",
                    "preview_only": True,
                    "candidates": [],
                    "gamemaps_only": gamemaps_only,
                    "reason": msg,
                }
            best = items[0]
            best_score = best.get("is_campaign_score")
            second_score = items[1].get("is_campaign_score") if len(items) > 1 else None
            gap = (
                (best_score - second_score)
                if (best_score is not None and second_score is not None)
                else 999
            )
            best_ratio = best.get("match_ratio") or 0
            if (
                best_score is not None
                and best_score >= 3
                and gap >= 2
                and best_ratio >= 0.8
            ):
                wid = best["workshop_id"]
                logger.info(
                    f"title 解析唯一高可信命中: {best['title']} ({wid}) score={best_score}"
                )
            else:
                return {
                    "status": "needs_confirmation",
                    "eligibility": "needs_confirmation",
                    "main": None,
                    "parts": [],
                    "dependencies": [],
                    "downloaded_total": 0,
                    "filter_updated": False,
                    "missing": [],
                    "judgment": None,
                    "suggested_action": "ask_user_confirm",
                    "preview_only": True,
                    "candidates": items[:5],
                    "reason": "标题匹配到多个候选（或可信度不足），请选择序号或提供工坊 ID",
                }

        # 权限检查：普通群友禁止绕过去重或强下 Mod（除非配置放开）
        if force and not is_admin and not self.cfg.allow_non_admin_force:
            return self._blocked(
                "permission_denied",
                wid,
                "",
                "仅管理员可强制绕过 75 天去重限制",
                suggested_action="reject",
            )
        if not strict and not is_admin and not self.cfg.allow_non_admin_mod:
            return self._blocked(
                "permission_denied",
                wid,
                "",
                "仅管理员可关闭严格战役校验（强下 Mod/低分物品）",
                suggested_action="reject",
            )

        # 初次资格检查（黑名单最高优先 → 死图 → 去重）
        elig = self.filter.check_eligibility(
            workshop_id=wid, title=title_text or None
        )
        if elig["state"] == "blacklisted":
            return self._blocked(
                "blacklisted",
                wid,
                title_text,
                f"在黑名单中，不可下载: {elig.get('source', '')}",
                suggested_action="reject",
            )

        dead_rec = self.dead.is_dead(wid)
        if dead_rec:
            return self._blocked(
                "dead",
                wid,
                title_text,
                f"该物品在 Steam 已不可用（{dead_rec.get('reason', '')}，检测于 {dead_rec.get('detected_at', '')}）",
                suggested_action="reject",
            )

        if elig["state"] == "dedup_active" and not force:
            return self._blocked(
                "dedup_active",
                wid,
                title_text,
                f"在 {self.filter.dedup_days} 天去重名单中，剩余 {elig.get('days_remaining')} 天（管理员可强制下载）",
                suggested_action="ask_user_confirm",
                days_remaining=elig.get("days_remaining"),
            )

        # 拉取详情
        try:
            detail = self.api.get_detail_with_fallback(wid)
        except Exception as e:
            return self._failed(wid, f"detail fetch failed: {e}")

        if not detail:
            try:
                m_detail = self.api.mirror.detail(wid)
            except Exception:
                m_detail = None
            dead_rec = confirm_dead(self.api, self.dead, wid, m_detail)
            if dead_rec:
                return self._blocked(
                    "dead",
                    wid,
                    "",
                    f"该物品在 Steam 已不可用（{dead_rec.get('reason', '')}，检测于 {dead_rec.get('detected_at', '')}）",
                    suggested_action="reject",
                )
            return self._failed(wid, "detail not found")

        main_title = detail.get("title", "") or f"workshop_{wid}"

        # 拿到真实标题后复核黑名单与去重（FilterStore 保证黑名单永高于去重）
        elig_real = self.filter.check_eligibility(workshop_id=wid, title=main_title)
        if elig_real["state"] == "blacklisted":
            return self._blocked(
                "blacklisted",
                wid,
                main_title,
                f"标题命中黑名单，不可下载: {elig_real.get('source', '')}",
                suggested_action="reject",
            )
        if elig_real["state"] == "dedup_active" and not force:
            return self._blocked(
                "dedup_active",
                wid,
                main_title,
                f"标题命中 {self.filter.dedup_days} 天去重名单，剩余 {elig_real.get('days_remaining')} 天（管理员可强制下载）",
                suggested_action="ask_user_confirm",
                days_remaining=elig_real.get("days_remaining"),
            )

        # 体积上限检查（防撑爆磁盘）
        size_mb = parse_size_mb(detail.get("file_size_human", ""))
        if (
            self.cfg.max_download_mb > 0
            and size_mb is not None
            and size_mb > self.cfg.max_download_mb
            and not is_admin
        ):
            return self._blocked(
                "too_large",
                wid,
                main_title,
                f"地图体积 {size_mb:.1f}MB 超过单次下载上限 {self.cfg.max_download_mb}MB，请联系管理员处理",
                suggested_action="reject",
                size_mb=size_mb,
            )

        # phase2 战役判定（彻底修复 score∈(-1,0) 漏拦漏洞！）
        curated_entry = self.curated.find_by_workshop_id(wid)
        in_curated = curated_entry is not None
        judgment = judge_campaign(
            detail,
            in_curated_list=in_curated,
            curated_chapters=curated_entry.chapters if curated_entry else [],
        )

        if strict and (judgment["definitely_mod"] or not judgment["is_campaign"]):
            return {
                "status": "rejected_as_mod",
                "eligibility": "rejected_as_mod",
                "main": {
                    "id": wid,
                    "title": main_title,
                    "title_zh": curated_entry.title_zh if curated_entry else "",
                    "size_mb": size_mb,
                    "status": "rejected",
                },
                "parts": [],
                "dependencies": [],
                "downloaded_total": 0,
                "filter_updated": False,
                "missing": [],
                "judgment": judgment,
                "in_curated_list": in_curated,
                "suggested_action": "ask_user_confirm",
                "preview_only": True,
                "reason": (
                    f"phase2 判定该物品疑似 Mod 或非战役地图（score={judgment['score']}）。"
                    f"如确认需要下载，请管理员使用强制下载。"
                ),
            }

        if strict and judgment["ambiguous"]:
            return {
                "status": "needs_confirmation",
                "eligibility": "needs_confirmation",
                "main": {
                    "id": wid,
                    "title": main_title,
                    "title_zh": curated_entry.title_zh if curated_entry else "",
                    "size_mb": size_mb,
                    "status": "preview",
                },
                "parts": [],
                "dependencies": [],
                "downloaded_total": 0,
                "filter_updated": False,
                "missing": [],
                "judgment": judgment,
                "in_curated_list": in_curated,
                "suggested_action": "ask_user_confirm",
                "preview_only": True,
                "reason": (
                    f"phase2 判定为模糊（score={judgment['score']}），未自动下载。"
                    f"请确认是否为战役地图后再由管理员强制下载。"
                ),
            }

        return {
            "status": "ready",
            "plan": {
                "workshop_id": wid,
                "detail": detail,
                "main_title": main_title,
                "curated_entry": curated_entry,
                "in_curated": in_curated,
                "judgment": judgment,
                "size_mb": size_mb,
                "chapters": curated_entry.chapters if curated_entry else [],
                "steam_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
                "auto_parts": auto_parts,
                "force": force,
            },
        }

    def execute_install_plan(
        self,
        plan: dict[str, Any],
        progress_cb: Optional[Callable[[str, int, Optional[int]], None]] = None,
    ) -> dict[str, Any]:
        """阶段 2（实际下载落盘）：Part 识别 → 结构化依赖 → 三级容错下载 → 更新去重。"""
        wid: str = plan["workshop_id"]
        detail: dict[str, Any] = plan["detail"]
        main_title: str = plan["main_title"]
        curated_entry: Optional[CuratedEntry] = plan.get("curated_entry")
        in_curated: bool = bool(plan.get("in_curated"))
        judgment: dict[str, Any] = plan["judgment"]
        auto_parts: bool = bool(plan.get("auto_parts", True))

        workshop_dir = Path(self.cfg.workshop_dir)
        workshop_dir.mkdir(parents=True, exist_ok=True)

        parts: list[dict[str, Any]] = []
        dependencies: list[dict[str, Any]] = []
        downloaded: list[str] = []
        all_saved_paths: list[str] = []
        missing: list[dict[str, Any]] = []
        filter_updated = False
        part_ids: set[str] = {wid}

        def _existing_vpk_path(item_title: str, item_wid: str) -> Optional[Path]:
            new_path = workshop_dir / sanitize_filename(item_title, item_wid)
            if new_path.is_file():
                return new_path
            # 兼容旧版 {workshop_id}_{title}.vpk 文件
            legacy_path = workshop_dir / sanitize_filename(
                item_title, item_wid, prefix_id=True
            )
            if legacy_path.is_file():
                return legacy_path
            return None

        # 1. 自动补齐系列 Part（含 Collection 场景 A）
        if auto_parts:
            try:
                series = _resolve_series_parts(self.api, wid, aggressive=True)
                if series["is_series"] and series["parts"]:
                    for p in series["parts"]:
                        pid = str(p["workshop_id"])
                        part_ids.add(pid)
                        if pid == wid:
                            parts.append(
                                {
                                    "n": p.get("n") or 1,
                                    "id": pid,
                                    "title": main_title,
                                    "status": "pending",
                                    "source": p["source"],
                                }
                            )
                            continue
                        p_status = self._download_extra_item(
                            pid,
                            workshop_dir,
                            source_tag="downloaded_part",
                            progress_cb=progress_cb,
                        )
                        parts.append(
                            {
                                "n": p.get("n") or (len(parts) + 1),
                                "id": pid,
                                "title": p_status["title"],
                                "status": p_status["status"],
                                "source": p["source"],
                                "saved_path": p_status.get("saved_path"),
                                "size_mb": p_status.get("size_mb"),
                                "reason": p_status.get("reason") or p_status.get("error"),
                            }
                        )
                        if p_status["status"] == "downloaded":
                            downloaded.append(p_status["saved_path"])
                            all_saved_paths.append(p_status["saved_path"])
                            filter_updated = True
                        elif p_status["status"] == "skipped" and p_status.get("saved_path"):
                            all_saved_paths.append(p_status["saved_path"])
                        elif p_status["status"] == "failed":
                            missing.append(
                                {"id": pid, "reason": p_status.get("error", "")}
                            )
            except Exception as e:
                logger.warning(f"auto_parts failed: {e}")

        # 2. 结构化依赖解析（不自动下载 description 里的任意链接！）
        try:
            deps_map = resolve_dependencies_union(
                self.api,
                sorted(part_ids),
                max_depth=2,
                include_description_links=False,
            )
            for dep_id, dep_info in deps_map.items():
                if dep_id == wid or dep_id in part_ids:
                    continue
                if dep_info.get("depth", 0) > 2:
                    continue
                dep_title = dep_info.get("title", "") or f"dep_{dep_id}"
                # 依赖同样强制检查黑名单与死图缓存！
                if self.dead.is_dead(dep_id):
                    dependencies.append(
                        {
                            "id": dep_id,
                            "title": dep_title,
                            "status": "skipped",
                            "reason": "dead_map",
                        }
                    )
                    continue
                dep_elig = self.filter.check_eligibility(
                    workshop_id=dep_id, title=dep_title
                )
                if dep_elig["state"] == "blacklisted":
                    dependencies.append(
                        {
                            "id": dep_id,
                            "title": dep_title,
                            "status": "skipped",
                            "reason": f"blacklisted: {dep_elig.get('source', '')}",
                        }
                    )
                    continue
                dep_url = dep_info.get("file_url", "")
                if not dep_url:
                    dependencies.append(
                        {
                            "id": dep_id,
                            "title": dep_title,
                            "status": "skipped",
                            "reason": "no file_url",
                        }
                    )
                    continue
                existing = _existing_vpk_path(dep_title, dep_id)
                if existing:
                    all_saved_paths.append(str(existing))
                    dependencies.append(
                        {
                            "id": dep_id,
                            "title": dep_title,
                            "status": "skipped",
                            "saved_path": str(existing),
                            "size_mb": round(existing.stat().st_size / 1024 / 1024, 2),
                            "reason": "already_exists",
                        }
                    )
                    continue

                save_path = workshop_dir / sanitize_filename(dep_title, dep_id)
                cb = (
                    (lambda done, total, t=dep_title: progress_cb(t, done, total))
                    if progress_cb
                    else None
                )
                r = self.downloader.download(dep_url, save_path, progress_cb=cb)
                dep_entry: dict[str, Any] = {
                    "id": dep_id,
                    "title": dep_title,
                    "status": "downloaded" if r["success"] else "failed",
                }
                if r["success"]:
                    dep_entry.update(
                        {
                            "saved_path": r["saved_path"],
                            "size_mb": r["size_mb"],
                        }
                    )
                    downloaded.append(r["saved_path"])
                    all_saved_paths.append(r["saved_path"])
                    self.filter.add_downloaded(
                        dep_title, dep_id, source="downloaded_dep"
                    )
                    filter_updated = True
                else:
                    err = (
                        r["attempts"][-1].get("msg", "")
                        if r["attempts"]
                        else "unknown"
                    )
                    dep_entry["error"] = err
                    missing.append({"id": dep_id, "reason": err})
                dependencies.append(dep_entry)
        except Exception as e:
            logger.warning(f"resolve_dependencies failed: {e}")

        # 3. 下载主图（若是 Collection 合集且无 file_url，不误报为失败）
        main_url = detail.get("file_url", "")
        main_status = "pending"
        main_saved: Optional[str] = None
        main_size: Optional[float] = None

        if main_url:
            existing = _existing_vpk_path(main_title, wid)
            if existing:
                main_status = "already_exists"
                main_saved = str(existing)
                main_size = round(existing.stat().st_size / 1024 / 1024, 2)
                all_saved_paths.insert(0, main_saved)
            else:
                save_path = workshop_dir / sanitize_filename(main_title, wid)
                cb = (
                    (lambda done, total: progress_cb(main_title, done, total))
                    if progress_cb
                    else None
                )
                r = self.downloader.download(main_url, save_path, progress_cb=cb)
                if r["success"]:
                    main_status = "downloaded"
                    main_saved = r["saved_path"]
                    main_size = r["size_mb"]
                    downloaded.append(r["saved_path"])
                    all_saved_paths.insert(0, r["saved_path"])
                    self.filter.add_downloaded(
                        main_title, wid, source="downloaded"
                    )
                    filter_updated = True
                else:
                    main_status = "failed"
                    last_msg = (
                        r["attempts"][-1].get("msg", "")
                        if r["attempts"]
                        else "download failed"
                    )
                    missing.append({"id": wid, "reason": last_msg})
                    if "validation failed" in last_msg:
                        try:
                            m_detail = self.api.mirror.detail(wid)
                        except Exception:
                            m_detail = None
                        confirm_dead(self.api, self.dead, wid, m_detail)
        elif detail.get("is_collection") and parts:
            main_status = "collection_expanded"
        else:
            main_status = "skipped"
            missing.append({"id": wid, "reason": "no file_url"})

        for p in parts:
            if p["id"] == wid:
                p["status"] = main_status
                if main_saved:
                    p["saved_path"] = main_saved
                if main_size is not None:
                    p["size_mb"] = main_size
                break

        # 汇总简介里提及但未自动下载的工坊链接（仅供提醒，绝不自动灌 Mod）
        mentioned = [
            lid
            for lid in _extract_description_links(detail)
            if lid != wid and lid not in part_ids
        ][:5]

        idle_sync_result = None
        if filter_updated and self.cfg.idle_dir:
            try:
                idle_sync_result = self.sync_idle_folder()
            except Exception as e:
                logger.warning(f"idle sync failed: {e}")

        total_size_mb = 0.0
        for p_str in all_saved_paths:
            try:
                total_size_mb += Path(p_str).stat().st_size / 1024 / 1024
            except OSError:
                pass

        return {
            "status": "done" if (downloaded or main_status in ("already_exists", "collection_expanded")) else "failed",
            "eligibility": "allowed",
            "main": {
                "id": wid,
                "title": main_title,
                "title_zh": curated_entry.title_zh if curated_entry else "",
                "steam_url": f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}",
                "size_mb": main_size,
                "saved_path": main_saved,
                "status": main_status,
            },
            "parts": parts,
            "dependencies": dependencies,
            "chapters": curated_entry.chapters if curated_entry else [],
            "in_curated_list": in_curated,
            "all_saved_paths": list(dict.fromkeys(all_saved_paths)),
            "total_size_mb": round(total_size_mb, 2),
            "downloaded_total": len(downloaded),
            "filter_updated": filter_updated,
            "missing": missing,
            "mentioned_links": mentioned,
            "judgment": judgment,
            "suggested_action": "auto_download",
            "preview_only": False,
            "idle_sync": idle_sync_result,
        }

    def _download_extra_item(
        self,
        workshop_id: str,
        workshop_dir: Path,
        *,
        source_tag: str,
        progress_cb: Optional[Callable[[str, int, Optional[int]], None]] = None,
    ) -> dict[str, Any]:
        if self.dead.is_dead(workshop_id):
            return {"title": "", "status": "skipped", "reason": "dead_map"}
        try:
            detail = self.api.get_detail_with_fallback(workshop_id)
        except Exception as e:
            return {"title": "", "status": "failed", "error": str(e)}
        if not detail:
            return {"title": "", "status": "failed", "error": "not_found"}

        title = detail.get("title", "") or f"workshop_{workshop_id}"
        elig = self.filter.check_eligibility(workshop_id=workshop_id, title=title)
        if elig["state"] == "blacklisted":
            return {
                "title": title,
                "status": "skipped",
                "reason": f"blacklisted: {elig.get('source', '')}",
            }

        url = detail.get("file_url", "")
        if not url:
            return {"title": title, "status": "skipped", "reason": "no file_url"}

        new_path = workshop_dir / sanitize_filename(title, workshop_id)
        # 兼容旧版 {workshop_id}_{title}.vpk 文件
        legacy_path = workshop_dir / sanitize_filename(
            title, workshop_id, prefix_id=True
        )
        existing = new_path if new_path.is_file() else (legacy_path if legacy_path.is_file() else None)
        if existing:
            return {
                "title": title,
                "status": "skipped",
                "saved_path": str(existing),
                "size_mb": round(existing.stat().st_size / 1024 / 1024, 2),
                "reason": "already_exists",
            }

        cb = (
            (lambda done, total: progress_cb(title, done, total))
            if progress_cb
            else None
        )
        r = self.downloader.download(url, new_path, progress_cb=cb)
        if r["success"]:
            # 仅在此处写一次 dedup，外层不再重复写
            self.filter.add_downloaded(title, workshop_id, source=source_tag)
            return {
                "title": title,
                "status": "downloaded",
                "saved_path": r["saved_path"],
                "size_mb": r["size_mb"],
            }
        return {
            "title": title,
            "status": "failed",
            "error": r["attempts"][-1].get("msg", "") if r["attempts"] else "unknown",
        }

    def install_campaign_sync(
        self,
        workshop_id: str = "",
        title: str = "",
        *,
        force: bool = False,
        auto_parts: bool = True,
        strict: bool = True,
        is_admin: bool = True,
    ) -> dict[str, Any]:
        """同步一步完成预检 + 下载（MCP 或测试直接调用）。"""
        prep = self.prepare_install(
            workshop_id=workshop_id,
            title=title,
            force=force,
            auto_parts=auto_parts,
            strict=strict,
            is_admin=is_admin,
        )
        if prep.get("status") != "ready":
            return prep
        return self.execute_install_plan(prep["plan"])

    # ------------------------------------------------------------------ #
    # 异步任务队列（去重 + 有界历史 + 回调推送）
    # ------------------------------------------------------------------ #

    def submit_install_plan(
        self,
        plan: dict[str, Any],
        *,
        on_complete: Optional[Callable[[dict[str, Any]], None]] = None,
    ) -> tuple[str, bool]:
        """提交异步下载计划。返回 (job_id, is_new)；同一 workshop_id 正在下载时复用已有 job。"""
        wid = str(plan["workshop_id"])
        with self._jobs_lock:
            existing_id = self._active_by_wid.get(wid)
            if existing_id and existing_id in self._jobs:
                existing = self._jobs[existing_id]
                if existing["status"] in ("queued", "running"):
                    return existing_id, False

            job_id = uuid.uuid4().hex[:8]
            job: dict[str, Any] = {
                "job_id": job_id,
                "workshop_id": wid,
                "title": plan["main_title"],
                "title_zh": (
                    plan["curated_entry"].title_zh
                    if plan.get("curated_entry")
                    else ""
                ),
                "status": "queued",
                "created_at": time.time(),
                "started_at": None,
                "finished_at": None,
                "current_file": "",
                "downloaded_mb": 0.0,
                "expected_mb": plan.get("size_mb"),
                "result": None,
                "error": None,
            }
            self._jobs[job_id] = job
            self._active_by_wid[wid] = job_id
            self._prune_jobs_locked()

        def _on_progress(fname: str, done_bytes: int, total_bytes: Optional[int]) -> None:
            with self._jobs_lock:
                job["current_file"] = fname
                job["downloaded_mb"] = round(done_bytes / 1024 / 1024, 1)
                if total_bytes:
                    job["expected_mb"] = round(total_bytes / 1024 / 1024, 1)

        def _run() -> None:
            with self._jobs_lock:
                job["status"] = "running"
                job["started_at"] = time.time()
            try:
                result = self.execute_install_plan(plan, progress_cb=_on_progress)
                with self._jobs_lock:
                    job["status"] = "done"
                    job["result"] = result
                    job["finished_at"] = time.time()
                    if self._active_by_wid.get(wid) == job_id:
                        self._active_by_wid.pop(wid, None)
                    snapshot = self._job_snapshot_locked(job)
            except Exception as e:
                logger.exception(f"install job {job_id} failed")
                with self._jobs_lock:
                    job["status"] = "error"
                    job["error"] = str(e)
                    job["finished_at"] = time.time()
                    if self._active_by_wid.get(wid) == job_id:
                        self._active_by_wid.pop(wid, None)
                    snapshot = self._job_snapshot_locked(job)

            if on_complete:
                try:
                    on_complete(snapshot)
                except Exception as cb_err:
                    logger.warning(f"job {job_id} on_complete callback failed: {cb_err}")

        self._job_executor.submit(_run)
        return job_id, True

    def _prune_jobs_locked(self) -> None:
        if len(self._jobs) <= MAX_JOB_HISTORY:
            return
        finished = [
            (jid, j.get("finished_at") or j.get("created_at", 0))
            for jid, j in self._jobs.items()
            if j["status"] in ("done", "error")
        ]
        finished.sort(key=lambda pair: pair[1])
        for jid, _ in finished[: len(self._jobs) - MAX_JOB_HISTORY]:
            self._jobs.pop(jid, None)

    def _job_snapshot_locked(self, job: dict[str, Any]) -> dict[str, Any]:
        start = job.get("started_at") or job.get("created_at") or time.time()
        end = job.get("finished_at") or time.time()
        return {
            "job_id": job["job_id"],
            "workshop_id": job["workshop_id"],
            "title": job["title"],
            "title_zh": job.get("title_zh", ""),
            "status": job["status"],
            "elapsed_s": round(max(0.0, end - start), 1),
            "current_file": job.get("current_file", ""),
            "downloaded_mb": job.get("downloaded_mb", 0.0),
            "expected_mb": job.get("expected_mb"),
            "result": job.get("result"),
            "error": job.get("error"),
        }

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
            if not job:
                return {"job_id": job_id, "status": "not_found", "result": None}
            return self._job_snapshot_locked(job)

    def list_jobs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._jobs_lock:
            snaps = [self._job_snapshot_locked(j) for j in self._jobs.values()]
        snaps.sort(
            key=lambda s: (s["status"] in ("running", "queued"), s["job_id"]),
            reverse=True,
        )
        return snaps[:limit]

    # ------------------------------------------------------------------ #
    # 同机服务器地图运维（列表 / 磁盘空间 / 删除 / 移至闲置 / 黑名单）
    # ------------------------------------------------------------------ #

    def list_installed_maps(self, keyword: str = "", limit: int = 30) -> dict[str, Any]:
        """列出服务器 workshop_dir 下已安装的 .vpk 及磁盘空间。"""
        if not self.cfg.workshop_dir:
            return {"error": "workshop_dir not configured", "items": [], "total": 0}
        wdir = Path(self.cfg.workshop_dir)
        if not wdir.is_dir():
            return {"error": f"目录不存在: {wdir}", "items": [], "total": 0}

        kw = (keyword or "").strip().lower()
        files: list[dict[str, Any]] = []
        total_bytes = 0
        for p in sorted(wdir.glob("*.vpk"), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            total_bytes += sz
            if kw and kw not in p.name.lower():
                continue
            files.append(
                {
                    "filename": p.name,
                    "size_mb": round(sz / 1024 / 1024, 2),
                    "path": str(p),
                }
            )

        disk_free_gb = None
        try:
            usage = shutil.disk_usage(wdir)
            disk_free_gb = round(usage.free / (1024 ** 3), 2)
        except OSError:
            pass

        return {
            "workshop_dir": str(wdir),
            "total": len(files),
            "total_size_gb": round(total_bytes / (1024 ** 3), 2),
            "disk_free_gb": disk_free_gb,
            "items": files[:limit],
        }

    def remove_installed_map(
        self,
        query: str,
        *,
        move_to_idle: bool = False,
    ) -> dict[str, Any]:
        """删除或移入闲置目录（支持文件名、工坊 ID 或关键词精确/唯一匹配）。"""
        if not self.cfg.workshop_dir:
            return {"ok": False, "error": "workshop_dir not configured"}
        q = (query or "").strip().lower()
        if not q:
            return {"ok": False, "error": "请指定地图文件名或关键词"}
        wdir = Path(self.cfg.workshop_dir)
        if not wdir.is_dir():
            return {"ok": False, "error": f"目录不存在: {wdir}"}

        vpks = list(wdir.glob("*.vpk"))
        exact = [p for p in vpks if p.name.lower() == q or p.stem.lower() == q]
        matches = exact or [p for p in vpks if q in p.name.lower()]
        if not matches:
            return {"ok": False, "error": f"未找到匹配 '{query}' 的已安装地图"}
        if len(matches) > 1:
            return {
                "ok": False,
                "error": "匹配到多个文件，请提供更精确的文件名",
                "candidates": [p.name for p in matches[:8]],
            }

        target = matches[0]
        if move_to_idle:
            if not self.cfg.idle_dir:
                return {"ok": False, "error": "未配置 idle_dir，无法移入闲置目录"}
            idle_path = Path(self.cfg.idle_dir)
            idle_path.mkdir(parents=True, exist_ok=True)
            dest = idle_path / target.name
            shutil.move(str(target), str(dest))
            sync_info = self.sync_idle_folder()
            return {
                "ok": True,
                "action": "moved_to_idle",
                "filename": target.name,
                "dest": str(dest),
                "idle_sync": sync_info,
            }

        target.unlink()
        return {
            "ok": True,
            "action": "deleted",
            "filename": target.name,
        }

    def ban_map(self, target: str) -> dict[str, Any]:
        val = (target or "").strip()
        if not val:
            return {"ok": False, "error": "请提供地图标题或工坊 ID"}
        wid, title = normalize_input(val, "")
        entry = wid or title or val
        added = self.filter.add_blacklist(entry)
        return {"ok": True, "added": added, "entry": entry}

    def unban_map(self, target: str) -> dict[str, Any]:
        val = (target or "").strip()
        if not val:
            return {"ok": False, "error": "请提供要移除的黑名单条目"}
        removed = self.filter.remove_blacklist(val)
        return {"ok": True, "removed": removed, "entry": val}

    def refresh_curated(self) -> dict[str, Any]:
        meta = self.curated.refresh_blocking()
        return {
            "success": "error" not in meta,
            "total": meta.get("total", 0),
            "sha256": meta.get("sha256", ""),
            "cached_at": meta.get("last_fetch", ""),
            "error": meta.get("error"),
        }

    # ------------------------------------------------------------------ #
    # 内部响应构造
    # ------------------------------------------------------------------ #

    @staticmethod
    def _failed(workshop_id: str, reason: str) -> dict[str, Any]:
        return {
            "status": "failed",
            "eligibility": "failed",
            "main": {"id": workshop_id, "title": "", "status": "failed"},
            "parts": [],
            "dependencies": [],
            "downloaded_total": 0,
            "filter_updated": False,
            "missing": [{"id": workshop_id, "reason": reason}],
            "judgment": None,
            "suggested_action": "reject",
            "preview_only": True,
            "reason": reason,
        }

    @staticmethod
    def _blocked(
        state: str,
        workshop_id: str,
        title: str,
        reason: str,
        *,
        suggested_action: str,
        days_remaining: Optional[int] = None,
        size_mb: Optional[float] = None,
    ) -> dict[str, Any]:
        res: dict[str, Any] = {
            "status": state,
            "eligibility": state,
            "main": {
                "id": workshop_id,
                "title": title,
                "size_mb": size_mb,
                "status": "rejected",
            },
            "parts": [],
            "dependencies": [],
            "downloaded_total": 0,
            "filter_updated": False,
            "missing": [],
            "judgment": None,
            "suggested_action": suggested_action,
            "preview_only": True,
            "reason": reason,
        }
        if days_remaining is not None:
            res["days_remaining"] = days_remaining
        return res
