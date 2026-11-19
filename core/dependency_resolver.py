"""依赖解析（正向 + 反向）与系列 Part 识别。

修复要点：
1. resolve_dependencies 默认不把简介(description)里的无关 Steam 链接当强依赖递归下载
2. 支持场景 A（Collection 合集，即使标题不含 Part N 也能正确展开 children_ids）
3. aggressive=False 时跳过耗时的 /user-files 反向遍历
"""
from __future__ import annotations

import logging
import re
from typing import Any

from core.api_client import ApiClient
from core import series_detector

logger = logging.getLogger(__name__)

STEAM_LINK_RE = re.compile(
    r"steamcommunity\.com/(?:sharedfiles|workshop)/filedetails/\?[^\s\"'<>]*?\bid=(\d+)",
    re.IGNORECASE,
)


def _extract_required_ids(detail: dict) -> list[str]:
    ids: list[str] = []
    for r in detail.get("required_items") or []:
        if isinstance(r, dict):
            rid = r.get("id") or r.get("publishedfileid")
            if rid:
                ids.append(str(rid))
        elif r:
            ids.append(str(r))
    return ids


def _extract_children_ids(detail: dict) -> list[str]:
    ids: list[str] = []
    seen: set[str] = set()
    for c in detail.get("children") or []:
        cid = c.get("publishedfileid") or c.get("id")
        if cid:
            s = str(cid)
            if s not in seen:
                seen.add(s)
                ids.append(s)
    for cid in detail.get("children_ids") or []:
        if cid:
            s = str(cid)
            if s not in seen:
                seen.add(s)
                ids.append(s)
    return ids


def _extract_description_links(detail: dict) -> list[str]:
    desc = detail.get("description") or ""
    seen: set[str] = set()
    out: list[str] = []
    for m in STEAM_LINK_RE.finditer(desc):
        wid = m.group(1)
        if wid not in seen:
            seen.add(wid)
            out.append(wid)
    return out


def resolve_dependencies(
    api: ApiClient,
    workshop_id: str,
    max_depth: int = 2,
    include_description_links: bool = False,
) -> dict[str, dict]:
    """正向递归解析结构化依赖（required_items + children）。

    默认不追踪 description 中的任意链接，防止作者在简介里贴的“我的其他图/推荐皮肤”
    被误当成强依赖自动灌入服务器。
    """
    visited: dict[str, dict] = {}

    def _walk(wid: str, depth: int) -> None:
        if depth > max_depth or wid in visited:
            return
        try:
            detail = api.get_detail_with_fallback(wid)
        except Exception as e:
            logger.warning(f"resolve dep {wid} failed: {e}")
            return
        if not detail:
            return
        visited[wid] = {
            "title": detail.get("title", ""),
            "file_url": detail.get("file_url", ""),
            "file_size_human": detail.get("file_size_human", ""),
            "depth": depth,
            "is_dependency": depth > 0,
            "source": "forward",
        }
        dep_ids = list(
            dict.fromkeys(
                _extract_required_ids(detail) + _extract_children_ids(detail)
            )
        )
        if include_description_links and depth == 0:
            for link_id in _extract_description_links(detail):
                if link_id not in dep_ids:
                    dep_ids.append(link_id)
        for dep_id in dep_ids:
            _walk(dep_id, depth + 1)

    _walk(str(workshop_id), 0)
    return visited


def resolve_dependencies_union(
    api: ApiClient,
    roots: list[str],
    max_depth: int = 2,
    include_description_links: bool = False,
) -> dict[str, dict]:
    """从多个根 id 并集解析依赖（入口 id + 全部发现的 part id）。"""
    merged: dict[str, dict] = {}
    for root in roots:
        try:
            sub = resolve_dependencies(
                api,
                root,
                max_depth=max_depth,
                include_description_links=include_description_links,
            )
            for wid, info in sub.items():
                if wid not in merged or info["depth"] < merged[wid]["depth"]:
                    merged[wid] = info
        except Exception as e:
            logger.warning(f"resolve_dependencies root {root} failed: {e}")
    return merged


