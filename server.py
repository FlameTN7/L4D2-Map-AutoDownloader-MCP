"""L4D2 Workshop Mirror MCP 兼容入口（薄封装层，核心逻辑复用 core/map_service.py）。

注意：同机部署到 AstrBot 时推荐使用原生插件入口 `main.py`（见 README.md）。
本文件保留供需要外部 MCP Client（如 Claude Code / Cursor / Cherry Studio）调用的场景。
"""
from __future__ import annotations

import os
for _proxy_var in ("ALL_PROXY", "all_proxy"):
    os.environ.pop(_proxy_var, None)

import json
import logging
import shutil
import signal
import sys
import time
from pathlib import Path
from typing import Optional

from config import Config, set_config
from core.api_client import ApiClient
from core.curated_store import CuratedStore
from core.dead_store import DeadStore
from core.downloader import Downloader
from core.filter_store import FilterStore
from core.map_service import MapService, confirm_dead as _confirm_dead

try:
    from fastmcp import FastMCP
except ImportError:  # 允许无 fastmcp 环境下仅导入辅助函数运行单测
    FastMCP = None  # type: ignore[assignment]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("l4d2-mcp")

_cfg: Optional[Config] = None
_api: Optional[ApiClient] = None
_filter: Optional[FilterStore] = None
_curated: Optional[CuratedStore] = None
_downloader: Optional[Downloader] = None
_dead: Optional[DeadStore] = None
_service: Optional[MapService] = None


def _ensure_init() -> tuple[Config, ApiClient, FilterStore, CuratedStore, Downloader, DeadStore]:
    global _cfg, _api, _filter, _curated, _downloader, _dead, _service
    if _cfg is None:
        cfg = Config.load()
        set_config(cfg)
        _cfg = cfg
        _api = ApiClient(cfg)
        _filter = FilterStore(cfg.filter_json_path, cfg.dedup_days)
        _curated = CuratedStore(cfg)
        _downloader = Downloader(cfg)
        _dead = DeadStore(cfg)
        _service = MapService(
            cfg,
            api=_api,
            filter_store=_filter,
            curated_store=_curated,
            downloader=_downloader,
            dead_store=_dead,
            start_curated=False,
        )
        try:
            _curated.start()
        except Exception as e:
            logger.warning(f"curated start failed (degraded mode): {e}")
    return _cfg, _api, _filter, _curated, _downloader, _dead


def _get_service() -> MapService:
    _ensure_init()
    assert _service is not None
    return _service


class _NoopMCP:
    def tool(self, fn):
        return fn

    def run(self, **kwargs):
        raise RuntimeError("fastmcp 未安装，请安装 fastmcp>=3.4.0 后再以 MCP 模式运行")


mcp = FastMCP("l4d2-workshop-mirror") if FastMCP else _NoopMCP()


@mcp.tool
def install_campaign(
    workshop_id: str = "",
    title: str = "",
    force: bool = False,
    auto_parts: bool = True,
    strict: bool = True,
    async_mode: bool = False,
) -> dict:
    """一站式下载：识别 → 资格预检 → 战役判定 → Part/依赖解析 → 下载 → 更新去重。"""
    svc = _get_service()
    prep = svc.prepare_install(
        workshop_id=workshop_id,
        title=title,
        force=force,
        auto_parts=auto_parts,
        strict=strict,
        is_admin=True,
    )
    if prep.get("status") != "ready":
        return prep
    plan = prep["plan"]
    if async_mode:
        job_id, is_new = svc.submit_install_plan(plan)
        return {
            "status": "queued" if is_new else "running",
            "eligibility": "allowed",
            "job_id": job_id,
            "queued": True,
            "preview_only": False,
            "main": {
                "id": plan["workshop_id"],
                "title": plan["main_title"],
                "size_mb": plan.get("size_mb"),
                "status": "queued" if is_new else "running",
            },
            "suggested_action": "download_in_progress",
            "note": "任务已在后台执行，用 get_download_job(job_id=..., wait_seconds=15) 查询进度",
        }
    return svc.execute_install_plan(plan)


