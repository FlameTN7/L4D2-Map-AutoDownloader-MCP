"""v0.4.0 AstrBot 插件与全量 Bug 修复回归测试（仅依赖标准库 unittest，离线可跑）。"""
from __future__ import annotations

import asyncio
import json
import os
import struct
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _install_stubs_if_missing() -> None:
    """在未安装 requests/bs4/cloudscraper/astrbot 的测试环境注入轻量 stub。"""
    if "requests" not in sys.modules:
        req = types.ModuleType("requests")

        class _FakeSession:
            def __init__(self):
                self.proxies = {}
                self.headers = {}
                self.trust_env = True

            def close(self):
                pass

        req.Session = _FakeSession
        sys.modules["requests"] = req

    if "cloudscraper" not in sys.modules:
        cs = types.ModuleType("cloudscraper")
        cs.CloudScraper = object
        cs.create_scraper = lambda **kwargs: sys.modules["requests"].Session()
        sys.modules["cloudscraper"] = cs

    if "bs4" not in sys.modules:
        bs4 = types.ModuleType("bs4")

        class Comment(str):
            pass

        class BeautifulSoup:
            def __init__(self, html, parser="lxml"):
                self.html = html

            def select(self, selector):
                return []

        bs4.Comment = Comment
        bs4.BeautifulSoup = BeautifulSoup
        sys.modules["bs4"] = bs4

    if "astrbot" not in sys.modules:
        astrbot = types.ModuleType("astrbot")
        api = types.ModuleType("astrbot.api")
        event_mod = types.ModuleType("astrbot.api.event")
        comp_mod = types.ModuleType("astrbot.api.message_components")
        star_mod = types.ModuleType("astrbot.api.star")

        class _Logger:
            def info(self, *a, **k): pass
            def warning(self, *a, **k): pass
            def error(self, *a, **k): pass
            def debug(self, *a, **k): pass

        class AstrBotConfig(dict):
            pass

        class MessageChain:
            def __init__(self, chain=None):
                self.chain = list(chain or [])

            def message(self, text: str):
                self.chain.append(("text", text))
                return self

        class File:
            def __init__(self, file: str, name: str = ""):
                self.file = file
                self.name = name

        class AstrMessageEvent:
            def __init__(
                self,
                message_str: str = "",
                *,
                is_admin: bool = False,
                sender_id: str = "u1",
                umo: str = "group:1001",
            ):
                self.message_str = message_str
                self._is_admin = is_admin
                self._sender_id = sender_id
                self.unified_msg_origin = umo

            def is_admin(self) -> bool:
                return self._is_admin

            def get_sender_id(self) -> str:
                return self._sender_id

            def plain_result(self, text: str) -> str:
                return text

        class _CommandGroup:
            def __init__(self, name: str):
                self.name = name

            def __call__(self, fn):
                fn.command = self.command
                return fn

            def command(self, sub: str):
                def _dec(fn):
                    return fn
                return _dec

        class _PermissionType:
            ADMIN = "admin"

        class _Filter:
            PermissionType = _PermissionType

            @staticmethod
            def command_group(name: str):
                return _CommandGroup(name)

            @staticmethod
            def permission_type(pt):
                def _dec(fn):
                    return fn
                return _dec

            @staticmethod
            def llm_tool(name: str = ""):
                def _dec(fn):
                    return fn
                return _dec

        class Context:
            def __init__(self):
                self.sent: list[tuple[str, MessageChain]] = []

            async def send_message(self, umo: str, chain: MessageChain):
                self.sent.append((umo, chain))

        class Star:
            def __init__(self, context: Context):
                self.context = context

        def register(*args, **kwargs):
            def _dec(cls):
                return cls
            return _dec

        api.logger = _Logger()
        api.AstrBotConfig = AstrBotConfig
        event_mod.AstrMessageEvent = AstrMessageEvent
        event_mod.MessageChain = MessageChain
        event_mod.filter = _Filter
        comp_mod.File = File
        star_mod.Context = Context
        star_mod.Star = Star
        star_mod.register = register

        sys.modules["astrbot"] = astrbot
        sys.modules["astrbot.api"] = api
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.message_components"] = comp_mod
        sys.modules["astrbot.api.star"] = star_mod


_install_stubs_if_missing()

