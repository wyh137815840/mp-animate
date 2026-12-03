"""多站点番剧磁力并发聚合引擎（纯 HTTP，无浏览器依赖，自带单站熔断器）。

优先级分层（经 Unraid 代理实测）：
- Tier 1a: AnimeGarden JSON API (api.animes.garden) — 0.2~0.6s，聚合四大站，直出精确字节体积 + magnet
- Tier 1b: Mikan Project RSS (mikanani.me / mikanime.tv) — 0.7~1.1s，一手字幕组首发，直出 40位 hash + 精确字节体积
- Tier 2 : Nyaa RSS (nyaa.si) — 0.6~0.9s，蓝光 BDRip 合集与罗马字别名强，直出 infoHash + 可读体积
- Tier 3 : AcgnX RSS (share.acgnx.se) + DMHY RSS (share.dmhy.org / dmhy.anoneko.com) — 兜底镜像源
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import httpx

_PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
if "anime115" not in sys.modules:
    import types

    _pkg = types.ModuleType("anime115")
    _pkg.__path__ = [str(_PLUGIN_ROOT)]
    _pkg.__package__ = "anime115"
    sys.modules["anime115"] = _pkg

from anime115.anime_dmhy import (  # noqa: E402
    Torrent,
    _infohash,
    _published,
    _size_in_text,
    _to_bytes,
    parse_rss as parse_dmhy_rss,
)
from anime115.anime_names import Show, _fold_name  # noqa: E402

log = logging.getLogger("anime115.sources")

_HEX40 = re.compile(r"\b([0-9a-fA-F]{40})\b")
_SIZE_TOKEN = re.compile(r"(\d+(?:\.\d+)?)\s*(KiB|MiB|GiB|KB|MB|GB|TiB|TB)", re.IGNORECASE)
_CN_TZ = timezone(timedelta(hours=8))
_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Anime115-Standalone/2.0"


def parse_anime_garden_json(payload: dict | list) -> list[Torrent]:
    """解析 api.animes.garden/resources 返回的 JSON。"""
    if isinstance(payload, dict):
        rows = payload.get("resources") or payload.get("data") or []
    elif isinstance(payload, list):
        rows = payload
    else:
        return []
    found: list[Torrent] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = str(row.get("title") or "").strip()
        magnet = str(row.get("magnet") or "").strip()
        infohash = _infohash(magnet)
        if not title or not infohash:
            continue
        try:
            size = int(row.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        pub = _parse_iso_dt(str(row.get("createdAt") or ""))
        found.append(Torrent(title=title, infohash=infohash, magnet=magnet, size=max(0, size), published=pub))
    return found


def parse_mikan_rss(xml_bytes: bytes | str) -> list[Torrent]:
    """解析 mikanani.me / mikanime.tv 的搜索 RSS。"""
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8")
    root = ET.fromstring(xml_bytes)
    found: list[Torrent] = []
    for item in root.iter("item"):
        title = _child_text(item, "title")
        link = _child_text(item, "link")
        enclosure = item.find("enclosure")
        enc_url = enclosure.attrib.get("url", "") if enclosure is not None else ""
        enc_len = _safe_int(enclosure.attrib.get("length")) if enclosure is not None else 0

        # Mikan 命名空间扩展节点 <torrent><contentLength> / <pubDate>
        ns_len = 0
        ns_pub: datetime | None = None
        for child in item:
            local = _local_tag(child.tag)
            if local == "torrent":
                for sub in child:
                    sub_tag = _local_tag(sub.tag)
                    if sub_tag == "contentLength":
                        ns_len = _safe_int(sub.text)
                    elif sub_tag == "pubDate" and sub.text:
                        ns_pub = _parse_iso_dt(sub.text.strip(), default_tz=_CN_TZ)

        ih = ""
        for text in (enc_url, link):
            if "btih:" in text.lower():
                ih = _infohash(text)
                if ih:
                    break
            matched = _HEX40.search(text or "")
            if matched:
                ih = matched.group(1).lower()
                break
        if not title or not ih:
            continue
        magnet = enc_url if enc_url.startswith("magnet:") else f"magnet:?xt=urn:btih:{ih}"
        size = enc_len if enc_len > 1 else ns_len
        pub = ns_pub or _published(_child_text(item, "pubDate"))
        found.append(Torrent(title=title, infohash=ih, magnet=magnet, size=max(0, size), published=pub))
    return found


def parse_nyaa_rss(xml_bytes: bytes | str) -> list[Torrent]:
    """解析 nyaa.si 的搜索 RSS（含 <nyaa:infoHash> 与 <nyaa:size>）。"""
    if isinstance(xml_bytes, str):
        xml_bytes = xml_bytes.encode("utf-8")
    root = ET.fromstring(xml_bytes)
    found: list[Torrent] = []
    for item in root.iter("item"):
        title = _child_text(item, "title")
        pub = _published(_child_text(item, "pubDate"))
        ih = ""
        size = 0
        for child in item:
            local = _local_tag(child.tag)
            if local == "infoHash" and child.text:
                cand = child.text.strip().lower()
                if len(cand) == 40:
                    ih = cand
            elif local == "size" and child.text:
                size = _parse_human_size(child.text)
        if not title or not ih:
            continue
        magnet = f"magnet:?xt=urn:btih:{ih}"
        found.append(Torrent(title=title, infohash=ih, magnet=magnet, size=size, published=pub))
    return found


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def merge_torrents(batches: list[list[Torrent]]) -> list[Torrent]:
    """按 infohash 去重合并多源结果；统一 published 为 UTC aware 时间防多源比较报错，缺 size/published 自动补齐。"""
    by_hash: dict[str, Torrent] = {}
    order: list[str] = []
    for batch in batches:
        for item in batch or []:
            ih = (item.infohash or "").lower()
            if not ih:
                continue
            pub = _ensure_utc(item.published)
            existing = by_hash.get(ih)
            if existing is None:
                by_hash[ih] = Torrent(
                    title=item.title,
                    infohash=ih,
                    magnet=item.magnet,
                    size=item.size,
                    published=pub,
                )
                order.append(ih)
            else:
                if not existing.size and item.size:
                    existing.size = item.size
                if existing.published is None and pub is not None:
                    existing.published = pub
    return [by_hash[ih] for ih in order]


class CircuitBreaker:
    """单站点连续失败熔断器：连续失败 >= threshold 次冷却 cooldown 秒，不拖慢整体响应。"""

    def __init__(self, threshold: int = 2, cooldown: float = 300.0, known_names: list[str] | None = None):
        self.threshold = threshold
        self.cooldown = cooldown
        self._known_names: list[str] = [str(n).strip() for n in (known_names or ()) if str(n).strip()]
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}
        self._ok_count: dict[str, int] = {}
        self._err_count: dict[str, int] = {}
        self._last_error: dict[str, str] = {}

    def allow(self, name: str) -> bool:
        with self._lock:
            until = self._open_until.get(name, 0.0)
            return time.monotonic() >= until

    def record_ok(self, name: str) -> None:
        with self._lock:
            self._failures[name] = 0
            self._open_until.pop(name, None)
            self._ok_count[name] = self._ok_count.get(name, 0) + 1

    def record_failure(self, name: str, err: str) -> None:
        with self._lock:
            cnt = self._failures.get(name, 0) + 1
            self._failures[name] = cnt
            self._err_count[name] = self._err_count.get(name, 0) + 1
            self._last_error[name] = err
            if cnt >= self.threshold:
                self._open_until[name] = time.monotonic() + self.cooldown
                log.warning("磁力源 [%s] 连续失败 %d 次，熔断冷却 %ds（%s）", name, cnt, int(self.cooldown), err)

    def snapshot(self) -> dict[str, dict]:
        now = time.monotonic()
        with self._lock:
            seen_names = set(self._ok_count) | set(self._err_count) | set(self._open_until)
            ordered = list(self._known_names) + sorted(seen_names - set(self._known_names))
            return {
                n: {
                    "ok": self._ok_count.get(n, 0),
                    "errors": self._err_count.get(n, 0),
                    "cooling_seconds": max(0, int(self._open_until.get(n, 0.0) - now)),
                    "last_error": self._last_error.get(n, ""),
                }
                for n in ordered
            }


class MultiSourceAggregator:
    """高速多站点磁力搜索器。"""

    def __init__(
        self,
        sources: list[str] | None = None,
        proxy: str = "",
        timeout: float = 12.0,
        http_client: httpx.Client | None = None,
    ):
        self.sources = [s.lower().strip() for s in (sources or ["anime_garden", "mikan", "nyaa", "acgnx", "dmhy"]) if s.strip()]
        self.proxy = _normalize_proxy(proxy)
        self.breaker = CircuitBreaker(threshold=2, cooldown=300.0, known_names=self.sources)
        self._owns_client = http_client is None
        self.http = http_client or httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            proxy=self.proxy or None,
            headers={"User-Agent": _UA},
        )

    def close(self) -> None:
        if self._owns_client:
            try:
                self.http.close()
            except Exception:
                pass

    def fetch_provider(self, provider: str, keyword: str, page: int = 1) -> list[Torrent]:
        if not keyword or not self.breaker.allow(provider):
            return []
        if page > 1 and provider != "anime_garden":
            return []
        try:
            items = self._dispatch(provider, keyword, page=page)
            self.breaker.record_ok(provider)
            return items
        except Exception as exc:
            self.breaker.record_failure(provider, f"{type(exc).__name__}: {exc}")
            return []

    def _dispatch(self, provider: str, keyword: str, page: int = 1) -> list[Torrent]:
        if provider == "anime_garden":
            resp = self.http.get(
                "https://api.animes.garden/resources",
                params={"search": keyword, "page": max(1, int(page)), "pageSize": 100},
            )
            resp.raise_for_status()
            return parse_anime_garden_json(resp.json())

        if provider == "mikan":
            last_exc: Exception | None = None
            for host in ("https://mikanani.me", "https://mikanime.tv"):
                try:
                    resp = self.http.get(f"{host}/RSS/Search", params={"searchstr": keyword})
                    resp.raise_for_status()
                    return parse_mikan_rss(resp.content)
                except Exception as exc:
                    last_exc = exc
            if last_exc:
                raise last_exc
            return []

        if provider == "nyaa":
            resp = self.http.get("https://nyaa.si/", params={"page": "rss", "c": "1_0", "f": "0", "q": keyword})
            resp.raise_for_status()
            return parse_nyaa_rss(resp.content)

        if provider == "acgnx":
            last_exc = None
            for host in ("https://share.acgnx.se", "https://www.acgnx.se"):
                try:
                    resp = self.http.get(f"{host}/rss.xml", params={"keyword": keyword})
                    resp.raise_for_status()
                    return parse_dmhy_rss(resp.content)
                except Exception as exc:
                    last_exc = exc
            if last_exc:
                raise last_exc
            return []

        if provider == "dmhy":
            last_exc = None
            for host in ("https://share.dmhy.org", "https://dmhy.anoneko.com"):
                try:
                    resp = self.http.get(f"{host}/topics/rss/sort_id/2/rss.xml", params={"keyword": keyword})
                    resp.raise_for_status()
                    return parse_dmhy_rss(resp.content)
                except Exception as exc:
                    last_exc = exc
            if last_exc:
                raise last_exc
            return []

        return []

    def search_show(self, show: Show, cancel: threading.Event | None = None) -> list[Torrent]:
        """针对一部番剧执行分层并发搜索：
        1. 先用主关键词并发查一级源（anime_garden + mikan），实测 < 1 秒拿齐带精确字节数的候选；
        2. 若命中不足 3 条，再用短标题 / 罗马字英文别名补充查询一级源 + 二三级源（nyaa / acgnx / dmhy）。
        """
        if cancel is not None and cancel.is_set():
            return []
        tier1 = [s for s in self.sources if s in {"anime_garden", "mikan"}]
        tier_backup = [s for s in self.sources if s not in {"anime_garden", "mikan"}]
        primary = tier1 or self.sources[:2]

        batches: list[list[Torrent]] = []
        batches.extend(self._query_parallel(primary, [show.keyword]))
        merged = merge_torrents(batches)

        if len(merged) < 3 and not (cancel is not None and cancel.is_set()):
            extra_keywords = _short_keywords(show) + _search_aliases(show)
            # Nyaa 对罗马字/英文别名命中极高，优先将原词和罗马字词一起送入二级源
            if extra_keywords:
                batches.extend(self._query_parallel(primary, extra_keywords[:3]))
                merged = merge_torrents(batches)
            if len(merged) < 3 and tier_backup and not (cancel is not None and cancel.is_set()):
                all_kw = [show.keyword, *extra_keywords[:2]]
                batches.extend(self._query_parallel(tier_backup, all_kw))
                merged = merge_torrents(batches)
        return merged

    def search_missing(
        self,
        show: Show,
        missing_episodes: list[int],
        cancel: threading.Event | None = None,
    ) -> list[Torrent]:
        """缺集定向深度检索（突破第 1 页 100 条与一级源短路限制）：
        - 缺 1~4 集：构造精确集号查询词（中文短名 + 罗马音 + SxxExx），并发强打全部已启用 5 源；
        - 缺 ≥5 集或整季缺失：构造季度/合集/BDRip 查询词，对 anime_garden 深度翻页（page 1~2）+ 强打 Nyaa/DMHY/AcgnX 合集。
        """
        if cancel is not None and cancel.is_set():
            return []

        short_cn = (_short_keywords(show) or [show.keyword])[0]
        aliases = _search_aliases(show)
        romaji = next((a for a in aliases if a.isascii()), "")
        season = int(getattr(show, "season", 0) or 1)
        all_providers = list(self.sources)
        batch_providers = [p for p in all_providers if p in {"anime_garden", "nyaa", "dmhy", "acgnx"}] or all_providers

        tasks: list[tuple[str, str, int]] = []
        seen_task: set[tuple[str, str, int]] = set()

        def add_task(prov: str, kw: str, page: int = 1) -> None:
            k = (prov, (kw or "").strip(), int(page))
            if k[1] and k not in seen_task and self.breaker.allow(prov):
                seen_task.add(k)
                tasks.append(k)

        eps = sorted({int(e) for e in (missing_episodes or []) if int(e) > 0})
        if 1 <= len(eps) <= 4:
            for ep in eps:
                for p in all_providers:
                    if p == "nyaa" and romaji:
                        add_task(p, f"{romaji} {ep:02d}")
                        if season >= 2:
                            add_task(p, f"{romaji} S{season:02d}E{ep:02d}")
                    else:
                        add_task(p, f"{short_cn} {ep:02d}")
                        if season >= 2 and p == "anime_garden":
                            add_task(p, f"{short_cn} S{season:02d}E{ep:02d}")
            # 同时补一条合集查询，防止老番单集磁力已绝种、只有整季合集存活
            for p in batch_providers:
                if p == "nyaa" and romaji:
                    add_task(p, f"{romaji} BDRip")
                else:
                    add_task(p, f"{short_cn} 合集")
        else:
            # 大片缺集 / 整季缺失：深翻 anime_garden + 全 5 源合集/季度词（含 S01 / 第一季，防续作刷屏淹没老番第 1 季）
            cn_season_word = {1: "第一季", 2: "第二季", 3: "第三季", 4: "第四季", 5: "第五季"}.get(season, f"第{season}季")
            if "anime_garden" in all_providers:
                add_task("anime_garden", show.keyword, 1)
                add_task("anime_garden", show.keyword, 2)
                add_task("anime_garden", f"{short_cn} 合集", 1)
                add_task("anime_garden", f"{short_cn} S{season:02d}", 1)
                add_task("anime_garden", f"{short_cn} {cn_season_word}", 1)
                if romaji:
                    add_task("anime_garden", f"{romaji} S{season:02d}", 1)
            for p in all_providers:
                if p == "anime_garden":
                    continue
                if p == "nyaa":
                    if romaji:
                        add_task(p, f"{romaji} S{season:02d}")
                        add_task(p, f"{romaji} BDRip")
                    else:
                        add_task(p, show.keyword)
                else:
                    add_task(p, f"{short_cn} 合集")
                    add_task(p, f"{short_cn} {cn_season_word}")
                    if season == 1:
                        add_task(p, f"{short_cn} S01")
                    else:
                        add_task(p, f"{short_cn} 第{season}季")

        if not tasks:
            return []
        batches: list[list[Torrent]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(tasks))) as pool:
            futs = [pool.submit(self.fetch_provider, p, kw, pg) for p, kw, pg in tasks]
            for fut in concurrent.futures.as_completed(futs):
                if cancel is not None and cancel.is_set():
                    break
                try:
                    batches.append(fut.result())
                except Exception:
                    continue
        return merge_torrents(batches)

    def _query_parallel(self, providers: list[str], keywords: list[str]) -> list[list[Torrent]]:
        tasks = [(p, kw) for p in providers for kw in keywords if kw and self.breaker.allow(p)]
        if not tasks:
            return []
        if len(tasks) == 1:
            p, kw = tasks[0]
            return [self.fetch_provider(p, kw)]
        results: list[list[Torrent]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(tasks))) as pool:
            futures = [pool.submit(self.fetch_provider, p, kw) for p, kw in tasks]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    results.append(fut.result())
                except Exception:
                    continue
        return results


# 修正上面拼写：在类方法内不留语法瑕疵
def _short_keywords(show: Show) -> list[str]:
    keyword = (getattr(show, "keyword", "") or "").strip()
    if not keyword:
        return []
    strip_chars = "\u300c\u300d\u300e\u300f\"\u2018\u2019\u201c\u201d\uff08\uff09()【】[] "
    heads = []
    for sep in ("，", ",", "（", "(", "「", "『", "/", "：", ":", "～", "~", " ", "\t"):
        if sep not in keyword:
            continue
        parts = keyword.split(sep, 1)
        head = parts[0].strip().strip(strip_chars)
        # 禁止把 "Re：从零开始的异世界生活" / "Dr. Stone" 切成 2-3 字母泛词 "Re" / "Dr"
        if head and head != keyword and not (head.isascii() and len(head) < 4) and len(head) >= 2:
            if head not in heads:
                heads.append(head)
        elif head.isascii() and len(head) < 4 and len(parts) > 1 and sep in ("：", ":"):
            tail = parts[1].strip().strip(strip_chars)
            if len(tail) >= 3 and tail != keyword and tail not in heads:
                heads.append(tail)
    heads.sort(key=len)
    return heads[:2]


def _search_aliases(show: Show) -> list[str]:
    keyword = (getattr(show, "keyword", "") or "").strip()
    folded_keyword = _fold_name(keyword)
    usable = []
    for alias in [*(getattr(show, "aliases", None) or []), *(getattr(show, "extra_aliases", None) or [])]:
        text = str(alias).strip()
        if not text or text == keyword:
            continue
        folded = _fold_name(text)
        if not folded or folded == folded_keyword:
            continue
        if folded_keyword and folded_keyword in folded and not text.isascii():
            continue
        usable.append(text)
    # 罗马字/英文短名对 Nyaa / Mikan / AnimeGarden 最有效，优先排前面
    usable.sort(key=lambda s: (0 if s.isascii() else 1, len(s)))
    return usable[:4]


def _normalize_proxy(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        return "http://" + text
    return text


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, name: str) -> str:
    node = elem.find(name)
    return (node.text or "").strip() if node is not None and node.text else ""


def _safe_int(val) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return 0


def _parse_iso_dt(value: str, default_tz=timezone.utc) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt


def _parse_human_size(text: str) -> int:
    matched = _SIZE_TOKEN.search(text or "")
    if not matched:
        return _size_in_text(text or "")
    num, unit = matched.group(1), matched.group(2).upper()
    if unit in {"TIB", "TB"}:
        return int(round(float(num) * (1024 ** 4)))
    return _to_bytes(num, unit)