@mcp.tool
def get_download_job(job_id: str, wait_seconds: int = 0) -> dict:
    """查询异步下载任务进度；可选 wait_seconds（0~30）长轮询等待，减少空转。"""
    svc = _get_service()
    wait_seconds = max(0, min(30, int(wait_seconds)))
    deadline = time.time() + wait_seconds
    while True:
        snap = svc.get_job(job_id)
        if snap.get("status") not in ("queued", "running") or time.time() >= deadline:
            return snap
        time.sleep(1.0)


@mcp.tool
def search_maps(
    query: str = "",
    mode: str = "auto",
    tag: str = "",
    days: int = 7,
    limit: int = 10,
    include_ambiguous: bool = False,
) -> dict:
    """统一搜索战役地图（mode: auto/curated/new/mirror）。"""
    return _get_service().search_maps_unified(
        query=query,
        mode=mode,
        tag=tag,
        days=days,
        limit=limit,
        include_ambiguous=include_ambiguous,
    )


@mcp.tool
def get_map_detail(workshop_id: str, include_description: bool = False) -> dict:
    """查询单图详情、phase2 战役判定、可信度与章节。"""
    return _get_service().get_map_detail(
        workshop_id, include_description=include_description
    )


@mcp.tool
def check_eligibility(workshop_id: str = "", title: str = "") -> dict:
    """检查一张图是否能下载（零网络本地查询：黑名单 > 死图 > 去重）。"""
    return _get_service().check_eligibility(workshop_id=workshop_id, title=title)


@mcp.tool
def manage_server_maps(
    action: str = "list",
    target: str = "",
) -> dict:
    """服务器地图运维：list / sync_idle / move_to_idle / delete / ban / unban / refresh_curated。"""
    svc = _get_service()
    act = (action or "list").strip().lower()
    if act == "list":
        return svc.list_installed_maps(keyword=target)
    if act == "sync_idle":
        return svc.sync_idle_folder()
    if act == "move_to_idle":
        return svc.remove_installed_map(target, move_to_idle=True)
    if act == "delete":
        return svc.remove_installed_map(target, move_to_idle=False)
    if act == "ban":
        return svc.ban_map(target)
    if act == "unban":
        return svc.unban_map(target)
    if act == "refresh_curated":
        return svc.refresh_curated()
    return {"error": f"unknown action: {action}"}


@mcp.tool
def stage_for_upload(paths: list[str] = []) -> dict:
    """把已下载的 .vpk 复制到当前群会话工作区的上传目录，供沙盒里的会话用 qq_send 上传。"""
    cfg, *_ = _ensure_init()
    stage_text = os.environ.get("L4D2_STAGE_DIR", "").strip()
    if not stage_text:
        return {"status": "failed", "error": "L4D2_STAGE_DIR 未设置"}
    stage_dir = Path(stage_text).expanduser()
    if not stage_dir.is_absolute():
        return {"status": "failed", "error": "L4D2_STAGE_DIR 必须是绝对路径"}
    if not paths:
        return {"status": "failed", "error": "paths 不能为空"}
    workshop = Path(cfg.workshop_dir).resolve()
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged = []
    errors = []
    for raw in paths:
        src = Path(str(raw)).expanduser()
        try:
            src_res = src.resolve(strict=True)
        except OSError:
            errors.append({"path": str(raw), "error": "no-file"})
            continue
        if src_res.suffix.lower() != ".vpk":
            errors.append({"path": str(raw), "error": "not-a-vpk"})
            continue
        if not src_res.is_relative_to(workshop):
            errors.append({"path": str(raw), "error": "outside-workshop"})
            continue
        if not src_res.is_file():
            errors.append({"path": str(raw), "error": "not-a-file"})
            continue
        dest = stage_dir / src_res.name
        try:
            shutil.copy2(src_res, dest)
            staged.append({
                "name": dest.name,
                "path": str(dest),
                "size_mb": round(dest.stat().st_size / 1024 / 1024, 2),
            })
        except OSError as e:
            errors.append({"path": str(raw), "error": f"copy-failed: {e}"})
    if not staged:
        return {"status": "failed", "errors": errors}
    return {
        "status": "staged",
        "stage_dir": str(stage_dir),
        "files": staged,
        "errors": errors,
        "note": "把 files[].path 直接传给 qq_send 的 files 上传；上传后不用删，下次会覆盖",
    }