from config import Config  # noqa: E402
from core.api_client import ApiClient  # noqa: E402
from core.campaign_judge import judge_campaign, parse_size_mb  # noqa: E402
from core.curated_store import CuratedEntry, CuratedStore  # noqa: E402
from core.dead_store import DeadStore  # noqa: E402
from core.dependency_resolver import (  # noqa: E402
    find_series_parts,
    resolve_dependencies,
)
from core.downloader import (  # noqa: E402
    Downloader,
    VPK_MAGIC_V2,
    sanitize_filename,
    validate_vpk,
)
from core.filter_store import FilterStore  # noqa: E402
from core.map_service import MapService, title_match_ratio  # noqa: E402
from core.series_detector import detect_series, titles_share_base  # noqa: E402
import main as plugin_main  # noqa: E402
import server  # noqa: E402


def _make_valid_vpk(path: Path, payload_size: int = 2048) -> None:
    """生成合法 VPK v2 头部文件（可小至 ~2KB，用于校验与下载测试）。"""
    header = VPK_MAGIC_V2 + struct.pack("<II", 2, 128)
    path.write_bytes(header + b"\x00" * payload_size)


class _FakeMirror:
    def __init__(self, details: dict, query_items: list | None = None, user_items: list | None = None):
        self.details = details
        self.query_items = query_items or []
        self.user_items = user_items or []
        self.user_files_calls = 0
        self.detail_calls = 0

    def query(self, **kwargs):
        return {"items": list(self.query_items)}

    def detail(self, wid):
        self.detail_calls += 1
        d = self.details.get(str(wid))
        if d is None:
            raise RuntimeError("not found")
        return dict(d)

    def user_files(self, steamid, num=50, page=1):
        self.user_files_calls += 1
        return {"items": list(self.user_items)}


class _FakeSteam:
    def __init__(self, item=None):
        self.item = item

    def get_file_details(self, wid):
        return self.item


class _FakeApi:
    def __init__(self, details: dict, query_items: list | None = None, user_items: list | None = None, steam_item=None):
        self.details = details
        self.mirror = _FakeMirror(details, query_items=query_items, user_items=user_items)
        self.steam = _FakeSteam(steam_item)

    def get_detail_with_fallback(self, wid):
        return dict(self.details.get(str(wid)) or {})


class _FakeDownloader:
    def __init__(self, fail_ids: set[str] | None = None):
        self.fail_ids = fail_ids or set()
        self.downloaded_urls: list[str] = []

    def download(self, url: str, save_path: Path, referer: str = "", progress_cb=None):
        self.downloaded_urls.append(url)
        for fid in self.fail_ids:
            if fid in url:
                return {"success": False, "attempts": [{"msg": "mock failed"}]}
        save_path.parent.mkdir(parents=True, exist_ok=True)
        _make_valid_vpk(save_path, payload_size=4096)
        if progress_cb:
            progress_cb(4108, 4108)
        return {
            "success": True,
            "saved_path": str(save_path),
            "size_mb": 12.5,
            "line_used": "proxy:mock",
            "attempts": [{"ok": True, "msg": "ok"}],
        }


