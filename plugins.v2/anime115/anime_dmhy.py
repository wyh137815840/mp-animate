"""动漫花园 RSS 的解析和打分。不访问 115。"""

from __future__ import annotations

import base64
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

from .anime_names import (
    Show,
    _EPISODE_RANGE,
    _has_episode_range,
    explicit_season,
    parse_episode,
    parse_episode_range,
    title_matches,
)


_BATCH_KEYWORDS = re.compile(
    r"合集|全集|整季|batch|\bFin\b|BDrip|BDRip"
    r"|全\s*\d+\s*[集話话]"
    r"|\d+\s*[集話话]全",
    re.IGNORECASE,
)
# 范围包：01-12、03~04。复用 anime_names 的范围正则，和 parse_episode 的判断保持一致。
_BATCH = re.compile(rf"(?:{_BATCH_KEYWORDS.pattern})|(?:{_EPISODE_RANGE.pattern})", re.IGNORECASE)
_RAW = re.compile(r"生肉|\bRAW\b", re.IGNORECASE)
# 四维正片准入：语义黑名单（音乐/OST/单曲、非正片视频/图文/纯字幕、广告/垃圾）
# 注意：保留含 SP 的正常整包（如 [01-12+SP]）；英文短词使用拉丁字母边界防误杀正常英文单词，同时兼容紧邻中文（如 OST原声集）。
_NON_EPISODE_MEDIA = re.compile(
    r"(?<![A-Za-z0-9])(?:320k(?:bps)?|96\s*kHz|24\s*bit)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z])(?:Hi-?Res|OST|Original\s+Soundtrack|Soundtrack|Drama\s*CD|Character\s*Song)(?![A-Za-z])"
    r"|オリジナルサウンドトラック|主題歌|主题歌|OPテーマ|EDテーマ|OP\s*[&＆]\s*ED|期間生産限定盤|期间生产限定盘"
    r"|\.(?:mp3|wav|m4a)(?![A-Za-z0-9])"
    r"|(?<![A-Za-z0-9])(?:PV|CM|NCOP|NCED)\d*(?![A-Za-z])"
    r"|(?<![A-Za-z0-9])MV(?![A-Za-z0-9])"
    r"|(?<![A-Za-z])(?:Menu|Teaser|Trailer|Preview|Yokoku|Recap|Theme\s+Song|Music\s+Video"
    r"|Creditless|Storyboard|Manga|Comic|Scans|Booklet|Artbook|Subtitles?\s+Only)(?![A-Za-z])"
    r"|予告|预告|預告|先行|试看|試看|花絮|访谈|訪談|特番|总集篇|總集篇|分镜|分鏡|漫画|漫畫|画集|畫集"
    r"|纯字幕|純字幕|仅字幕|僅字幕|外挂字幕包|外掛字幕包"
    r"|澳门|澳門|威尼斯|太阳城|太陽城|葡京|博彩|棋牌|网赌|網賭|招代理|加微信|微信号|微信號|电报群|電報群|破解版"
    r"|\.(?:exe|apk)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_SINGLE_OR_ALBUM = re.compile(r"(?<![A-Za-z])(?:Single|Album)(?![A-Za-z])", re.IGNORECASE)
_MUSIC_CONTEXT = re.compile(
    r"(?<![A-Za-z0-9])(?:FLAC|MP3|WAV|M4A|AAC|ALAC|APE|CD|OP|ED|OST|Theme|Song|Music|Vocal|Disc|320k|Hi-?Res|24bit|96kHz|48kHz)(?![A-Za-z0-9])"
    r"|主题|主題|插曲|片头|片尾|原声|原聲|限定盤|限定盘|通常盤|通常盘|初回|单曲|單曲|专辑|專輯",
    re.IGNORECASE,
)
# 非中英日外语字幕标签黑名单（仅当标题无中文字幕标记时拦截，避免误杀真正含中字的多国语言字幕包）
_FOREIGN_SUB_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"PT[-_ ]?BR|PT[-_ ]?PT|Portuguese"
    r"|ESP|SPA|Espa[nñ]ol|Castellano|Latino"
    r"|RUS|Russian|VOSTFR|French|German|Deutsch"
    r"|ITA|Italian|Arabic|Indonesian|Vietnamese|Thai|Polish|Turkish"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_CN_SUB_RE = re.compile(
    r"简体|简中|简日|简繁|繁體|繁体|繁中|繁日|中字|中文字幕|中文内封|中文內封"
    r"|(?<![A-Za-z0-9])(?:CHS|CHT|BIG5|GB)(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _is_non_episode_media(title: str) -> bool:
    text = title or ""
    if _NON_EPISODE_MEDIA.search(text):
        return True
    if _SINGLE_OR_ALBUM.search(text) and _MUSIC_CONTEXT.search(text):
        return True
    return False
_RES_MARKS = (
    (2160, re.compile(r"(?<!\d)2160(?!\d)|(?<![a-z0-9])4k(?![a-z0-9])|\bUHD\b", re.IGNORECASE)),
    (1440, re.compile(r"(?<!\d)1440(?!\d)", re.IGNORECASE)),
    (1080, re.compile(r"(?<!\d)1080(?!\d)", re.IGNORECASE)),
    (720, re.compile(r"(?<!\d)720(?!\d)", re.IGNORECASE)),
    (480, re.compile(r"(?<!\d)480(?!\d)", re.IGNORECASE)),
    (360, re.compile(r"(?<!\d)360(?!\d)", re.IGNORECASE)),
    (240, re.compile(r"(?<!\d)240(?!\d)", re.IGNORECASE)),
)
_BTIH = re.compile(r"btih:([0-9a-fA-F]{40}|[A-Za-z2-7]{32})", re.IGNORECASE)
_ROW = re.compile(r"<tr\b[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_UNIT_NAME = r"KiB|MiB|GiB|KB|MB|GB"
# 单位后面不能再跟字母或斜杠，避免把 2561 kb/s 当成体积。
_SIZE = re.compile(rf"(\d+(?:\.\d+)?)\s*({_UNIT_NAME})(?![A-Za-z/])", re.IGNORECASE)
_LABELED_SIZE = re.compile(
    rf"(?:File\s*size|文件大小|档案大小|檔案大小)\s*[:：]\s*(\d+(?:\.\d+)?)\s*({_UNIT_NAME})\b",
    re.IGNORECASE,
)
_SIZE_CELL = re.compile(
    rf"<td\b[^>]*>\s*(\d+(?:\.\d+)?)\s*({_UNIT_NAME})\s*</td>",
    re.IGNORECASE,
)
_UNIT = {"KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3}


@dataclass
class Torrent:
    """一条资源。"""

    title: str
    infohash: str
    magnet: str
    size: int = 0
    published: datetime | None = None


@dataclass
class SearchOptions:
    """每日搜索的过滤条件。"""

    resolution: str = "1080"
    require_sub: bool = True
    allow_batch: bool = False
    lookback_hours: int = 36
    min_episode_mb: int = 15
    max_episode_gb: int = 8
    max_pack_gb: int = 120
    fansub_prefer: list[str] = field(default_factory=list)
    bounds_of: Callable[[Show, int], tuple[int, int | None] | None] | None = None
    season_caps: dict[tuple[str, int], int] = field(default_factory=dict)
    reverse_season_offsets: dict[tuple[str, int], tuple[int, int]] = field(default_factory=dict)


@dataclass
class Pick:
    """一部剧里被选中的一集。整包时 pack 是它覆盖的集数范围。"""

    show: str
    season: int
    episode: int
    torrent: Torrent
    score: int
    pack: tuple[int, int] | None = None


def fetch_rss(keyword: str, timeout: int = 20) -> bytes:
    """拉取动漫花园动画分类的 RSS。已配置系统代理时走代理，否则直连。"""
    url = "https://share.dmhy.org/topics/rss/sort_id/2/rss.xml?keyword=" + quote(keyword or "")
    return _fetch(url, timeout, "动漫花园 RSS")


def fetch_list(keyword: str, timeout: int = 20) -> bytes:
    """拉取动漫花园动画分类的列表页。RSS 没有体积时从这里补。"""
    url = (
        "https://share.dmhy.org/topics/list?keyword="
        + quote(keyword or "")
        + "&sort_id=2&order=date-desc"
    )
    return _fetch(url, timeout, "动漫花园列表页")


def _fetch(url: str, timeout: int, label: str) -> bytes:
    """已配置系统代理时走代理，否则直连。"""
    proxy = moviepilot_proxy()
    request = Request(url, headers={"User-Agent": "MoviePilot-Anime115"})
    _log(f"{label} 经系统代理拉取" if proxy else f"{label} 直连拉取")
    with rss_opener(proxy).open(request, timeout=timeout) as response:
        if getattr(response, "status", 200) != 200:
            raise RuntimeError(f"动漫花园返回 {response.status}")
        return response.read()


def moviepilot_proxy() -> str:
    """读取 MoviePilot 的系统代理。没有安装宿主或没填时返回空字符串。"""
    try:
        from app.core.config import settings
    except Exception:
        return ""
    configured = getattr(settings, "PROXY", None)
    if isinstance(configured, dict):
        host = configured.get("https") or configured.get("http") or ""
        if str(host).strip():
            return normalize_proxy(str(host))
    return normalize_proxy(str(getattr(settings, "PROXY_HOST", "") or ""))


def normalize_proxy(value: str) -> str:
    """补上缺失的 http 协议。空字符串保持直连。"""
    text = (value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        return "http://" + text
    return text


def rss_opener(proxy: str):
    """有代理时 http/https 都走它。没有代理时不使用环境变量里的代理。"""
    if proxy:
        return build_opener(ProxyHandler({"http": proxy, "https": proxy}))
    return build_opener(ProxyHandler({}))


def _log(message: str) -> None:
    try:
        from app.log import logger
    except Exception:
        return
    logger.info(message)


def parse_rss(payload: bytes | str) -> list[Torrent]:
    """从 RSS XML 取出磁力。认不出 infohash 的条目丢掉。"""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    root = ET.fromstring(payload)
    found = []
    for item in root.iter("item"):
        title = _text(item, "title")
        description = _text(item, "description")
        magnet = ""
        size = 0
        enclosure = item.find("enclosure")
        if enclosure is not None:
            magnet = enclosure.attrib.get("url") or ""
            # 花园每条都写 length="1"，那不是资源字节数。
            length = _int(enclosure.attrib.get("length"))
            if length > 1:
                size = length
        if not magnet:
            matched = _BTIH.search(description)
            magnet = f"magnet:?xt=urn:btih:{matched.group(1)}" if matched else ""
        infohash = _infohash(magnet)
        if not infohash:
            continue
        if not size:
            size = _size_in_text(description)
        found.append(Torrent(
            title=title,
            infohash=infohash,
            magnet=magnet,
            size=size,
            published=_published(_text(item, "pubDate")),
        ))
    return found


def select_shows(
    shows: list[Show],
    entries_of: Callable[[Show], list[Torrent]],
    options: SearchOptions,
    now: datetime,
) -> tuple[list[Pick], list[dict]]:
    """每部剧、每一集只留分数最高的一条。"""
    picks = []
    notes = []
    for show in shows:
        chosen, dropped = select_one(show, entries_of(show), options, now)
        picks.extend(chosen)
        notes.extend(dropped)
    return picks, notes


def select_one(
    show: Show,
    torrents: list[Torrent],
    options: SearchOptions,
    now: datetime,
) -> tuple[list[Pick], list[dict]]:
    """对一部剧打分。"""
    best: dict[tuple[int, int], Pick] = {}
    packs: dict[tuple[int, int], Pick] = {}
    notes = []
    for torrent in torrents:
        score, reason = score_torrent(show, torrent, options, now)
        if score is None:
            notes.append({"show": show.keyword, "title": torrent.title, "reason": reason})
            continue
        parsed = parse_episode(torrent.title)
        if parsed is None:
            pack = parse_episode_range(torrent.title)
            if pack is None:
                head = _head_episode(torrent.title)
                if head and not _NOT_EPISODE_PACK.search(torrent.title or ""):
                    # 集数粘在标题末尾（如「…传说04」），按单集收。
                    stated = explicit_season(torrent.title)
                    season = stated or int(show.season or 1)
                    if not stated and head:
                        r_season, r_ep = _resolve_absolute_episode(show, 1, head, options)
                        if r_season != 1:
                            season, head = r_season, r_ep
                    elif stated and stated >= 2 and head:
                        season, head = _resolve_reverse_season(show, season, head, options)
                    if _season_mismatch(show, season, options):
                        notes.append({"show": show.keyword, "title": torrent.title, "reason": "季数不对"})
                        continue
                    progress = options.bounds_of(show, season) if options.bounds_of else None
                    if progress is not None:
                        count, last_aired = progress
                        if count and head > count:
                            notes.append({"show": show.keyword, "title": torrent.title, "reason": "超出季集数"})
                            continue
                        if show.airing and last_aired is not None and head > last_aired:
                            notes.append({"show": show.keyword, "title": torrent.title, "reason": "尚未播出"})
                            continue
                    pick = Pick(show.keyword, season, head, torrent, score)
                    current = best.get((season, head))
                    if current is None or _better(pick, current):
                        best[(season, head)] = pick
                    continue
                # 标题里没有集数标记的整季包：包里每一集的文件名带集数，整理时再拆。
                if _is_season_pack(torrent.title) or _is_big_pack(torrent, options):
                    if not options.allow_batch:
                        notes.append({"show": show.keyword, "title": torrent.title, "reason": "合集"})
                        continue
                    stated = explicit_season(torrent.title)
                    season = stated or _pack_default_season(show, torrent.title)
                    if _season_mismatch(show, season, options):
                        notes.append({"show": show.keyword, "title": torrent.title, "reason": "季数不对"})
                        continue
                    pick = Pick(show.keyword, season, 0, torrent, score, pack=(0, 0))
                    current = packs.get((season, 0))
                    if current is None or _better(pick, current):
                        packs[(season, 0)] = pick
                    continue
                notes.append({"show": show.keyword, "title": torrent.title, "reason": "集数不确定"})
                continue
            # 整包：01-12 这种。范围包要先认季，再看是不是这一季的。
            first, second = pack
            stated = explicit_season(torrent.title)
            season = stated or _pack_default_season(show, torrent.title)
            if (not stated or season == 1) and first > 0 and second >= first:
                r_s1, r_e1 = _resolve_absolute_episode(show, season, first, options)
                r_s2, r_e2 = _resolve_absolute_episode(show, season, second, options)
                if r_s1 == r_s2 and r_s1 != season:
                    season, first, second = r_s1, r_e1, r_e2
            elif season >= 2 and first > 0 and second >= first:
                r_s1, r_e1 = _resolve_reverse_season(show, season, first, options)
                r_s2, r_e2 = _resolve_reverse_season(show, season, second, options)
                if r_s1 == 1 and r_s2 == 1 and r_e2 >= r_e1:
                    season, first, second = 1, r_e1, r_e2
            if _season_mismatch(show, season, options):
                notes.append({"show": show.keyword, "title": torrent.title, "reason": "季数不对"})
                continue
            progress = options.bounds_of(show, season) if options.bounds_of else None
            if progress is not None:
                count, last_aired = progress
                if count and second > count:
                    notes.append({"show": show.keyword, "title": torrent.title, "reason": "超出季集数"})
                    continue
                if show.airing and last_aired is not None and first > last_aired:
                    notes.append({"show": show.keyword, "title": torrent.title, "reason": "尚未播出"})
                    continue
            pick = Pick(show.keyword, season, first, torrent, score, pack=(first, second))
            current = packs.get((season, first))
            if current is None or _better(pick, current):
                packs[(season, first)] = pick
            continue
        season, episode = parsed
        if season == 1 and episode > 0:
            season, episode = _resolve_absolute_episode(show, season, episode, options)
        elif season >= 2 and episode > 0:
            season, episode = _resolve_reverse_season(show, season, episode, options)
        if _season_mismatch(show, season, options):
            notes.append({"show": show.keyword, "title": torrent.title, "reason": "季数不对"})
            continue
        progress = options.bounds_of(show, season) if options.bounds_of else None
        if progress is not None:
            count, last_aired = progress
            if count and episode > count:
                notes.append({"show": show.keyword, "title": torrent.title, "reason": "超出季集数"})
                continue
            if show.airing and last_aired is not None and episode > last_aired:
                notes.append({"show": show.keyword, "title": torrent.title, "reason": "尚未播出"})
                continue
        pick = Pick(show.keyword, season, episode, torrent, score)
        current = best.get((season, episode))
        if current is None or _better(pick, current):
            best[(season, episode)] = pick
    kept_packs: list[Pick] = []
    # 先过滤掉已被单集完整覆盖的区间整包（如 01-12 全部单集都已命中时，不再白花配额下整包）
    range_seasons: set[int] = set()
    for pick in packs.values():
        if pick.pack and pick.pack != (0, 0):
            first, second = pick.pack
            if all((pick.season, ep) in best for ep in range(first, second + 1)):
                notes.append({"show": show.keyword, "title": pick.torrent.title, "reason": "单集已齐，跳过整包"})
                continue
            range_seasons.add(pick.season)
            kept_packs.append(pick)
    # 无集号整季包（pack=(0, 0)）：同季已有区间整包或已有 ≥6 集单集时跳过，避免一季下多遍
    for pick in packs.values():
        if pick.pack == (0, 0):
            season_singles = sum(1 for (s, _e) in best if s == pick.season)
            if pick.season in range_seasons or season_singles >= 6:
                notes.append({"show": show.keyword, "title": pick.torrent.title, "reason": "已有单集或区间包，跳过全集包"})
                continue
            kept_packs.append(pick)
    return [*list(best.values()), *kept_packs], notes


def score_torrent(
    show: Show,
    torrent: Torrent,
    options: SearchOptions,
    now: datetime,
) -> tuple[int | None, str]:
    """返回分数。被丢掉时分数为空，并给出原因。"""
    title = torrent.title or ""
    if not title_matches(title, show):
        return None, "标题对不上"
    if _is_non_episode_media(title):
        return None, "非正片/广告"
    if _FOREIGN_SUB_RE.search(title) and not _CN_SUB_RE.search(title):
        return None, "外语字幕"
    if options.require_sub and _RAW.search(title):
        return None, "生肉"
    floor = _floor_height(options.resolution)
    height = _title_height(title)
    if floor >= 2160 and (height is None or height < floor):
        return None, "4K"
    if height is not None and height < floor:
        return None, "分辨率不足"
    if not options.allow_batch and _is_batch(title):
        return None, "合集"
    if torrent.published is not None and _too_old(torrent.published, now, options.lookback_hours):
        return None, "超出回溯时间"
    if torrent.size:
        reason = _size_gate(title, torrent.size, options)
        if reason:
            return None, reason
    score = 0
    groups = [*show.groups, *options.fansub_prefer]
    if any(group and group.casefold() in title.casefold() for group in groups):
        score += 100
    if height is not None and height == floor:
        score += 40
    if re.search(r"简体|简中|CHS|\bGB\b", title, re.IGNORECASE):
        score += 30
    elif "简繁" in title:
        score += 10
    elif re.search(r"繁体|CHT|BIG5", title, re.IGNORECASE):
        score += 5
    if "外挂" in title:
        # 外挂字幕能单独挂到 Emby 旁边，内封的做不到，同条件下优先外挂。
        score += 25
    return score, ""


# 标题里没有集数、但明显是整季/全集的包。OVA、特典、剧场版、SP 不是正片，不要收。
_SEASON_PACK_WORDS = (
    "全集", "合集", "整季", "全季", "完结", "完結", "complete", "collection",
    "bdrip", "bdr rip", "bd-box", "bdbox", "tv全集", "season",
)
_NOT_EPISODE_PACK = re.compile(
    r"OVA|OAD|特典|剧场版|劇場版|电影版|電影版|(?:^|[\s\[【(])(?:电影|電影)(?=[\s\]】)]|$)"
    r"|\b(?:SP\d*|Movie|Eiga)\b|预告|預告|片頭|片尾|NCOP|NCED",
    re.IGNORECASE,
)


def _show_season_caps(show: Show, caps: dict) -> dict[int, int]:
    """提取该番剧各季集数上限 {season: total}（优先精确匹配 keyword，其次别名忽略大小写匹配）。"""
    if not caps:
        return {}
    exact: dict[int, int] = {}
    for (name, number), total in caps.items():
        try:
            sn = int(number)
            sz = int(total)
        except (TypeError, ValueError):
            continue
        if sn <= 0 or sz <= 0:
            continue
        if name == show.keyword:
            exact[sn] = sz
    if exact:
        return exact
    folded = {
        n.strip().casefold()
        for n in [show.keyword, *(show.aliases or ())]
        if n and n.strip()
    }
    matched: dict[int, int] = {}
    for (name, number), total in caps.items():
        try:
            sn = int(number)
            sz = int(total)
        except (TypeError, ValueError):
            continue
        if sn <= 0 or sz <= 0:
            continue
        if str(name or "").strip().casefold() in folded:
            matched[sn] = sz
    return matched


def _resolve_absolute_episode(show: Show, season: int, episode: int, options: SearchOptions) -> tuple[int, int]:
    """正向跨季换算：当种子未显式声明 S2+（默认/写 S1）且集号超过 S1 上限时，按 season_caps 换算为 (目标季, 季内集号)。

    例：我推的孩子 S1=11, S2=13；绝对集号 12 -> (2, 1)，区间 12-24 -> S02E01-S02E13。
    安全边界：
    - 仅在 season == 1 且 episode > s1_cap 时触发；
    - 必须从第 1 季起连续具备各季集数上限，缺前置季时不猜测。
    """
    if season != 1 or episode <= 0 or not options.season_caps:
        return season, episode
    mapping = _show_season_caps(show, options.season_caps)
    s1_cap = mapping.get(1)
    if not s1_cap or episode <= s1_cap:
        return season, episode
    total = 0
    expected = 1
    for sn in sorted(mapping):
        if sn != expected:
            return season, episode
        size = mapping[sn]
        if total < episode <= total + size:
            return sn, episode - total
        total += size
        expected += 1
    return season, episode


def _resolve_reverse_season(show: Show, season: int, episode: int, options: SearchOptions) -> tuple[int, int]:
    """反向跨季折算：TMDB 单季大合集（订阅 S1）遇到字幕组标 S02/S03/S04 的种子时，
    按 TMDB 官方 Seasons 偏移表折算回 Season 01 绝对集号，杜绝双重叠加。

    例：Re:0 S2=(offset=25, count=25)：
    - `S02E01`（1<=1<=25）-> `(1, 26)`
    - `S02E26`（25<26<=50，字幕组已写绝对集号）-> `(1, 26)`（绝不错误叠加成 51）
    """
    if int(show.season or 0) != 1 or season < 2 or episode <= 0 or not options.reverse_season_offsets:
        return season, episode
    if options.season_caps and season in _show_season_caps(show, options.season_caps):
        return season, episode
    entry = options.reverse_season_offsets.get((show.keyword, season))
    if entry is None:
        folded = {n.strip().casefold() for n in [show.keyword, *(show.aliases or ())] if n and n.strip()}
        for (name, sn), val in options.reverse_season_offsets.items():
            if int(sn) == season and str(name or "").strip().casefold() in folded:
                entry = val
                break
    if not entry or len(entry) < 2:
        return season, episode
    offset, count = int(entry[0]), int(entry[1])
    if offset <= 0 or count <= 0:
        return season, episode
    if 1 <= episode <= count:
        return 1, offset + episode
    if offset < episode <= offset + count:
        return 1, episode
    return season, episode


def _season_mismatch(show: Show, season: int, options: SearchOptions) -> bool:
    """判断种子季号是否与订阅季号冲突。

    兼容「TMDB 单季大合集」场景（如 Re:0 S1=85 集、租借女友 S1=60 集、更衣人偶 S1=24 集）：
    当且仅当订阅 S1、种子为 S2+、TMDB S1 总集数 >= 24、TMDB 不存在该季（bounds_of(show, season) is None），
    且订阅本身未将该季拆分进 season_caps（避免抢走分季订阅的 S2/S3，如我推的孩子）时放行。
    """
    if not show.season or season == show.season:
        return False
    if show.season == 1 and season >= 2 and options.bounds_of is not None:
        if options.season_caps:
            caps_map = _show_season_caps(show, options.season_caps)
            if season in caps_map:
                return True
        s1_bounds = options.bounds_of(show, 1)
        if s1_bounds is not None and (s1_bounds[0] or 0) >= 24:
            if options.bounds_of(show, season) is None:
                return False
    return True


def _pack_default_season(show: Show, title: str) -> int:
    """无明确季标记的整包默认归第 1 季；仅当靠续作专属别名（extra_aliases）命中时才沿用订阅季号。"""
    if not show.season or show.season <= 1:
        return 1
    if show.extra_aliases and not title_matches(title, Show(keyword=show.keyword, aliases=list(show.aliases or ()))):
        return int(show.season)
    return 1


# 标题第一段末尾粘着的集数，如「…于是10年后我成为了传说04」；前面不能紧贴英文字母（避免把 MP4/x264/HEVC10 尾数当集数）。
_HEAD_EPISODE = re.compile(r"(?<![0-9A-Za-z])(\d{1,2})\s*$")


def _head_episode(title: str) -> int:
    """标题第一段末尾的集数。认不出就返回 0。"""
    head = (title or "").split("|")[0]
    head = re.sub(r"[\[\]【】()（）]", " ", head).strip()
    if re.search(r"(?:season|vol(?:ume)?|第)\s*\.?\s*\d{1,2}\s*$", head, re.IGNORECASE):
        return 0
    matched = _HEAD_EPISODE.search(head)
    if not matched:
        return 0
    number = int(matched.group(1))
    return number if 0 < number < 100 else 0


def _is_season_pack(title: str) -> bool:
    """标题里没有集数标记、但像是整季包的种子。"""
    text = title or ""
    if _NOT_EPISODE_PACK.search(text):
        return False
    lowered = text.lower()
    return any(word in lowered for word in _SEASON_PACK_WORDS)


def _is_batch(title: str) -> bool:
    """合集关键词或升序集数范围。_BATCH 只做粗筛，范围要比大小，86 - 01 这种单集标题不能丢。"""
    if not _BATCH.search(title):
        return False
    return bool(_BATCH_KEYWORDS.search(title)) or _has_episode_range(title)


# 集数不明的整包写法。用来判断「这一整包」而不是单集。
_WHOLE_PACK_WORDS = (
    "全集", "合集", "整季", "全季", "完结", "完結", "complete", "collection",
    "tv全集", "bd-box", "bdbox", "bd box", "全合集",
)


def _pack_episode_count(title: str) -> int:
    """整包覆盖的集数。认不出返回 0。"""
    span = parse_episode_range(title)
    if not span:
        return 0
    first, second = span
    return second - first + 1


def _is_whole_pack(title: str) -> bool:
    """集数不明的整包：全集、合集、BD-BOX 这类。剧场版合集不算。"""
    text = title or ""
    if _NOT_EPISODE_PACK.search(text):
        return False
    lowered = text.lower()
    return any(word in lowered for word in _WHOLE_PACK_WORDS)


def _is_big_pack(torrent: Torrent, options: SearchOptions) -> bool:
    """大到不可能是一集、又不像特别篇的，当成整季包。

    花园里很多蓝光合集标题里既没有集数范围也没有「全集」字样，
    只有体积大得离谱；这种以前会被当成单集丢掉。
    """
    if not torrent.size:
        return False
    if torrent.size <= options.max_episode_gb * 1024 ** 3:
        return False
    return not _NOT_EPISODE_PACK.search(torrent.title or "")


def _size_gate(title: str, size: int, options: SearchOptions) -> str:
    """按整包还是单集判断体积。整包看单集体积，另外还有整体上限。

    蓝光大包整体能有几十上百 G，按单集算才不会误判成体积过大。
    """
    # 已明确识别为单集时，绝不走整包除法（防止「番名 3 - 12」等被拆算为多集整包）
    is_single_episode = parse_episode(title) is not None
    count = 0 if is_single_episode else _pack_episode_count(title)
    if count:
        per = size / count
        # 整包的下限放宽一半：包里每一集本来就比单集下载小一点
        floor = max(options.min_episode_mb // 2, min(options.min_episode_mb, 10)) * 1024 * 1024
        if per < floor:
            return "单集体积过小"
        if per > options.max_episode_gb * 1024 ** 3:
            return "单集体积过大"
        if options.max_pack_gb and size > options.max_pack_gb * 1024 ** 3:
            return "整包体积过大"
        return ""
    if not is_single_episode and _is_whole_pack(title):
        # 集数不明，只看整体上限；单集体积等拆包时再看
        if options.max_pack_gb and size > options.max_pack_gb * 1024 ** 3:
            return "整包体积过大"
        return ""
    if size < options.min_episode_mb * 1024 * 1024:
        return "体积过小"
    if size > options.max_episode_gb * 1024 ** 3:
        if is_single_episode:
            # 明确写着是第几集：按单集上限
            return "体积过大"
        # 大到不可能是一集、又不像特别篇的，当成整季包收下：
        # 整理时按包内文件的集数拆开，拆不开就当单集处理。
        if _NOT_EPISODE_PACK.search(title or ""):
            return "体积过大"
        if options.max_pack_gb and size > options.max_pack_gb * 1024 ** 3:
            return "整包体积过大"
        return ""
    return ""


def _floor_height(resolution: str) -> int:
    """配置写的是下限。1080 收 1080 和 4K。写成 4k 时只收 4K。"""
    text = (resolution or "1080").strip().lower().replace(" ", "")
    if text in {"4k", "2160", "2160p", "uhd"}:
        return 2160
    matched = re.search(r"(\d{3,4})", text)
    if matched:
        return int(matched.group(1))
    return 1080


def _title_height(title: str) -> int | None:
    """标题里最高的分辨率。没写分辨率时返回空，1080 下限不因此丢掉。"""
    found = [height for height, pattern in _RES_MARKS if pattern.search(title or "")]
    if not found:
        return None
    return max(found)


def _better(candidate: Pick, current: Pick) -> bool:
    if candidate.score != current.score:
        return candidate.score > current.score
    left = candidate.torrent.published or datetime.min.replace(tzinfo=timezone.utc)
    right = current.torrent.published or datetime.min.replace(tzinfo=timezone.utc)
    if left != right:
        return left > right
    return candidate.torrent.size > current.torrent.size


def _too_old(published: datetime, now: datetime, hours: int) -> bool:
    left = published if published.tzinfo else published.replace(tzinfo=timezone.utc)
    right = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return (right - left).total_seconds() > hours * 3600


def _infohash(magnet: str) -> str:
    """40 位 hex 直接小写。32 位 base32 先解码成 20 字节再转 hex。"""
    matched = _BTIH.search(magnet or "")
    if not matched:
        return ""
    token = matched.group(1)
    if len(token) == 40:
        return token.lower()
    try:
        raw = base64.b32decode(token.upper())
    except Exception:
        return ""
    if len(raw) != 20:
        return ""
    return raw.hex()


def _published(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None


def parse_list_sizes(payload: bytes | str) -> dict[str, int]:
    """从列表页表格读出体积。键是 40 位 infohash，值是字节。"""
    if isinstance(payload, bytes):
        text = payload.decode("utf-8", "replace")
    else:
        text = payload or ""
    found: dict[str, int] = {}
    for row in _ROW.findall(text):
        infohash = _infohash(row)
        cell = _SIZE_CELL.search(row)
        if not infohash or cell is None:
            continue
        found[infohash] = _to_bytes(cell.group(1), cell.group(2))
    return found


def merge_sizes(torrents: list[Torrent], sizes: dict[str, int]) -> list[Torrent]:
    """只补还没有体积的条目。"""
    for torrent in torrents:
        if not torrent.size:
            torrent.size = int(sizes.get(torrent.infohash) or 0)
    return torrents


def _size_in_text(value: str) -> int:
    """优先认 File size / 文件大小。否则取正文里最大的一个体积，忽略码率。"""
    text = value or ""
    labeled = _LABELED_SIZE.search(text)
    if labeled:
        return _to_bytes(labeled.group(1), labeled.group(2))
    best = 0
    for matched in _SIZE.finditer(text):
        best = max(best, _to_bytes(matched.group(1), matched.group(2)))
    return best


def _to_bytes(number: str, unit: str) -> int:
    scale = _UNIT[unit.upper()]
    return int(round(float(number) * scale))


def _text(item: ET.Element, tag: str) -> str:
    node = item.find(tag)
    return (node.text or "").strip() if node is not None and node.text else ""


def _int(value: str | None) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0