# ------------------------------------------------------------------ #
# 单实例锁（修复 /proc/<pid>/stat 进程名含空格解析 Bug + 先拿锁再初始化）
# ------------------------------------------------------------------ #


def _parse_proc_stat(pid_or_self: str) -> tuple[bytes, list[bytes]]:
    """安全解析 /proc/<pid>/stat：以最后一个 ')' 切分，防 comm 含空格导致字段错位。"""
    raw = Path(f"/proc/{pid_or_self}/stat").read_bytes()
    rparen = raw.rfind(b")")
    if rparen == -1:
        return b"", []
    rest = raw[rparen + 2 :].split()
    state = rest[0] if rest else b""
    return state, rest


def _self_start_ticks() -> float:
    try:
        _, rest = _parse_proc_stat("self")
        # rest[0] 为第 3 字段 state，第 22 字段 starttime 对应 rest[19]
        if len(rest) > 19:
            return float(rest[19])
    except Exception:
        pass
    return 0.0


def _proc_start_ticks(pid: int) -> float:
    try:
        _, rest = _parse_proc_stat(str(pid))
        if len(rest) > 19:
            return float(rest[19])
    except Exception:
        pass
    return 0.0


def _proc_is_server(pid: int) -> bool:
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ")
        return b"server.py" in cmd or b"l4d2" in cmd.lower()
    except Exception:
        return True


def _pid_alive(pid: int) -> bool:
    try:
        state, _ = _parse_proc_stat(str(pid))
        if state == b"Z":
            return False
    except Exception:
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_lock(lock_path: Path) -> dict:
    try:
        data = json.loads(lock_path.read_text(encoding="utf-8"))
        return {
            "pid": int(data.get("pid") or 0),
            "start_ticks": float(data.get("start_ticks") or 0),
        }
    except Exception:
        return {"pid": 0, "start_ticks": 0}


def _write_lock(lock_path: Path) -> None:
    tmp = lock_path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "start_ticks": _self_start_ticks(),
                "started_at": time.time(),
            }
        ),
        encoding="utf-8",
    )
    os.replace(tmp, lock_path)


def _terminate_process(pid: int) -> bool:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except Exception:
        return False
    for _ in range(15):
        if not _pid_alive(pid):
            return True
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:
        return False
    time.sleep(0.2)
    return not _pid_alive(pid)


def _acquire_single_instance_lock(
    cfg: Config,
    same_process: Optional[callable] = None,
    terminate: Optional[callable] = None,
) -> bool:
    same_process = same_process or (
        lambda pid, ticks: (
            ticks > 0
            and _proc_start_ticks(pid) == ticks
            and _pid_alive(pid)
            and _proc_is_server(pid)
        )
    )
    terminate = terminate or _terminate_process

    lock_path = Path(cfg.data_dir) / "mcp.lock"
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock = _read_lock(lock_path)
        if lock["pid"] and lock["pid"] != os.getpid():
            if same_process(lock["pid"], lock["start_ticks"]):
                if not terminate(lock["pid"]):
                    logger.error(
                        f"无法终止旧实例 pid={lock['pid']}（{lock_path}），拒绝启动"
                    )
                    return False
                logger.warning(
                    f"已接管并终止旧实例 (pid={lock['pid']}, {lock_path})"
                )
            else:
                logger.warning(
                    f"锁残留（pid={lock['pid']} 非本服务进程或已死），直接接管"
                )
        _write_lock(lock_path)
        return True
    except Exception as e:
        logger.warning(f"single instance lock failed (放行): {e}")
        return True


def main() -> None:
    # 先加载配置并拿单实例锁，再初始化后台线程与 MCP，防止并发写缓存或卡握手
    cfg = Config.load()
    if not _acquire_single_instance_lock(cfg):
        sys.exit(1)
    _ensure_init()
    logger.info("L4D2 Workshop Mirror MCP starting (stdio)")
    mcp.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