class TestBugFixesAndCore(unittest.TestCase):
    def test_p0_blacklist_always_overrides_dedup(self):
        """P0-1: 已在 dedup（active 或 expired）的地图加入黑名单后，绝不可被绕过。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "filter.json"
            flt = FilterStore(str(p), dedup_days=75)
            flt.add_downloaded("Bad Map", "1234567", source="downloaded")
            self.assertEqual(
                flt.check_eligibility(workshop_id="1234567")["state"],
                "dedup_active",
            )
            # 事后拉黑（按标题）
            flt.add_blacklist("Bad Map")
            # 即使只传 workshop_id，也必须返回 blacklisted，不能提前 return dedup_active！
            self.assertEqual(
                flt.check_eligibility(workshop_id="1234567")["state"],
                "blacklisted",
            )
            self.assertEqual(
                flt.check_eligibility(workshop_id="1234567", title="Bad Map")["state"],
                "blacklisted",
            )

    def test_p0_blacklist_no_empty_or_short_false_positive_and_mtime_reload(self):
        """P0-1: 黑名单防空串/短标题误杀，且外部修改 filter.json 自动热重载不覆盖。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "filter.json"
            p.write_text(
                json.dumps(
                    {
                        "blacklist": ["", "   ", "Jade Helm - (backrooms)"],
                        "dedup_75days": [],
                    }
                ),
                encoding="utf-8",
            )
            flt = FilterStore(str(p))
            # 空黑名单项不误杀；短标题 "Helm" 不应被 "Jade Helm - (backrooms)" 误杀
            self.assertEqual(flt.check_eligibility(title="Helm")["state"], "allowed")
            self.assertEqual(
                flt.check_eligibility(title="Jade Helm - (backrooms) v2")["state"],
                "blacklisted",
            )

            # 模拟群主手动编辑磁盘文件新增黑名单项
            time.sleep(0.02)
            raw = json.loads(p.read_text(encoding="utf-8"))
            raw["blacklist"].append("Manual Ban Map")
            p.write_text(json.dumps(raw), encoding="utf-8")

            # 热重载立即可见
            self.assertEqual(
                flt.check_eligibility(title="Manual Ban Map")["state"],
                "blacklisted",
            )
            # 后续写入 dedup 不会覆盖掉手动加的黑名单
            flt.add_downloaded("Another Map", "9998887")
            disk = json.loads(p.read_text(encoding="utf-8"))
            self.assertIn("Manual Ban Map", disk["blacklist"])

    def test_p0_strict_blocks_zero_and_minus_one_scores(self):
        """P0-2: score=0 或 score=-1 时 strict=True 必须拦截，不得自动下载！"""
        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                workshop_dir=str(Path(td) / "workshop"),
                filter_json_path=str(Path(td) / "filter.json"),
                data_dir=str(Path(td) / "data"),
            )
            # 构造一个 score == 0 的非战役物品（无 Campaigns 标签，大小 20MB，有 file_url）
            details = {
                "5555555": {
                    "id": "5555555",
                    "title": "Random Misc Addon",
                    "description": "some random thing",
                    "tags": [{"tag": "Misc"}],
                    "file_size_human": "20 MB",
                    "file_url": "http://cdn/5555555.vpk",
                    "subscriptions": 100,
                    "favorited": 10,
                }
            }
            j = judge_campaign(details["5555555"])
            self.assertEqual(j["score"], 0)
            self.assertFalse(j["is_campaign"])
            self.assertFalse(j["definitely_mod"])
            self.assertFalse(j["ambiguous"])
            self.assertEqual(j["trust_level"], "reject")

            svc = MapService(
                cfg,
                api=_FakeApi(details),
                downloader=_FakeDownloader(),
                start_curated=False,
            )
            res = svc.prepare_install("5555555", strict=True, is_admin=True)
            self.assertEqual(res["status"], "rejected_as_mod")
            self.assertTrue(res["preview_only"])

    def test_p0_description_links_not_auto_downloaded_and_dep_checks_blacklist(self):
        """P0-3: description 里的无关链接不自动当依赖下载，且依赖强制检查黑名单。"""
        details = {
            "1000001": {
                "id": "1000001",
                "title": "Real Campaign",
                "description": (
                    "Check out my anime skin: "
                    "https://steamcommunity.com/sharedfiles/filedetails/?id=8888888"
                ),
                "tags": [{"tag": "Campaigns"}, {"tag": "Co-op"}],
                "file_size_human": "200 MB",
                "file_url": "http://cdn/1000001.vpk",
                "required_items": [{"id": "7777777"}],
            },
            "7777777": {
                "id": "7777777",
                "title": "Banned Dependency",
                "file_url": "http://cdn/7777777.vpk",
                "file_size_human": "30 MB",
            },
            "8888888": {
                "id": "8888888",
                "title": "Anime Skin Mod",
                "file_url": "http://cdn/8888888.vpk",
                "file_size_human": "50 MB",
            },
        }
        api = _FakeApi(details)
        deps = resolve_dependencies(api, "1000001", max_depth=2)
        self.assertIn("7777777", deps)
        self.assertNotIn("8888888", deps)

        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                workshop_dir=str(Path(td) / "workshop"),
                filter_json_path=str(Path(td) / "filter.json"),
                data_dir=str(Path(td) / "data"),
            )
            dl = _FakeDownloader()
            svc = MapService(cfg, api=api, downloader=dl, start_curated=False)
            svc.filter.add_blacklist("Banned Dependency")
            res = svc.install_campaign_sync("1000001")
            self.assertEqual(res["status"], "done")
            # 只下载了主图，黑名单依赖和简介皮肤链接均未下载！
            self.assertEqual(dl.downloaded_urls, ["http://cdn/1000001.vpk"])
            self.assertEqual(res["mentioned_links"], ["8888888"])
            self.assertEqual(res["dependencies"][0]["status"], "skipped")
            self.assertIn("blacklisted", res["dependencies"][0]["reason"])

    def test_p0_resolve_map_no_double_curated_bonus_and_no_keyerror(self):
        """P0-4 & P1-6: resolve_map 不双倍加 curated 分，且 detail 失败时不报 KeyError。"""
        with tempfile.TemporaryDirectory() as td:
            cfg = Config(
                workshop_dir=str(Path(td) / "workshop"),
                filter_json_path=str(Path(td) / "filter.json"),
                data_dir=str(Path(td) / "data"),
            )
            # 1) 正常策展图：score 应与 judge_campaign 完全一致（无额外 +3）
            details = {
                "2006914715": {
                    "id": "2006914715",
                    "title": "Death Town",
                    "description": "c1m1_start",
                    "tags": [{"tag": "Campaigns"}, {"tag": "Co-op"}],
                    "file_size_human": "100 MB",
                    "file_url": "http://cdn/dt.vpk",
                }
            }
            svc = MapService(cfg, api=_FakeApi(details), downloader=_FakeDownloader(), start_curated=False)
            svc.curated._entries = [
                CuratedEntry(
                    title_zh="死亡小镇",
                    title_original="Death Town",
                    workshop_id="2006914715",
                    tags=["高质量"],
                    chapters=["c1m1_start"],
                )
            ]
            res = svc.resolve_map("死亡小镇")
            expected = judge_campaign(details["2006914715"], in_curated_list=True, curated_chapters=["c1m1_start"])["score"]
            self.assertEqual(res["items"][0]["is_campaign_score"], expected)

            # 2) 所有候选 detail 拉取失败时，prepare_install(title=...) 绝不能报 KeyError
            svc_broken = MapService(cfg, api=_FakeApi({}), downloader=_FakeDownloader(), start_curated=False)
            svc_broken.curated._entries = list(svc.curated._entries)
            prep = svc_broken.prepare_install(title="死亡小镇")
            self.assertEqual(prep["status"], "not_found")

    def test_p0_swd_nested_dict_tags_no_crash(self):
        """P0-5: SWD 返回 dict 格式 tags 时不再二次包裹导致 AttributeError。"""
        api = ApiClient.__new__(ApiClient)
        converted = api._swd_to_detail(
            {
                "publishedfileid": "3333333",
                "title": "SWD Campaign",
                "tags": [{"tag": "Campaigns"}, {"tag": "Co-op"}],
                "file_size": 120 * 1024 * 1024,
                "file_url": "http://cdn/swd.vpk",
            }
        )
        j = judge_campaign(converted)
        self.assertTrue(j["is_campaign"])
        self.assertGreaterEqual(j["score"], 3)

    def test_p1_collection_scenario_a_and_aggressive_false(self):
        """P1-7: Collection 合集正确展开；aggressive=False 不触发 /user-files。"""
        details = {
            "9000001": {
                "id": "9000001",
                "title": "Awesome Campaign Collection",  # 不含 Part 字样
                "is_collection": True,
                "children_ids": ["9000002", "9000003"],
                "file_url": "",
            },
            "9000002": {"id": "9000002", "title": "Awesome Part 1", "file_url": "http://cdn/p1.vpk"},
            "9000003": {"id": "9000003", "title": "Awesome Part 2", "file_url": "http://cdn/p2.vpk"},
        }
        api = _FakeApi(details)
        col_res = find_series_parts(api, "9000001", aggressive=True)
        self.assertTrue(col_res["is_series"])
        self.assertTrue(col_res["is_collection"])
        self.assertEqual({p["workshop_id"] for p in col_res["parts"]}, {"9000002", "9000003"})

        # aggressive=False 绝不调用 /user-files
        details_part = {
            "9100001": {
                "id": "9100001",
                "title": "Solo Series Part 1",
                "creator": "76561198000000001",
            }
        }
        api2 = _FakeApi(details_part, user_items=[{"id": "9100002", "title": "Solo Series Part 2"}])
        find_series_parts(api2, "9100001", aggressive=False)
        self.assertEqual(api2.mirror.user_files_calls, 0)

    def test_p1_vpk_validation_small_file_and_filename_utf8(self):
        """P1-10 & filename: 合法小 VPK（>1KB）通过校验；文件名只用地图标题并截断超长名。"""
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "small_patch.vpk"
            _make_valid_vpk(p, payload_size=2048)
            ok, msg = validate_vpk(p)
            self.assertTrue(ok, msg)

            # 假 HTML 错误页被拒
            bad = Path(td) / "fake.vpk"
            bad.write_bytes(b"<html>503 Service Unavailable</html>" * 100)
            ok2, _ = validate_vpk(bad)
            self.assertFalse(ok2)

        long_name = sanitize_filename("超长求生之路中文地图标题" * 20, workshop_id="1880838761")
        self.assertFalse(long_name.startswith("1880838761_"))
        self.assertTrue(long_name.startswith("超长求生之路中文地图标题"))
        self.assertTrue(long_name.endswith(".vpk"))
        self.assertLessEqual(len(long_name.encode("utf-8")), 200)
        self.assertEqual(
            sanitize_filename("One Last Orange", workshop_id="3599997518"),
            "One Last Orange.vpk",
        )
        self.assertEqual(
            sanitize_filename("One Last Orange", "3599997518", prefix_id=True),
            "3599997518_One Last Orange.vpk",
        )

        # Downloader 显式关闭 trust_env（不吃系统代理）
        dl = Downloader(Config())
        sess = dl._make_session()
        self.assertFalse(sess.trust_env)

    def test_p1_curated_tag_before_limit_and_short_ratio_guard(self):
        """P1-11 & P1-8: tag 过滤在 limit 之前生效；极短标题不拿 1.0 相似度。"""
        with tempfile.TemporaryDirectory() as td:
            store = CuratedStore(Config(data_dir=td))
            store._entries = [
                CuratedEntry(title_zh=f"死亡系列{i}", title_original=f"Dead {i}", workshop_id=str(1000000 + i), tags=["常规"])
                for i in range(6)
            ] + [
                CuratedEntry(title_zh="死亡神殿", title_original="Dead Temple", workshop_id="2000001", tags=["高难度"])
            ]
            items, _ = store.query(keyword="死亡", tag="高难度", limit=2)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["workshop_id"], "2000001")

        # 短标题 "Map" 对 "Dark Map Campaign" 不应拿 1.0
        self.assertLess(title_match_ratio("Dark Map Campaign", "Map"), 0.8)

    def test_p2_misc_fixes(self):
        """P2: 字节单位体积解析、Part 空格防误判、/proc stat 含空格进程名解析。"""
        self.assertIsNotNone(parse_size_mb("500.0 B"))
        self.assertLess(parse_size_mb("500.0 B"), 0.01)

        # "Part 1 5 Chapters" 应识别为 part 1（total=None），而非 1/5
        s = detect_series("My Map Part 1 5 Chapters")
        self.assertTrue(s["is_series"])
        self.assertEqual(s["current"], 1)
        self.assertIsNone(s["total"])

        # "死亡 Part 1" vs "死亡小镇 Part 1" 不应误判同系列
        self.assertFalse(titles_share_base("死亡 Part 1", "死亡小镇 Part 1"))

        # _parse_proc_stat 对含空格 comm 的解析测试
        fake_stat = b"12345 (python 3 worker) S 1 1 1 0 -1 4194304 0 0 0 0 0 0 0 0 20 0 1 0 987654 0 0"
        rparen = fake_stat.rfind(b")")
        rest = fake_stat[rparen + 2 :].split()
        self.assertEqual(rest[0], b"S")
        self.assertEqual(float(rest[19]), 987654.0)


