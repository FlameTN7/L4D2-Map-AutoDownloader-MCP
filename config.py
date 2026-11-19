"""配置加载：支持 AstrBot 插件配置、config.json 与环境变量覆盖。"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional


DEFAULT_DOWNLOAD_PROXIES = [
    "https://accelerator.zhrradiantcos.top",
    "https://la2-accelerator.zhrradiantcos.top",
    "https://la-accelerator.zhrradiantcos.top",
]


@dataclass
class Config:
    workshop_dir: str = ""
    idle_dir: str = ""
    filter_json_path: str = ""
    steam_api_key_path: str = ""
    steam_api_key_inline: str = ""
    http_proxy: Optional[str] = None
    mirror_base: str = "https://zhrradiant.com/wp-json/l4d2-workshop/v1"
    swd_base: str = "https://steamworkshopdownloader.io"
    steam_api_base: str = "https://api.steampowered.com"
    echocn_url: str = "http://blog.echocn.cn:8090/"
    download_proxies: list[str] = field(
        default_factory=lambda: list(DEFAULT_DOWNLOAD_PROXIES)
    )
    curated_refresh_interval_hours: int = 24
    request_timeout_seconds: int = 30
    download_timeout_seconds: int = 600
    download_max_retries: int = 3
    dedup_days: int = 75
    data_dir: str = ""

    # 群聊与同机小上行安全风控配置
    max_download_mb: int = 1500
    upload_to_chat: bool = False  # 同机上行小：默认不往群聊传大文件，发工坊订阅链接
    upload_max_mb: int = 50       # 开启群上传时的单文件体积上限（MB）
    allow_non_admin_force: bool = False
    allow_non_admin_mod: bool = False
    max_concurrent_downloads: int = 2

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        base_dir: Optional[Path] = None,
        use_env: bool = True,
    ) -> "Config":
        """从字典构建配置（AstrBot 插件配置或 JSON 字典）。"""
        env = os.environ if use_env else {}
        root = base_dir or Path(__file__).parent

        raw_proxies = data.get("download_proxies")
        if isinstance(raw_proxies, str):
            proxies = [p.strip() for p in raw_proxies.splitlines() if p.strip()]
        elif isinstance(raw_proxies, list):
            proxies = [str(p).strip() for p in raw_proxies if str(p).strip()]
        else:
            proxies = list(DEFAULT_DOWNLOAD_PROXIES)

        http_proxy = (
            (env.get("HTTPS_PROXY") if use_env else None)
            or (env.get("HTTP_PROXY") if use_env else None)
            or (env.get("http_proxy") if use_env else None)
            or data.get("http_proxy")
            or None
        )
        if isinstance(http_proxy, str):
            http_proxy = http_proxy.strip() or None

        data_dir = (
            (env.get("L4D2_DATA_DIR") if use_env else "")
            or str(data.get("data_dir") or "").strip()
            or str(root / "data")
        )
        filter_json_path = (
            (env.get("L4D2_FILTER_PATH") if use_env else "")
            or str(data.get("filter_json_path") or "").strip()
            or str(Path(data_dir) / "l4d2_map_filter.json")
        )

        cfg = cls(
            workshop_dir=(
                (env.get("L4D2_WORKSHOP_DIR") if use_env else "")
                or str(data.get("workshop_dir") or "").strip()
            ),
            idle_dir=str(data.get("idle_dir") or "").strip(),
            filter_json_path=filter_json_path,
            steam_api_key_path=str(data.get("steam_api_key_path") or "").strip(),
            steam_api_key_inline=str(data.get("steam_api_key") or "").strip(),
            http_proxy=http_proxy,
            mirror_base=str(data.get("mirror_base") or cls.mirror_base).strip(),
            swd_base=str(data.get("swd_base") or cls.swd_base).strip(),
            steam_api_base=str(data.get("steam_api_base") or cls.steam_api_base).strip(),
            echocn_url=str(data.get("echocn_url") or cls.echocn_url).strip(),
            download_proxies=proxies,
            curated_refresh_interval_hours=max(
                1, int(data.get("curated_refresh_interval_hours", 24))
            ),
            request_timeout_seconds=max(
                5, int(data.get("request_timeout_seconds", 30))
            ),
            download_timeout_seconds=max(
                30, int(data.get("download_timeout_seconds", 600))
            ),
            download_max_retries=max(
                0, int(data.get("download_max_retries", 3))
            ),
            dedup_days=max(1, int(data.get("dedup_days", 75))),
            data_dir=data_dir,
            max_download_mb=max(0, int(data.get("max_download_mb", 1500))),
            upload_to_chat=bool(data.get("upload_to_chat", False)),
            upload_max_mb=max(0, int(data.get("upload_max_mb", 50))),
            allow_non_admin_force=bool(data.get("allow_non_admin_force", False)),
            allow_non_admin_mod=bool(data.get("allow_non_admin_mod", False)),
            max_concurrent_downloads=max(
                1, int(data.get("max_concurrent_downloads", 2))
            ),
        )
        Path(cfg.data_dir).mkdir(parents=True, exist_ok=True)
        return cfg

    @classmethod
    def load(cls, config_path: Optional[str] = None) -> "Config":
        path = Path(
            config_path
            or os.environ.get("L4D2_CONFIG")
            or Path(__file__).parent / "config.json"
        )
        data: dict = {}
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
        return cls.from_dict(data, base_dir=Path(__file__).parent, use_env=True)

    @property
    def steam_api_key(self) -> Optional[str]:
        if self.steam_api_key_inline:
            return self.steam_api_key_inline
        if not self.steam_api_key_path:
            return None
        p = Path(self.steam_api_key_path)
        if not p.is_file():
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return (
                data.get("key")
                or data.get("api_key")
                or data.get("steam_api_key")  # 兼容老配置文件字段名
            )
        except Exception:
            return None

    @property
    def proxies(self) -> Optional[dict]:
        if not self.http_proxy:
            return None
        return {"http": self.http_proxy, "https": self.http_proxy}

    def curated_cache_path(self) -> Path:
        return Path(self.data_dir) / "curated.json"

    def curated_meta_path(self) -> Path:
        return Path(self.data_dir) / "curated.meta.json"


_config: Optional[Config] = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config.load()
    return _config


def set_config(cfg: Config) -> None:
    global _config
    _config = cfg
