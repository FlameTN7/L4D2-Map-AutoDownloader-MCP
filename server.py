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
import re
import shutil
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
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


_report_lock = threading.Lock()


def _onebot_post(action: str, params: dict) -> dict:
    """调 OneBot v11 HTTP API（LLOneBot）；只用 L4D2_ONEBOT_API/TOKEN 环境变量。"""
    api = os.environ.get("L4D2_ONEBOT_API", "").strip().rstrip("/")
    if not api:
        raise RuntimeError("L4D2_ONEBOT_API 未设置")
    token = os.environ.get("L4D2_ONEBOT_TOKEN", "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        f"{api}/{action}",
        data=json.dumps(params, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=60) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    if body.get("status") not in ("ok", "async") and body.get("retcode", 0) != 0:
        raise RuntimeError(f"{action} 失败: {body.get('message') or body.get('wording') or body}")
    return body


def _upload_name(filename: str) -> str:
    """上传时去掉工坊数字 ID 前缀，让群文件名和地图标题一致。"""
    stem = Path(filename).stem
    m = re.match(r"^\d{6,}_(.+)$", stem)
    if m and m.group(1).strip():
        stem = m.group(1).strip()
    return stem + ".vpk"


def _stage_vpks(paths: list[str], dest_text: str) -> tuple[list[dict], list[dict]]:
    """把 workshop_dir 下的 .vpk 复制到 dest_text；只接受工坊目录内的普通 .vpk。"""
    if not dest_text:
        return [], [{"error": "上传目录未设置"}]
    dest_dir = Path(dest_text).expanduser()
    if not dest_dir.is_absolute():
        return [], [{"error": "上传目录必须是绝对路径"}]
    if not paths:
        return [], [{"error": "paths 不能为空"}]
    cfg, *_ = _ensure_init()
    workshop = Path(cfg.workshop_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)
    staged: list[dict] = []
    errors: list[dict] = []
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
        dest = dest_dir / _upload_name(src_res.name)
        try:
            shutil.copy2(src_res, dest)
            staged.append({
                "name": dest.name,
                "path": str(dest),
                "size_mb": round(dest.stat().st_size / 1024 / 1024, 2),
            })
        except OSError as e:
            errors.append({"path": str(raw), "error": f"copy-failed: {e}"})
    return staged, errors


def _report_completion(snapshot: dict) -> None:
    """后台任务完成后：把 vpk 传到 QQ 群并发送结果报告；由 submit_install_plan 的完成回调调用。"""
    api = os.environ.get("L4D2_ONEBOT_API", "").strip()
    group_text = os.environ.get("L4D2_REPORT_GROUP", "").strip()
    if not api or not group_text:
        logger.info("跳过自动报告：L4D2_ONEBOT_API 或 L4D2_REPORT_GROUP 未设置")
        return
    try:
        group = int(group_text)
    except ValueError:
        logger.warning("跳过自动报告：L4D2_REPORT_GROUP 不是群号: %s", group_text)
        return
    status = snapshot.get("status")
    result = snapshot.get("result") or {}
    main = result.get("main") or {}
    title = main.get("title") or snapshot.get("title") or "未知地图"
    wid = main.get("id") or snapshot.get("workshop_id") or "?"
    lines: list[str] = []
    try:
        with _report_lock:
            if status == "error":
                lines = [
                    "L4D2 地图下载失败",
                    f"地图：{title}（工坊 {wid}）",
                    f"错误：{snapshot.get('error') or '未知错误'}",
                ]
            elif result:
                ok = result.get("status") == "done"
                lines = [
                    "L4D2 地图下载完成" if ok else "L4D2 地图下载失败",
                    f"地图：{title}（工坊 {wid}）",
                    f"结果：{result.get('status') or 'unknown'}",
                ]
                size = main.get("size_mb") or result.get("total_size_mb")
                if size is not None:
                    lines.append(f"大小：{size} MB")
                paths = result.get("all_saved_paths") or []
                upload_dir = os.environ.get("L4D2_ONEBOT_UPLOAD_DIR", "").strip()
                upload_path = os.environ.get("L4D2_ONEBOT_UPLOAD_PATH", "").strip()
                if paths and upload_dir and upload_path:
                    upload_dir_path = Path(upload_dir).expanduser()
                    if upload_dir_path.is_dir():
                        for old in upload_dir_path.glob("*.vpk"):
                            try:
                                old.unlink()
                            except OSError:
                                pass
                    staged, errors = _stage_vpks(paths, upload_dir)
                    for err in errors:
                        lines.append(f"文件处理失败：{err}")
                    for item in staged:
                        container_file = f"{upload_path.rstrip('/')}/{item['name']}"
                        try:
                            _onebot_post("upload_group_file", {
                                "group_id": group,
                                "file": container_file,
                                "name": item["name"],
                            })
                            lines.append(f"已上传：{item['name']}（{item['size_mb']} MB）")
                        except Exception as e:
                            lines.append(f"上传失败：{item['name']}：{e}")
                elif paths:
                    lines.append(f"待上传文件 {len(paths)} 个（自动上传未配置）")
                if result.get("missing"):
                    lines.append("缺少：" + "、".join(str(x) for x in result.get("missing")[:5]))
            else:
                lines = ["L4D2 地图下载结束", f"地图：{title}（工坊 {wid}）", f"状态：{status}"]
            text = "\n".join(lines)
            _onebot_post("send_group_msg", {"group_id": group, "message": text})
            logger.info("已发送下载完成报告 group=%s job=%s", group, snapshot.get("job_id"))
    except Exception as e:
        logger.exception("自动发送下载报告失败: %s", e)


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
    async_mode: bool = True,
) -> dict:
    """一站式下载：识别 → 资格预检 → 战役判定 → Part/依赖解析 → 下载 → 更新去重。默认异步，完成后自动上传并报告到群。"""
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
        job_id, is_new = svc.submit_install_plan(plan, on_complete=_report_completion)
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
            "note": "任务已在后台执行，完成后会自动上传 vpk 并发送报告到群，不需要轮询",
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
    """把已下载的 .vpk 复制到当前群会话工作区的上传目录，供沙盒里的会话用 qq_send 手动补传。"""
    stage_text = os.environ.get("L4D2_STAGE_DIR", "").strip()
    staged, errors = _stage_vpks(paths, stage_text)
    if not staged:
        return {"status": "failed", "errors": errors}
    return {
        "status": "staged",
        "stage_dir": str(Path(stage_text).expanduser()),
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