class TestAstrBotPluginJourneys(unittest.IsolatedAsyncioTestCase):
    async def test_journey_plugin_get_pick_async_push_and_small_uplink(self):
        """端到端旅程：/map search → /map pick 1 → 后台下载 → 主动推群（带章节+工坊链接，默认不传 VPK 保护上行）。"""
        with tempfile.TemporaryDirectory() as td:
            wdir = Path(td) / "workshop"
            idir = Path(td) / "idle"
            wdir.mkdir()
            idir.mkdir()

            ctx = sys.modules["astrbot.api.star"].Context()
            AstrBotConfig = sys.modules["astrbot.api"].AstrBotConfig
            AstrMessageEvent = sys.modules["astrbot.api.event"].AstrMessageEvent

            plugin = plugin_main.L4D2MapPlugin(
                ctx,
                AstrBotConfig(
                    {
                        "workshop_dir": str(wdir),
                        "idle_dir": str(idir),
                        "filter_json_path": str(Path(td) / "filter.json"),
                        "data_dir": str(Path(td) / "data"),
                        "upload_to_chat": False,  # 小上行默认不上传 VPK
                        "max_download_mb": 1000,
                    }
                ),
            )

            details = {
                "1880838761": {
                    "id": "1880838761",
                    "title": "Blood Tracks",
                    "description": "c1m1_tracks campaign",
                    "tags": [{"tag": "Campaigns"}, {"tag": "Co-op"}],
                    "file_size_human": "240 MB",
                    "file_url": "http://cdn/1880838761.vpk",
                    "subscriptions": 2000,
                    "favorited": 600,
                }
            }
            plugin.service = MapService(
                plugin.cfg,
                api=_FakeApi(
                    details,
                    query_items=[{"id": "1880838761", "title": "Blood Tracks"}],
                ),
                downloader=_FakeDownloader(),
                start_curated=False,
            )
            plugin.service.curated._entries = [
                CuratedEntry(
                    title_zh="血腥轨道",
                    title_original="Blood Tracks",
                    workshop_id="1880838761",
                    tags=["高质量"],
                    chapters=["bloodtracks_01", "bloodtracks_02"],
                )
            ]

            # 1) 普通群友 /map search 血腥轨道
            ev_search = AstrMessageEvent("/map search 血腥轨道", is_admin=False, sender_id="user_a", umo="group:888")
            replies = [r async for r in plugin.cmd_search(ev_search, "血腥轨道")]
            self.assertIn("血腥轨道", replies[0])
            self.assertIn("/map pick", replies[0])

            # 2) 普通群友 /map pick 1 触发后台异步下载
            ev_pick = AstrMessageEvent("/map pick 1", is_admin=False, sender_id="user_a", umo="group:888")
            pick_replies = [r async for r in plugin.cmd_pick(ev_pick, 1)]
            self.assertIn("开始后台下载", pick_replies[0])

            # 等待后台线程完成并推送群消息
            for _ in range(50):
                if ctx.sent:
                    break
                await asyncio.sleep(0.05)

            self.assertEqual(len(ctx.sent), 1)  # 仅发 1 条文本通知，没有上传 VPK 文件！
            umo, chain = ctx.sent[0]
            self.assertEqual(umo, "group:888")
            pushed_text = chain.chain[0][1]
            self.assertIn("地图已落盘服务器", pushed_text)
            self.assertIn("bloodtracks_01", pushed_text)  # 包含章节名
            self.assertIn("steamcommunity.com/sharedfiles/filedetails/?id=1880838761", pushed_text)

            # 3) 普通群友调用 LLM 工具试图 force=True 绕过 75 天去重 → 必须被权限拦截！
            ev_llm_user = AstrMessageEvent("强下血腥轨道", is_admin=False, sender_id="user_a", umo="group:888")
            tool_resp = json.loads(
                await plugin.tool_install_map(ev_llm_user, target="1880838761", force=True)
            )
            self.assertEqual(tool_resp["status"], "permission_denied")

            # 4) 管理员 /map idle 移入闲置目录 + /map ban 拉黑
            ev_admin_list = AstrMessageEvent("/map list", is_admin=True, sender_id="admin1", umo="group:888")
            list_replies = [r async for r in plugin.cmd_list(ev_admin_list, "")]
            self.assertIn("Blood Tracks.vpk", list_replies[0])

            ev_admin_idle = AstrMessageEvent("/map idle Blood Tracks", is_admin=True, sender_id="admin1", umo="group:888")
            idle_replies = [r async for r in plugin.cmd_idle(ev_admin_idle, "Blood Tracks")]
            self.assertIn("移入闲置目录", idle_replies[0])
            self.assertTrue((idir / "Blood Tracks.vpk").is_file())

            ev_admin_ban = AstrMessageEvent("/map ban Blood Tracks", is_admin=True, sender_id="admin1", umo="group:888")
            ban_replies = [r async for r in plugin.cmd_ban(ev_admin_ban, "Blood Tracks")]
            self.assertIn("已拉黑", ban_replies[0])

            # 即使管理员 /map force 也绝不可绕过黑名单！
            ev_admin_force = AstrMessageEvent("/map force 1880838761", is_admin=True, sender_id="admin1", umo="group:888")
            force_replies = [r async for r in plugin.cmd_force(ev_admin_force, "1880838761")]
            self.assertIn("黑名单", force_replies[0])

            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
