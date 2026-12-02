"""独立服务配置读取（支持环境变量与 JSON 配置文件）。"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# 与 AV 仓库 (av115scraper) 完全一致的默认播放跳转模板
AV_WAN_PLAY_BASE = (
    "https://mp.yuanhot.top:8443/api/v1/plugin/Av115Scraper/redirect"
    "?pickcode={pickcode}&file_name={filename}"
)
AV_LAN_PLAY_BASE = (
    "http://192.168.3.9:3000/api/v1/plugin/Av115Scraper/redirect"
    "?pickcode={pickcode}&file_name={filename}"
)
DEFAULT_LAN_NETWORKS = (
    "192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,127.0.0.0/8,"
    "::1/128,fc00::/7,fe80::/10"
)


def _as_bool(val, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    text = str(val).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _as_int(val, default: int) -> int:
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


@dataclass
class ServiceConfig:
    """Anime115 独立容器运行参数。"""

    data_dir: str = "/data"
    db_path: str = "/data/anime115.db"
    mp_url: str = "http://192.168.3.9:3000"
    mp_api_key: str = ""
    clear_mp_sites: bool = True

    cookie_115: str = ""
    offline_dir: str = "/离线下载/动漫"
    library_root: str = "/动漫"
    mount_prefix: str = "/115open"
    strm_root: str = "/media/动漫"

    # 与 AV 仓库一致：默认写 WAN 8443 Av115Scraper/redirect，内网请求自动 302 分流到 LAN
    play_base: str = AV_WAN_PLAY_BASE
    play_base_lan: str = AV_LAN_PLAY_BASE
    strm_use_lan: bool = False
    lan_networks: str = DEFAULT_LAN_NETWORKS
    public_hosts: str = "mp.yuanhot.top"

    tmdb_api_key: str = ""
    tmdb_domain: str = "api.themoviedb.org"
    proxy_host: str = ""

    emby_host: str = ""
    emby_api_key: str = ""
    emby_library: str = "动漫"
    refresh_emby: bool = True

    dry_run: bool = False
    skip_owned: bool = True
    require_sub: bool = True
    allow_batch: bool = True
    subtitle_enabled: bool = True
    resolution: str = "1080"
    lookback_hours: int = 100000
    min_episode_mb: int = 15
    max_episode_gb: int = 20
    max_pack_gb: int = 400
    fansub_prefer: str = ""
    watchlist: str = ""
    season_cap_overrides: str = ""

    offline_gap_seconds: int = 10
    move_gap_seconds: int = 2
    max_submit_per_run: int = 30
    flatten_roots: str = "/离线下载/动漫"
    flatten_apply: bool = False
    flatten_max_moves: int = 30

    # 快速响应核心调度周期
    sub_poll_seconds: int = 15
    fast_organize_seconds: int = 60
    fast_organize_window_seconds: int = 900
    idle_organize_seconds: int = 600
    airing_poll_seconds: int = 900
    daily_cron: str = "15 10 * * *"
    organize_backoff: bool = True

    # 接口安全与数据库热备份
    api_token: str = ""
    backup_keep: int = 7

    # 死种自愈、自动跳过片头片尾、观影感知管家与 Cursor AI 助手
    dead_seed_hours: int = 6
    auto_heal_enabled: bool = True
    heal_poll_seconds: int = 1800
    intro_skip_enabled: bool = True
    watch_steward_enabled: bool = True
    watch_poll_seconds: int = 25
    llm_base_url: str = "http://192.168.3.9:3430/v1"
    llm_api_key: str = ""
    llm_model: str = "cursor/auto"
    llm_parse_enabled: bool = True
    llm_parse_model: str = ""

    # 多站点启用顺序（逗号分隔）
    sources: list[str] = field(default_factory=lambda: ["anime_garden", "mikan", "nyaa", "acgnx", "dmhy"])

    @classmethod
    def load(cls, env: dict[str, str] | None = None, config_file: str | Path | None = None) -> "ServiceConfig":
        raw_env = dict(os.environ if env is None else env)
        data_dir = raw_env.get("ANIME115_DATA_DIR", "/data").strip() or "/data"
        file_data: dict = {}
        cfg_path = Path(config_file) if config_file else Path(data_dir) / "config.json"
        if cfg_path.is_file():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    file_data = loaded
            except Exception:
                file_data = {}

        def pick(env_key: str, json_key: str, default):
            if env_key in raw_env and str(raw_env[env_key]).strip() != "":
                return raw_env[env_key]
            if json_key in file_data and file_data[json_key] is not None:
                return file_data[json_key]
            return default

        raw_sources = pick("ANIME115_SOURCES", "sources", "anime_garden,mikan,nyaa,acgnx,dmhy")
        if isinstance(raw_sources, list):
            sources = [str(s).strip().lower() for s in raw_sources if str(s).strip()]
        else:
            sources = [s.strip().lower() for s in str(raw_sources).split(",") if s.strip()]

        db_path = str(pick("ANIME115_DB_PATH", "db_path", f"{data_dir.rstrip('/')}/anime115.db"))
        return cls(
            data_dir=data_dir,
            db_path=db_path,
            mp_url=str(pick("MP_URL", "mp_url", "http://192.168.3.9:3000")).rstrip("/"),
            mp_api_key=str(pick("MP_API_KEY", "mp_api_key", "")).strip(),
            clear_mp_sites=_as_bool(pick("CLEAR_MP_SITES", "clear_mp_sites", True), True),
            cookie_115=str(pick("COOKIE_115", "cookie", "")).strip(),
            offline_dir=str(pick("OFFLINE_DIR", "offline_dir", "/离线下载/动漫")).strip() or "/离线下载/动漫",
            library_root=str(pick("LIBRARY_ROOT", "library_root", "/动漫")).strip() or "/动漫",
            mount_prefix=str(pick("MOUNT_PREFIX", "mount_prefix", "/115open")).strip(),
            strm_root=str(pick("STRM_ROOT", "strm_root", "/media/动漫")).strip() or "/media/动漫",
            play_base=str(pick("PLAY_BASE", "play_base", AV_WAN_PLAY_BASE)).strip() or AV_WAN_PLAY_BASE,
            play_base_lan=str(pick("PLAY_BASE_LAN", "play_base_lan", AV_LAN_PLAY_BASE)).strip() or AV_LAN_PLAY_BASE,
            strm_use_lan=_as_bool(pick("STRM_USE_LAN", "strm_use_lan", False), False),
            lan_networks=str(pick("LAN_NETWORKS", "lan_networks", DEFAULT_LAN_NETWORKS)).strip(),
            public_hosts=str(pick("PUBLIC_HOSTS", "public_hosts", "mp.yuanhot.top")).strip(),
            tmdb_api_key=str(pick("TMDB_API_KEY", "tmdb_api_key", "")).strip(),
            tmdb_domain=str(pick("TMDB_API_DOMAIN", "tmdb_domain", "api.themoviedb.org")).strip() or "api.themoviedb.org",
            proxy_host=str(pick("PROXY_HOST", "proxy_host", "")).strip(),
            emby_host=str(pick("EMBY_HOST", "emby_host", "")).rstrip("/"),
            emby_api_key=str(pick("EMBY_API_KEY", "emby_api_key", "")).strip(),
            emby_library=str(pick("EMBY_LIBRARY", "emby_library", "动漫")).strip() or "动漫",
            refresh_emby=_as_bool(pick("REFRESH_EMBY", "refresh_emby", True), True),
            dry_run=_as_bool(pick("DRY_RUN", "dry_run", False), False),
            skip_owned=_as_bool(pick("SKIP_OWNED", "skip_owned", True), True),
            require_sub=_as_bool(pick("REQUIRE_SUB", "require_sub", True), True),
            allow_batch=_as_bool(pick("ALLOW_BATCH", "allow_batch", True), True),
            subtitle_enabled=_as_bool(pick("SUBTITLE_ENABLED", "subtitle", True), True),
            resolution=str(pick("RESOLUTION", "resolution", "1080")).strip() or "1080",
            lookback_hours=_as_int(pick("LOOKBACK_HOURS", "lookback_hours", 100000), 100000),
            min_episode_mb=_as_int(pick("MIN_EPISODE_MB", "min_episode_mb", 15), 15),
            max_episode_gb=_as_int(pick("MAX_EPISODE_GB", "max_episode_gb", 20), 20),
            max_pack_gb=_as_int(pick("MAX_PACK_GB", "max_pack_gb", 400), 400),
            fansub_prefer=str(pick("FANSUB_PREFER", "fansub_prefer", "")),
            watchlist=str(pick("WATCHLIST", "watchlist", "")),
            season_cap_overrides=str(pick("SEASON_CAP_OVERRIDES", "season_cap_overrides", "")),
            offline_gap_seconds=_as_int(pick("OFFLINE_GAP_SECONDS", "offline_gap_seconds", 10), 10),
            move_gap_seconds=_as_int(pick("MOVE_GAP_SECONDS", "move_gap_seconds", 2), 2),
            max_submit_per_run=_as_int(pick("MAX_SUBMIT_PER_RUN", "max_submit_per_run", 30), 30),
            flatten_roots=str(pick("FLATTEN_ROOTS", "flatten_roots", "/离线下载/动漫")),
            flatten_apply=_as_bool(pick("FLATTEN_APPLY", "flatten_apply", False), False),
            flatten_max_moves=_as_int(pick("FLATTEN_MAX_MOVES", "flatten_max_moves", 30), 30),
            sub_poll_seconds=max(5, _as_int(pick("SUB_POLL_SECONDS", "sub_poll_seconds", 15), 15)),
            fast_organize_seconds=max(15, _as_int(pick("FAST_ORGANIZE_SECONDS", "fast_organize_seconds", 60), 60)),
            fast_organize_window_seconds=max(60, _as_int(pick("FAST_ORGANIZE_WINDOW_SECONDS", "fast_organize_window_seconds", 900), 900)),
            idle_organize_seconds=max(60, _as_int(pick("IDLE_ORGANIZE_SECONDS", "idle_organize_seconds", 600), 600)),
            airing_poll_seconds=max(120, _as_int(pick("AIRING_POLL_SECONDS", "airing_poll_seconds", 900), 900)),
            daily_cron=str(pick("DAILY_CRON", "daily_cron", "15 10 * * *")).strip(),
            organize_backoff=_as_bool(pick("ORGANIZE_BACKOFF", "organize_backoff", True), True),
            api_token=str(pick("API_TOKEN", "api_token", "")).strip(),
            backup_keep=max(1, _as_int(pick("BACKUP_KEEP", "backup_keep", 7), 7)),
            dead_seed_hours=max(1, _as_int(pick("DEAD_SEED_HOURS", "dead_seed_hours", 6), 6)),
            auto_heal_enabled=_as_bool(pick("AUTO_HEAL_ENABLED", "auto_heal", True), True),
            heal_poll_seconds=max(300, _as_int(pick("HEAL_POLL_SECONDS", "heal_poll_seconds", 1800), 1800)),
            intro_skip_enabled=_as_bool(pick("INTRO_SKIP_ENABLED", "intro_skip", True), True),
            watch_steward_enabled=_as_bool(pick("WATCH_STEWARD_ENABLED", "watch_steward", True), True),
            watch_poll_seconds=max(10, _as_int(pick("WATCH_POLL_SECONDS", "watch_poll_seconds", 25), 25)),
            llm_base_url=str(pick("LLM_BASE_URL", "llm_base_url", "http://192.168.3.9:3430/v1")).strip().rstrip("/"),
            llm_api_key=str(pick("LLM_API_KEY", "llm_api_key", "")).strip(),
            llm_model=(
                "cursor/auto"
                if "qwen" in str(pick("LLM_MODEL", "llm_model", "cursor/auto")).lower()
                else (str(pick("LLM_MODEL", "llm_model", "cursor/auto")).strip() or "cursor/auto")
            ),
            llm_parse_enabled=_as_bool(pick("LLM_PARSE_ENABLED", "llm_parse_enabled", True), True),
            llm_parse_model=(
                ""
                if "qwen" in str(pick("LLM_PARSE_MODEL", "llm_parse_model", "")).lower()
                else str(pick("LLM_PARSE_MODEL", "llm_parse_model", "")).strip()
            ),
            sources=sources or ["dmhy"],
        )
