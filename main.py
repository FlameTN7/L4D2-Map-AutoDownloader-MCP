"""L4D2 同机群服工坊地图 AstrBot 插件入口。

形态设计：
- /map 指令组：0 Token、确定性执行（含群友查/下/选图 + 管理员强下/删图/移闲置/拉黑/刷新）
- 4 个精简 LLM Tool：支持群聊自然语言找图、查详情、查服内已装地图、触发下载
- 真异步主动推送：预检通过后秒回“开始下载”，后台下完主动 context.send_message 推群聊（含章节名与工坊链接）
- 小上行友好：默认不自动上传 VPK 群文件，避免打满上行卡死游戏服；可选仅上传小于阈值的 VPK
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

# 避免宿主机 socks ALL_PROXY 在缺少 PySocks 时导致 requests 报错
for _proxy_var in ("ALL_PROXY", "all_proxy"):
    os.environ.pop(_proxy_var, None)

# 确保插件目录在 sys.path 中，兼容 AstrBot 动态加载插件的方式
_PLUGIN_DIR = Path(__file__).resolve().parent
if str(_PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(_PLUGIN_DIR))

from astrbot.api import AstrBotConfig, logger  # noqa: E402
from astrbot.api.event import (  # noqa: E402
    AstrMessageEvent,
    MessageChain,
    filter,
)
import astrbot.api.message_components as Comp  # noqa: E402
from astrbot.api.star import Context, Star, register  # noqa: E402

from config import Config  # noqa: E402
from core.map_service import MapService  # noqa: E402

PENDING_CANDIDATES_TTL_SECONDS = 180


def _elig_badge(state: str, days_remaining: Optional[int] = None) -> str:
    if state == "blacklisted":
        return "[黑名单]"
    if state == "dead":
        return "[已下架]"
    if state == "dedup_active":
        return f"[去重剩{days_remaining}天]" if days_remaining is not None else "[75天内下过]"
    return ""


def _format_size(size_mb: Optional[float]) -> str:
    if size_mb is None:
        return "未知大小"
    if size_mb >= 1024:
        return f"{size_mb / 1024:.2f}GB"
    return f"{size_mb:.1f}MB"


def _format_candidates_text(
    items: list[dict[str, Any]],
    *,
    header: str = "找到以下候选，回复 `/map pick 序号` 下载：",
    limit: int = 5,
) -> str:
    lines = [header]
    for idx, it in enumerate(items[:limit], start=1):
        title_zh = it.get("title_zh") or ""
        title_orig = it.get("title") or it.get("title_original") or ""
        name = f"《{title_zh}》({title_orig})" if (title_zh and title_orig and title_zh != title_orig) else (title_zh or title_orig or "未命名")
        wid = it.get("workshop_id") or ""
        size_str = _format_size(it.get("size_mb") if it.get("size_mb") is not None else it.get("file_size_mb"))
        score = it.get("is_campaign_score")
        score_str = f" 评分:{score}" if score is not None else ""
        curated_str = " ★策展" if it.get("in_curated_list") else ""
        badge = _elig_badge(it.get("eligibility") or "", it.get("days_remaining"))
        wid_str = f" ID:{wid}" if wid else " (仅gamemaps)"
        lines.append(f"{idx}. {name} | {size_str}{score_str}{curated_str}{wid_str} {badge}".strip())
    return "\n".join(lines)


def _format_job_result_message(snapshot: dict[str, Any]) -> str:
    """将后台下载完成快照格式化为群聊播报文本。"""
    status = snapshot.get("status")
    title = snapshot.get("title") or ""
    title_zh = snapshot.get("title_zh") or ""
    display_name = f"《{title_zh}》({title})" if (title_zh and title and title_zh != title) else f"《{title_zh or title}》"
    elapsed = snapshot.get("elapsed_s", 0)

    if status == "error":
        return f"❌ 地图 {display_name} 下载异常（耗时 {elapsed}s）：{snapshot.get('error') or '未知错误'}"

    res = snapshot.get("result") or {}
    main = res.get("main") or {}
    wid = main.get("id") or snapshot.get("workshop_id") or ""
    steam_url = main.get("steam_url") or (
        f"https://steamcommunity.com/sharedfiles/filedetails/?id={wid}" if wid else ""
    )
    main_status = main.get("status")
    downloaded_total = res.get("downloaded_total", 0)
    total_size_mb = res.get("total_size_mb") or main.get("size_mb")
    parts = res.get("parts") or []
    deps = res.get("dependencies") or []
    missing = res.get("missing") or []
    chapters = res.get("chapters") or []
    mentioned = res.get("mentioned_links") or []

    if res.get("status") == "failed" and downloaded_total == 0:
        reason = missing[0].get("reason", "下载失败") if missing else "下载失败"
        return f"❌ 地图 {display_name} 下载失败（耗时 {elapsed}s）：{reason}\n工坊链接：{steam_url}"

    if main_status == "already_exists" and downloaded_total == 0:
        head = f"✅ 服务器已有地图 {display_name}（{_format_size(total_size_mb)}），无需重复下载"
    else:
        head = (
            f"✅ 地图已落盘服务器：{display_name} | "
            f"共 {_format_size(total_size_mb)}（新下 {downloaded_total} 个文件，耗时 {elapsed}s）"
        )

    lines = [head]
    if len(parts) > 1:
        ok_parts = sum(1 for p in parts if p.get("status") in ("downloaded", "already_exists", "skipped"))
        lines.append(f"📦 系列 Part：{ok_parts}/{len(parts)} 已就绪")
    if deps:
        ok_deps = sum(1 for d in deps if d.get("status") in ("downloaded", "skipped") and d.get("saved_path"))
        lines.append(f"🔗 依赖包：{ok_deps}/{len(deps)} 已就绪")
    if chapters:
        preview = " / ".join(chapters[:6])
        if len(chapters) > 6:
            preview += f" ...等{len(chapters)}章"
        lines.append(f"🗺️ 章节：{preview}")
    if steam_url:
        lines.append(f"🌐 工坊订阅：{steam_url}")
    if missing:
        miss_txt = "; ".join(f"{m.get('id')}:{m.get('reason')}" for m in missing[:3])
        lines.append(f"⚠️ 未完成项：{miss_txt}")
    if mentioned:
        lines.append(
            f"💡 简介提及了其他工坊物品（未自动下载防误下 Mod）：{', '.join(mentioned[:3])}"
        )
    return "\n".join(lines)


@register(
    "astrbot_plugin_l4d2_map",
    "flametn7",
    "求生之路2（L4D2）同机群服工坊地图自动下载插件（/map 指令 + LLM 工具 + 异步推送）",
    "0.4.0",
    "https://github.com/flametn7/l4d2-workshop-mirror",
)
class L4D2MapPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.raw_config = config
        self.cfg = self._build_config(config)
        self.service = MapService(self.cfg, start_curated=False)
        # 按 (umo, sender_id) 暂存最近一次候选列表，供 /map pick N 使用
        self._pending_picks: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}

    def _build_config(self, config: Any) -> Config:
        data: dict[str, Any] = {}
        # 优先支持插件目录内已有 config.json 作为兜底基线
        local_cfg = _PLUGIN_DIR / "config.json"
        if local_cfg.is_file():
            try:
                data.update(json.loads(local_cfg.read_text(encoding="utf-8")))
            except Exception as e:
                logger.warning(f"l4d2_map: load local config.json failed: {e}")

        # AstrBot WebUI 配置覆盖非空项
        if isinstance(config, dict):
            for k, v in config.items():
                if v is not None and v != "":
                    data[k] = v
                elif k not in data:
                    data[k] = v

        data.setdefault("data_dir", str(_PLUGIN_DIR / "data"))
        return Config.from_dict(data, base_dir=_PLUGIN_DIR, use_env=True)

    async def initialize(self) -> None:
        """插件启动：非阻塞加载 echocn 策展名单，绝不卡死 AstrBot 启动。"""
        try:
            self.service.curated.start(blocking=False)
            logger.info(
                f"l4d2_map plugin initialized (workshop_dir={self.cfg.workshop_dir or 'UNSET'}, "
                f"upload_to_chat={self.cfg.upload_to_chat})"
            )
        except Exception as e:
            logger.warning(f"l4d2_map curated init failed (degraded): {e}")

    async def terminate(self) -> None:
        self.service.shutdown()
        logger.info("l4d2_map plugin terminated")

    # ------------------------------------------------------------------ #
    # 候选暂存 & 后台下载主动推送
    # ------------------------------------------------------------------ #

    def _pick_key(self, event: AstrMessageEvent) -> tuple[str, str]:
        umo = getattr(event, "unified_msg_origin", "") or ""
        sender = ""
        if callable(getattr(event, "get_sender_id", None)):
            sender = str(event.get_sender_id() or "")
        return (umo, sender)

    def _save_pending_picks(
        self, event: AstrMessageEvent, items: list[dict[str, Any]]
    ) -> None:
        usable = [it for it in items if it.get("workshop_id")]
        if not usable:
            return
        now = time.time()
        self._pending_picks[self._pick_key(event)] = (now, usable[:10])
        # 顺手清理过期槽位
        expired = [
            k
            for k, (ts, _) in self._pending_picks.items()
            if now - ts > PENDING_CANDIDATES_TTL_SECONDS
        ]
        for k in expired:
            self._pending_picks.pop(k, None)

    def _get_pending_picks(self, event: AstrMessageEvent) -> list[dict[str, Any]]:
        rec = self._pending_picks.get(self._pick_key(event))
        if not rec:
            return []
        ts, items = rec
        if time.time() - ts > PENDING_CANDIDATES_TTL_SECONDS:
            self._pending_picks.pop(self._pick_key(event), None)
            return []
        return items

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        fn = getattr(event, "is_admin", None)
        return bool(fn()) if callable(fn) else False

    def _start_background_download(
        self,
        event: AstrMessageEvent,
        plan: dict[str, Any],
    ) -> tuple[str, bool]:
        """提交后台下载，完成后通过 context.send_message 主动推送到原群聊/私聊。"""
        umo = getattr(event, "unified_msg_origin", "") or ""
        loop = asyncio.get_running_loop()

        def _on_complete(snapshot: dict[str, Any]) -> None:
            if not umo:
                return
            asyncio.run_coroutine_threadsafe(
                self._notify_job_done(umo, snapshot), loop
            )

        return self.service.submit_install_plan(plan, on_complete=_on_complete)

    async def _notify_job_done(self, umo: str, snapshot: dict[str, Any]) -> None:
        text = _format_job_result_message(snapshot)
        try:
            await self.context.send_message(umo, MessageChain().message(text))
        except Exception as e:
            logger.error(f"l4d2_map notify push failed: {e}")
            return

        # 仅当显式开启 upload_to_chat 且单文件不超过 upload_max_mb 时才上传群文件（保护小上行！）
        if not self.cfg.upload_to_chat or snapshot.get("status") != "done":
            return
        res = snapshot.get("result") or {}
        paths = res.get("all_saved_paths") or []
        max_bytes = self.cfg.upload_max_mb * 1024 * 1024 if self.cfg.upload_max_mb > 0 else 0
        skipped_large: list[str] = []

        for p_str in paths:
            p = Path(p_str)
            if not p.is_file():
                continue
            sz = p.stat().st_size
            if max_bytes and sz > max_bytes:
                skipped_large.append(f"{p.name} ({sz / 1024 / 1024:.1f}MB)")
                continue
            try:
                chain = MessageChain([Comp.File(file=str(p), name=p.name)])
                await self.context.send_message(umo, chain)
            except Exception as e:
                logger.warning(f"l4d2_map file upload {p.name} failed: {e}")

        if skipped_large:
            note = (
                f"ℹ️ 以下文件超过群上传上限({self.cfg.upload_max_mb}MB)，"
                f"为保护服务器带宽未上传，请通过上方工坊链接订阅：{', '.join(skipped_large[:3])}"
            )
            try:
                await self.context.send_message(umo, MessageChain().message(note))
            except Exception:
                pass

    # ------------------------------------------------------------------ #
    # /map 命令组（0 Token、确定性执行）
    # ------------------------------------------------------------------ #

    @filter.command_group("map")
    def map_group(self):
        """L4D2 群服地图管理命令组"""
        pass

    @map_group.command("help")
    async def cmd_help(self, event: AstrMessageEvent):
        """显示 /map 指令帮助"""
        text = (
            "🎮 L4D2 群服地图助手 (/map)\n"
            "【群友指令】\n"
            "• /map get <图名|ID|工坊链接> — 下载地图（多候选可用 pick 选择）\n"
            "• /map pick <序号> — 下载上次搜索/候选中的第 N 个\n"
            "• /map search <关键词> — 融合搜索工坊 + 策展名单\n"
            "• /map new [天数] — 最近 N 天新战役（默认 7 天）\n"
            "• /map curated [关键词或标签] — 查人工高质量策展名单\n"
            "• /map detail <ID|链接> — 查详情、评分、章节与系列\n"
            "• /map list [关键词] — 查服务器已安装地图与剩余空间\n"
            "• /map status — 查后台下载进度\n"
            "【管理员指令】\n"
            "• /map force <ID|链接> — 强下（绕过去重/Mod 拦截，黑名单不可绕过）\n"
            "• /map idle [文件名] — 同步闲置目录 / 把已装图移入闲置目录\n"
            "• /map del <文件名或关键词> — 删除已安装地图\n"
            "• /map ban <标题或ID> / unban / banlist — 黑名单管理\n"
            "• /map refresh — 手动刷新策展名单\n"
            "💡 也可以直接自然语言对话，例如“帮我下死亡小镇”“最近有什么新图”。"
        )
        yield event.plain_result(text)

    @map_group.command("get")
    async def cmd_get(self, event: AstrMessageEvent, query: str = ""):
        """下载地图（支持标题 / 工坊 ID / Steam 链接）"""
        target = self._extract_tail_arg(event, "get", query)
        if not target:
            yield event.plain_result("用法：/map get <地图名 | 工坊ID | Steam链接>")
            return

        prep = await asyncio.to_thread(
            self.service.prepare_install,
            target,
            "",
            force=False,
            auto_parts=True,
            strict=True,
            is_admin=self._is_admin(event),
        )
        yield event.plain_result(self._handle_prepare_result(event, prep))

    @map_group.command("pick")
    async def cmd_pick(self, event: AstrMessageEvent, index: int = 1):
        """从上一次搜索/多候选结果中选择序号下载"""
        picks = self._get_pending_picks(event)
        if not picks:
            yield event.plain_result("没有待选候选（可能已超过 3 分钟），请重新 `/map search` 或 `/map get`。")
            return
        if index < 1 or index > len(picks):
            yield event.plain_result(f"序号超出范围，请输入 1 ~ {len(picks)}。")
            return
        chosen = picks[index - 1]
        wid = str(chosen.get("workshop_id") or "")
        prep = await asyncio.to_thread(
            self.service.prepare_install,
            wid,
            "",
            force=False,
            auto_parts=True,
            strict=True,
            is_admin=self._is_admin(event),
        )
        yield event.plain_result(self._handle_prepare_result(event, prep))

    @map_group.command("search")
    async def cmd_search(self, event: AstrMessageEvent, query: str = ""):
        """搜索工坊与策展名单"""
        kw = self._extract_tail_arg(event, "search", query)
        if not kw:
            yield event.plain_result("用法：/map search <关键词>")
            return
        res = await asyncio.to_thread(
            self.service.search_maps_unified, query=kw, mode="auto", limit=6
        )
        items = res.get("items") or []
        gamemaps_only = res.get("gamemaps_only") or []
        if not items:
            if gamemaps_only:
                names = "、".join(g.get("title_zh") or g.get("title_original") or "" for g in gamemaps_only[:3])
                yield event.plain_result(f"工坊未搜到「{kw}」，策展名单仅有非工坊源（gamemaps）：{names}")
            else:
                yield event.plain_result(f"未找到与「{kw}」匹配的战役地图，试试英文名或直接发 Steam 工坊链接。")
            return
        self._save_pending_picks(event, items)
        yield event.plain_result(_format_candidates_text(items, header=f"🔍 「{kw}」搜索结果（回复 /map pick 序号 下载）："))

    @map_group.command("new")
    async def cmd_new(self, event: AstrMessageEvent, days: int = 7):
        """查看最近 N 天新增工坊战役"""
        days = max(1, min(365, int(days)))
        res = await asyncio.to_thread(
            self.service.search_maps_unified, mode="new", days=days, limit=8
        )
        items = res.get("items") or []
        if not items:
            yield event.plain_result(f"最近 {days} 天暂无高可信新战役地图（可试试 `/map new 30`）。")
            return
        self._save_pending_picks(event, items)
        yield event.plain_result(
            _format_candidates_text(items, header=f"🆕 最近 {days} 天新战役（回复 /map pick 序号 下载）：", limit=8)
        )

    @map_group.command("curated")
    async def cmd_curated(self, event: AstrMessageEvent, query: str = ""):
        """查询 echocn 人工策展高质量名单（支持关键词或中文标签如 高质量/高难度/解密）"""
        arg = self._extract_tail_arg(event, "curated", query)
        known_tags = {
            "高质量", "高难度", "常规", "经典", "机关", "国产", "长流程", "移植",
            "风景", "推荐", "黑暗", "坑图", "官改", "优化差", "隐藏彩蛋", "解密",
        }
        tag = arg if arg in known_tags else ""
        kw = "" if tag else arg
        res = await asyncio.to_thread(
            self.service.search_maps_unified, query=kw, mode="curated", tag=tag, limit=8
        )
        items = res.get("items") or []
        if not items:
            yield event.plain_result(f"策展名单未匹配到「{arg}」。")
            return
        self._save_pending_picks(event, items)
        label = f"标签「{tag}」" if tag else (f"「{kw}」" if kw else "最新收录")
        yield event.plain_result(
            _format_candidates_text(items, header=f"⭐ 人工策展名单 {label}（有 ID 的可 /map pick 序号 下载）：", limit=8)
        )

    @map_group.command("detail")
    async def cmd_detail(self, event: AstrMessageEvent, target: str = ""):
        """查看单图详情 + 战役判定 + 章节"""
        t = self._extract_tail_arg(event, "detail", target)
        if not t:
            yield event.plain_result("用法：/map detail <工坊ID | Steam链接>")
            return
        d = await asyncio.to_thread(self.service.get_map_detail, t, False)
        if d.get("error"):
            if d.get("dead"):
                yield event.plain_result(f"❌ 物品 {d.get('id')} 已下架/不可用：{d.get('dead_reason')}")
            else:
                yield event.plain_result(f"❌ 查询失败：{d.get('error')}")
            return
        name = f"《{d['title_zh']}》({d['title']})" if d.get("title_zh") else f"《{d['title']}》"
        lines = [
            f"📄 {name} (ID: {d['id']})",
            f"大小：{_format_size(d.get('size_mb'))} | 订阅：{d.get('subscriptions')} | 战役评分：{d.get('score')}（可信度：{d.get('trust_level')}）",
            f"状态：{d.get('eligibility')} | 策展：{'是' if d.get('in_curated_list') else '否'}",
        ]
        if d.get("series_info"):
            s = d["series_info"]
            lines.append(f"系列：{s.get('base_name')}（当前第 {s.get('current')} / 共 {s.get('total_parts')} Part）")
        if d.get("chapters"):
            lines.append(f"章节：{' / '.join(d['chapters'][:6])}")
        if d.get("reasons"):
            lines.append(f"判定依据：{'; '.join(d['reasons'][:4])}")
        lines.append(f"链接：{d.get('steam_url')}")
        yield event.plain_result("\n".join(lines))

    @map_group.command("list")
    async def cmd_list(self, event: AstrMessageEvent, keyword: str = ""):
        """查看服务器已安装的地图与剩余磁盘空间"""
        kw = self._extract_tail_arg(event, "list", keyword)
        res = await asyncio.to_thread(self.service.list_installed_maps, kw, 20)
        if res.get("error"):
            yield event.plain_result(f"❌ {res['error']}")
            return
        items = res.get("items") or []
        disk_str = f" | 磁盘剩余 {res['disk_free_gb']}GB" if res.get("disk_free_gb") is not None else ""
        head = f"📂 服务器已装地图：{res['total']} 个（共 {res['total_size_gb']}GB{disk_str}）"
        if not items:
            yield event.plain_result(head + ("\n（无匹配项）" if kw else "\n（目录为空）"))
            return
        lines = [head]
        for idx, it in enumerate(items[:15], start=1):
            lines.append(f"{idx}. {it['filename']} ({_format_size(it['size_mb'])})")
        if res["total"] > 15:
            lines.append(f"... 还有 {res['total'] - 15} 个，可用 `/map list 关键词` 筛选")
        yield event.plain_result("\n".join(lines))

    @map_group.command("status")
    async def cmd_status(self, event: AstrMessageEvent):
        """查看后台下载队列与磁盘状态"""
        jobs = self.service.list_jobs(limit=6)
        installed = await asyncio.to_thread(self.service.list_installed_maps, "", 1)
        disk_str = (
            f"💾 磁盘剩余：{installed['disk_free_gb']}GB（已装 {installed.get('total', 0)} 个 VPK）"
            if installed.get("disk_free_gb") is not None
            else ""
        )
        if not jobs:
            yield event.plain_result(("📭 当前无下载任务。\n" + disk_str).strip())
            return
        lines = ["⏳ 后台下载任务："]
        for j in jobs:
            prog = ""
            if j["status"] == "running":
                exp = f"/{j['expected_mb']}MB" if j.get("expected_mb") else ""
                prog = f" ({j.get('downloaded_mb', 0)}MB{exp})"
            lines.append(
                f"• [{j['status']}] {j.get('title_zh') or j.get('title')} ({j['workshop_id']}){prog} 耗时{j['elapsed_s']}s"
            )
        if disk_str:
            lines.append(disk_str)
        yield event.plain_result("\n".join(lines))

    # --- 管理员指令 ---

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("force")
    async def cmd_force(self, event: AstrMessageEvent, target: str = ""):
        """[管理员] 强制下载（绕过去重与 Mod 拦截，但黑名单永远不可绕过）"""
        t = self._extract_tail_arg(event, "force", target)
        if not t:
            yield event.plain_result("用法：/map force <工坊ID | Steam链接 | 标题>")
            return
        prep = await asyncio.to_thread(
            self.service.prepare_install,
            t,
            "",
            force=True,
            auto_parts=True,
            strict=False,
            is_admin=True,
        )
        yield event.plain_result(self._handle_prepare_result(event, prep))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("idle")
    async def cmd_idle(self, event: AstrMessageEvent, filename: str = ""):
        """[管理员] 不带参数同步闲置目录；带参数将已装地图移入闲置目录并写入去重"""
        arg = self._extract_tail_arg(event, "idle", filename)
        if not arg:
            res = await asyncio.to_thread(self.service.sync_idle_folder)
            if res.get("error"):
                yield event.plain_result(f"❌ {res['error']}")
            else:
                yield event.plain_result(
                    f"✅ 闲置目录同步完成：扫描 {res['scanned_total']} 个，新加入去重 {res['synced']} 个，跳过 {res['skipped_duplicates']} 个。"
                )
            return
        res = await asyncio.to_thread(
            self.service.remove_installed_map, arg, move_to_idle=True
        )
        if not res.get("ok"):
            extra = (
                "\n匹配到多个文件：\n" + "\n".join(res["candidates"])
                if res.get("candidates")
                else ""
            )
            yield event.plain_result(f"❌ {res.get('error')}{extra}")
        else:
            yield event.plain_result(f"✅ 已将 `{res['filename']}` 移入闲置目录并加入 75 天去重名单。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("del")
    async def cmd_del(self, event: AstrMessageEvent, filename: str = ""):
        """[管理员] 从服务器删除指定已安装地图"""
        arg = self._extract_tail_arg(event, "del", filename)
        if not arg:
            yield event.plain_result("用法：/map del <文件名或关键词>")
            return
        res = await asyncio.to_thread(
            self.service.remove_installed_map, arg, move_to_idle=False
        )
        if not res.get("ok"):
            extra = (
                "\n匹配到多个文件：\n" + "\n".join(res["candidates"])
                if res.get("candidates")
                else ""
            )
            yield event.plain_result(f"❌ {res.get('error')}{extra}")
        else:
            yield event.plain_result(f"🗑️ 已删除服务器地图：`{res['filename']}`")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("ban")
    async def cmd_ban(self, event: AstrMessageEvent, target: str = ""):
        """[管理员] 加入黑名单（永久禁止下载）"""
        arg = self._extract_tail_arg(event, "ban", target)
        if not arg:
            yield event.plain_result("用法：/map ban <地图标题或工坊ID>")
            return
        res = await asyncio.to_thread(self.service.ban_map, arg)
        if res.get("added"):
            yield event.plain_result(f"🚫 已拉黑：`{res['entry']}`（实时生效，永久不可下载）")
        else:
            yield event.plain_result(f"ℹ️ `{res.get('entry')}` 已在黑名单中。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("unban")
    async def cmd_unban(self, event: AstrMessageEvent, target: str = ""):
        """[管理员] 从黑名单移除"""
        arg = self._extract_tail_arg(event, "unban", target)
        if not arg:
            yield event.plain_result("用法：/map unban <地图标题或工坊ID>")
            return
        res = await asyncio.to_thread(self.service.unban_map, arg)
        if res.get("removed"):
            yield event.plain_result(f"✅ 已从黑名单移除：`{res['entry']}`")
        else:
            yield event.plain_result(f"未在黑名单中找到 `{arg}`。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("banlist")
    async def cmd_banlist(self, event: AstrMessageEvent):
        """[管理员] 查看当前黑名单"""
        bl = self.service.filter.list_blacklist()
        if not bl:
            yield event.plain_result("当前黑名单为空。")
            return
        yield event.plain_result("🚫 黑名单列表：\n" + "\n".join(f"• {x}" for x in bl[:30]))

    @filter.permission_type(filter.PermissionType.ADMIN)
    @map_group.command("refresh")
    async def cmd_refresh(self, event: AstrMessageEvent):
        """[管理员] 手动刷新 echocn 策展名单缓存"""
        res = await asyncio.to_thread(self.service.refresh_curated)
        if res.get("success"):
            yield event.plain_result(f"✅ 策展名单刷新成功：共 {res['total']} 条（sha={res['sha256'][:8]}）。")
        else:
            yield event.plain_result(f"❌ 刷新失败：{res.get('error')}")

    # ------------------------------------------------------------------ #
    # 4 个精简 LLM Tools（自然语言交互专用，无冗余、零轮询）
    # ------------------------------------------------------------------ #

    @filter.llm_tool(name="l4d2_install_map")
    async def tool_install_map(
        self,
        event: AstrMessageEvent,
        target: str,
        force: bool = False,
        allow_mod: bool = False,
        auto_parts: bool = True,
    ) -> str:
        """为 L4D2 群服下载安装创意工坊战役地图（支持工坊 ID、Steam 链接或中英文标题）。
        校验通过后会立刻在后台异步下载，并在下载完成后自动推送群聊通知，你无需轮询进度。

        Args:
            target(string): 工坊物品 ID、Steam 工坊链接或地图中英文名称。
            force(boolean): 是否忽略 75 天去重期强制下载（仅管理员生效，黑名单永远不可绕过）。
            allow_mod(boolean): 是否跳过严格战役校验强下 Mod/模糊物品（仅管理员且用户明确确认后使用）。
            auto_parts(boolean): 是否自动补全同系列的所有 Part，默认 true。
        """
        prep = await asyncio.to_thread(
            self.service.prepare_install,
            target,
            "",
            force=bool(force),
            auto_parts=bool(auto_parts),
            strict=not bool(allow_mod),
            is_admin=self._is_admin(event),
        )
        if prep.get("status") == "ready":
            plan = prep["plan"]
            job_id, is_new = self._start_background_download(event, plan)
            c_entry = plan.get("curated_entry")
            return json.dumps(
                {
                    "status": "started" if is_new else "already_downloading",
                    "job_id": job_id,
                    "workshop_id": plan["workshop_id"],
                    "title": plan["main_title"],
                    "title_zh": c_entry.title_zh if c_entry else "",
                    "size_mb": plan.get("size_mb"),
                    "steam_url": plan.get("steam_url"),
                    "chapters": plan.get("chapters") or [],
                    "note": "已开始后台下载，完成后插件会自动发送群聊通知，直接简短回复用户等待即可，不要再轮询。",
                },
                ensure_ascii=False,
            )

        if prep.get("candidates"):
            self._save_pending_picks(event, prep["candidates"])
        return json.dumps(prep, ensure_ascii=False)

    @filter.llm_tool(name="l4d2_search_maps")
    async def tool_search_maps(
        self,
        event: AstrMessageEvent,
        query: str = "",
        mode: str = "auto",
        tag: str = "",
        days: int = 7,
        limit: int = 6,
        include_ambiguous: bool = False,
    ) -> str:
        """统一搜索 L4D2 战役地图（融合人工策展名单、工坊关键词搜索与最近新图，不下载）。

        Args:
            query(string): 地图中英文关键词，找最近新图或按标签找策展图时可留空。
            mode(string): 搜索模式：auto（默认，融合策展+镜像）、curated（仅查高质量策展名单）、new（最近新增战役）、mirror（仅搜工坊）。
            tag(string): 策展中文标签，如 高质量、高难度、解密、经典、国产、长流程、推荐。
            days(number): mode=new 时的时间窗口天数，默认 7。
            limit(number): 返回条数上限（1~15），默认 6。
            include_ambiguous(boolean): 是否包含模糊判定的候选，默认 false。
        """
        res = await asyncio.to_thread(
            self.service.search_maps_unified,
            query=query,
            mode=mode,
            tag=tag,
            days=int(days),
            limit=max(1, min(15, int(limit))),
            include_ambiguous=bool(include_ambiguous),
        )
        items = res.get("items") or []
        if items:
            self._save_pending_picks(event, items)
        return json.dumps(res, ensure_ascii=False)

    @filter.llm_tool(name="l4d2_get_map_detail")
    async def tool_get_map_detail(
        self,
        event: AstrMessageEvent,
        target: str,
        include_description: bool = False,
    ) -> str:
        """查询单张 L4D2 工坊地图的完整详情、战役评分、可信度、系列 Part 与章节列表。

        Args:
            target(string): 工坊物品 ID 或 Steam 工坊链接。
            include_description(boolean): 是否返回截断后的简介文本，默认 false。
        """
        res = await asyncio.to_thread(
            self.service.get_map_detail,
            target,
            bool(include_description),
        )
        return json.dumps(res, ensure_ascii=False)

    @filter.llm_tool(name="l4d2_server_maps")
    async def tool_server_maps(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
    ) -> str:
        """只读查询 L4D2 游戏服务器当前已安装的地图列表、磁盘剩余空间以及正在进行的后台下载任务。

        Args:
            keyword(string): 可选筛选关键词，留空返回最近安装的地图摘要。
        """
        installed = await asyncio.to_thread(
            self.service.list_installed_maps, keyword, 20
        )
        jobs = self.service.list_jobs(limit=5)
        return json.dumps(
            {
                "installed": installed,
                "active_jobs": jobs,
            },
            ensure_ascii=False,
        )

    # ------------------------------------------------------------------ #
    # 辅助方法
    # ------------------------------------------------------------------ #

    def _extract_tail_arg(
        self, event: AstrMessageEvent, subcmd: str, first_arg: str
    ) -> str:
        """兼容带空格的多词地图标题（如 /map get Blood Tracks）。"""
        msg = (getattr(event, "message_str", "") or "").strip()
        marker = f"map {subcmd}"
        low = msg.lower()
        idx = low.find(marker)
        if idx != -1:
            tail = msg[idx + len(marker) :].strip()
            if tail:
                return tail
        return (first_arg or "").strip()

    def _handle_prepare_result(
        self, event: AstrMessageEvent, prep: dict[str, Any]
    ) -> str:
        status = prep.get("status")
        if status == "ready":
            plan = prep["plan"]
            job_id, is_new = self._start_background_download(event, plan)
            c_entry = plan.get("curated_entry")
            title_zh = c_entry.title_zh if c_entry else ""
            title = plan["main_title"]
            name = f"《{title_zh}》({title})" if (title_zh and title_zh != title) else f"《{title}》"
            size_str = _format_size(plan.get("size_mb"))
            if not is_new:
                return f"⏳ {name} 已在后台下载中（任务 {job_id}），完成后会自动通知。"
            return f"⬇️ 开始后台下载 {name}（{size_str}，任务 {job_id}），落盘后会自动通知群里。"

        if status == "needs_confirmation" and prep.get("candidates"):
            self._save_pending_picks(event, prep["candidates"])
            return _format_candidates_text(
                prep["candidates"],
                header="找到多个候选，请回复 `/map pick 序号` 选择要下的图：",
            )

        if status in ("rejected_as_mod", "needs_confirmation") and prep.get("main"):
            m = prep["main"]
            j = prep.get("judgment") or {}
            reasons = "；".join((j.get("reasons") or [])[:3])
            return (
                f"⚠️ 已拦截《{m.get('title')}》(ID:{m.get('id')})：{prep.get('reason')}\n"
                f"依据：{reasons}\n"
                f"如确认要下，请管理员发送：/map force {m.get('id')}"
            )

        if status == "dedup_active":
            m = prep.get("main") or {}
            wid = m.get("id") or ""
            return f"🕒 {prep.get('reason')}\n管理员强下：/map force {wid}"

        return f"❌ {prep.get('reason') or status}"