def find_series_parts(
    api: ApiClient,
    workshop_id: str,
    aggressive: bool = True,
) -> dict[str, Any]:
    """识别系列 Part。三路融合（Collection / 正向依赖与同系列描述链接 / 作者反查）。"""
    workshop_id = str(workshop_id)
    try:
        detail = api.get_detail_with_fallback(workshop_id)
    except Exception as e:
        logger.warning(f"find_series detail {workshop_id} failed: {e}")
        return _empty_series(workshop_id)
    if not detail:
        return _empty_series(workshop_id)

    title = detail.get("title", "")
    is_collection = bool(detail.get("is_collection"))
    series = series_detector.detect_series(title, detail.get("description") or "")

    parts_by_id: dict[str, dict] = {}

    # 场景 A：Steam Collection 合集，直接展开 children_ids（不要求合集标题含 Part）
    if is_collection:
        child_ids = _extract_children_ids(detail)
        for idx, cid in enumerate(child_ids, start=1):
            if cid == workshop_id or cid in parts_by_id:
                continue
            try:
                sub = api.get_detail_with_fallback(cid)
            except Exception:
                continue
            if not sub:
                continue
            sub_title = sub.get("title", "")
            sub_series = series_detector.detect_series(sub_title)
            parts_by_id[cid] = {
                "n": sub_series.get("current") or idx,
                "workshop_id": cid,
                "title": sub_title,
                "source": "collection",
            }
        if parts_by_id:
            parts_list = sorted(parts_by_id.values(), key=lambda p: p.get("n") or 999)
            return {
                "is_series": True,
                "is_collection": True,
                "base_name": title,
                "total_parts": len(parts_list),
                "parts": parts_list,
                "confidence": "high",
                "current_part": None,
            }

    if series["is_series"]:
        parts_by_id[workshop_id] = {
            "n": series.get("current") or 1,
            "workshop_id": workshop_id,
            "title": title,
            "source": "inferred",
        }

    # 路径 1：正向依赖（required_items + 同系列 description 链接）
    forward_ids: list[str] = []
    for rid in _extract_required_ids(detail):
        if rid not in forward_ids:
            forward_ids.append(rid)
    desc_id_set = set(_extract_description_links(detail))
    for did in desc_id_set:
        if did not in forward_ids:
            forward_ids.append(did)

    for fid in forward_ids:
        if fid == workshop_id or fid in parts_by_id:
            continue
        try:
            sub = api.get_detail_with_fallback(fid)
        except Exception:
            continue
        if not sub:
            continue
        sub_title = sub.get("title", "")
        if not series_detector.titles_share_base(title, sub_title):
            continue
        sub_series = series_detector.detect_series(sub_title)
        parts_by_id[fid] = {
            "n": sub_series.get("current") or (len(parts_by_id) + 1),
            "workshop_id": fid,
            "title": sub_title,
            "source": "description" if fid in desc_id_set else "forward",
        }

    # 路径 2：反向查询作者全部物品（仅 aggressive=True 时执行，避免 get_map_detail 过慢）
    creator = detail.get("creator") or ""
    if aggressive and series["is_series"] and creator:
        try:
            user_files = api.mirror.user_files(creator, num=50)
            items = user_files.get("items") or []
            for item in items:
                item_id = str(item.get("id") or "")
                item_title = item.get("title") or ""
                if not item_id or item_id == workshop_id or item_id in parts_by_id:
                    continue
                cand_series = series_detector.detect_series(item_title)
                if not cand_series["is_series"]:
                    continue
                if not series_detector.share_version_token(
                    series["base_name"], cand_series["base_name"]
                ):
                    continue
                # 语言域修正：二次调 /detail 拿同语言域标题再比较
                try:
                    sub = api.get_detail_with_fallback(item_id)
                except Exception:
                    continue
                if not sub:
                    continue
                sub_title = sub.get("title", "")
                if not series_detector.titles_share_base(title, sub_title):
                    continue
                parts_by_id[item_id] = {
                    "n": cand_series.get("current") or (len(parts_by_id) + 1),
                    "workshop_id": item_id,
                    "title": sub_title,
                    "source": "reverse",
                }
        except Exception as e:
            logger.warning(f"user_files lookup failed: {e}")

    if not series["is_series"] and len(parts_by_id) <= 1:
        return _empty_series(workshop_id)

    parts_list = sorted(parts_by_id.values(), key=lambda p: p.get("n") or 999)

    total = series.get("total")
    if total is None:
        total = len(parts_list)
    else:
        total = max(total, len(parts_list))

    inferred_count = sum(1 for p in parts_list if p["source"] == "inferred")
    forward_count = sum(
        1 for p in parts_list if p["source"] in ("forward", "description")
    )
    reverse_count = sum(1 for p in parts_list if p["source"] == "reverse")

    if forward_count > 0 and series.get("total"):
        confidence = "high"
    elif reverse_count > 0 and inferred_count == 1:
        confidence = "high"
    elif forward_count > 0 or reverse_count > 0:
        confidence = "medium"
    else:
        confidence = "low"

    return {
        "is_series": True,
        "is_collection": False,
        "base_name": series.get("base_name") or title,
        "total_parts": total,
        "parts": parts_list,
        "confidence": confidence,
        "current_part": series.get("current"),
    }


def _empty_series(workshop_id: str) -> dict[str, Any]:
    return {
        "is_series": False,
        "is_collection": False,
        "base_name": "",
        "total_parts": None,
        "parts": [],
        "confidence": "low",
        "current_part": None,
    }
