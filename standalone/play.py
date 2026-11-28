"""与 AV 仓库 (av115scraper) 完全一致的 .strm 播放模板与 115 直链按 UA 签名跳转。"""

from __future__ import annotations

import hmac
import ipaddress
import threading
import time
from urllib.parse import quote, urlsplit

from .config import AV_LAN_PLAY_BASE, AV_WAN_PLAY_BASE, DEFAULT_LAN_NETWORKS


def sign_user_agent(value: str | None) -> str:
    """保留原始 User-Agent（包括空 UA），确保 Emby / 客户端拉 115 直链不触发 403。"""
    return value or ""


def choose_strm_template(play_base: str, play_base_lan: str, use_lan: bool) -> str:
    """与 av115_play.choose_strm_template 一致：默认写外网 8443 地址，开启 use_lan 时写内网地址。"""
    lan = (play_base_lan or "").strip() or AV_LAN_PLAY_BASE
    wan = (play_base or "").strip() or AV_WAN_PLAY_BASE
    if use_lan and lan:
        return lan
    return wan or lan


def build_play_url(play_base: str, pickcode: str, filename: str) -> str:
    template = (play_base or "").strip()
    code = quote((pickcode or "").strip(), safe=".-_")
    name = quote((filename or "video").strip() or "video", safe=".-_")
    if "{pickcode}" in template or "{filename}" in template or "{file_name}" in template:
        return (
            template.replace("{pickcode}", code)
            .replace("{filename}", name)
            .replace("{file_name}", name)
        )
    base = template.rstrip("/")
    return f"{base}/redirect?pickcode={code}&file_name={name}"


def parse_networks(text: str) -> tuple[ipaddress._BaseNetwork, ...]:
    raw = text if (text or "").strip() else DEFAULT_LAN_NETWORKS
    found = []
    for part in raw.replace(";", ",").replace("\n", ",").split(","):
        item = part.strip()
        if not item:
            continue
        try:
            found.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    if found:
        return tuple(found)
    if raw == DEFAULT_LAN_NETWORKS:
        return tuple()
    return parse_networks(DEFAULT_LAN_NETWORKS)


def origin_of(url: str) -> tuple[str, str, int] | None:
    parts = urlsplit((url or "").strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, parts.hostname.lower().rstrip("."), port


def _split_host(value: str) -> tuple[str, int | None]:
    text = (value or "").strip().lower().rstrip(".")
    if not text:
        return "", None
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/", 1)[0]
    if text.startswith("["):
        end = text.find("]")
        if end == -1:
            return text, None
        host = text[1:end]
        rest = text[end + 1:]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, None
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            return host, int(port)
    return text, None


def host_matches(host_header: str, origin: tuple[str, str, int] | None) -> bool:
    if origin is None:
        return False
    scheme, name, port = origin
    host, header_port = _split_host(host_header)
    if not host or host != name:
        return False
    if header_port is None:
        default = 443 if scheme == "https" else 80
        return port == default
    return header_port == port


def _first_item(value: str) -> str:
    text = (value or "").strip()
    return text.split(",")[0].strip() if text else ""


def _first_ip(value: str) -> str:
    text = _first_item(value).strip('"').strip()
    if text.lower().startswith("for="):
        text = text[4:].strip().strip('"')
    if not text or text.lower() == "unknown":
        return ""
    if text.startswith("["):
        end = text.find("]")
        return text[1:end] if end > 1 else ""
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            return host
    return text


def _is_lan_ip(value: str, networks) -> bool:
    try:
        ip = ipaddress.ip_address((value or "").strip())
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return any(ip in network for network in networks)


def _client_is_lan(*, host: str, peer: str, forwarded_for: str, real_ip: str, networks, lan_origin, wan_origin) -> bool:
    forwarded = _first_ip(forwarded_for) or _first_ip(real_ip)
    if forwarded:
        return _is_lan_ip(forwarded, networks)
    if not _is_lan_ip(peer, networks):
        return False
    if host_matches(host, wan_origin) and not host_matches(host, lan_origin):
        return False
    return True


def redirect_location(
    *,
    host: str,
    forwarded_host: str,
    peer: str,
    forwarded_for: str,
    real_ip: str,
    pickcode: str,
    filename: str,
    play_base: str,
    play_base_lan: str,
    networks: str = DEFAULT_LAN_NETWORKS,
) -> str | None:
    """与 av115_play.redirect_location 完全一致的内外网分流逻辑。"""
    nets = parse_networks(networks)
    wan_origin = origin_of(play_base)
    lan_origin = origin_of(play_base_lan)
    used = _first_item(forwarded_host) or (host or "").strip()
    on_wan = host_matches(used, wan_origin)
    on_lan = host_matches(used, lan_origin)
    if _client_is_lan(
        host=used,
        peer=peer,
        forwarded_for=forwarded_for,
        real_ip=real_ip,
        networks=nets,
        lan_origin=lan_origin,
        wan_origin=wan_origin,
    ) and on_wan and not on_lan and (play_base_lan or "").strip():
        return build_play_url(play_base_lan, pickcode, filename)
    return None


def is_valid_pickcode(pickcode: str | None) -> bool:
    """校验 115 pickcode 格式（兼容 17 位与 18 位字母数字编码）。"""
    pc = str(pickcode or "").strip()
    return bool(pc) and 16 <= len(pc) <= 20 and pc.isalnum()


def verify_api_token(expected: str, headers: dict[str, str], query_token: str = "") -> bool:
    """校验接口令牌；未配置 expected 时放行，已配置时支持 X-API-Key / Bearer / query token。"""
    secret = (expected or "").strip()
    if not secret:
        return True
    norm_headers = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    supplied = norm_headers.get("x-api-key", "").strip()
    if not supplied:
        auth = norm_headers.get("authorization", "").strip()
        if auth.lower().startswith("bearer "):
            supplied = auth[7:].strip()
    if not supplied:
        supplied = str(query_token or "").strip()
    return bool(supplied) and hmac.compare_digest(supplied, secret)


class Direct115Resolver:
    """与 Av115Scraper._download_url 一致的 115 直链签名缓存器（600s 缓存，保留原始空 UA）。"""

    def __init__(self, cookie: str, ttl_seconds: int = 600):
        self.cookie = cookie
        self.ttl = ttl_seconds
        self._cache: dict[tuple[str, str], tuple[float, str]] = {}
        self._lock = threading.Lock()
        self._client = None

    def _get_client(self):
        if self._client is None:
            from p115client import P115Client

            self._client = P115Client(self.cookie, app="android")
        return self._client

    def resolve(self, pickcode: str, user_agent: str | None = "") -> str:
        pc = (pickcode or "").strip().lower()
        if not is_valid_pickcode(pc):
            raise ValueError("bad pickcode")
        ua = sign_user_agent(user_agent)
        key = (pc, ua)
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        if not self.cookie or "UID=" not in self.cookie:
            raise RuntimeError("没有填写有效的 115 Cookie")
        url = str(self._get_client().download_url(pc, user_agent=ua, app="android"))
        if not url:
            raise RuntimeError("没有拿到 115 下载直链")
        with self._lock:
            self._cache[key] = (now + self.ttl, url)
        return url
