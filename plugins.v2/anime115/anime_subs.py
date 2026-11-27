"""整包里的字幕。

Emby 播 .strm 时，视频走 115 直链，字幕必须是本地真实文件，
所以这里把 115 上的字幕按集数找出来，下载一份放到 .strm 旁边同名的地方。
"""

from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path

from .anime_names import parse_episode

# 能直接当字幕用的扩展名
SUB_SUFFIXES = {".ass", ".srt", ".ssa", ".vtt", ".sup", ".sub"}
# Emby 实测认的外挂字幕格式。sup、sub 不在里面，写出去也挂不上。
SIDECAR_SUFFIXES = {".ass", ".srt", ".ssa", ".vtt"}
# 常见的字幕目录名
SUB_DIR_NAMES = {
    "subs", "sub", "subtitle", "subtitles", "字幕", "字幕文件", "ass", "srt",
    "chs", "cht", "chinese", "简体", "繁體", "繁体", "中字", "特效字幕",
}
# 字幕不会很大，超过这个大小多半不是字幕
MAX_SUB_BYTES = 32 * 1024 * 1024
_LEADING_NUMBER = re.compile(r"^(\d{1,3})(?:\D|$)")
_BRACKET_NUMBER = re.compile(r"[\[【]\s*(\d{1,3})\s*[\]】]")
# 结尾的集数：某剧 03、某剧 - 07。前面不能再有数字，免得把 2024 当成 24。
_TRAILING_NUMBER = re.compile(r"(?<!\d)(\d{1,3})\s*$")


def suffix_of(name: str) -> str:
    """小写的扩展名，带点。没有扩展名返回空。"""
    text = (name or "").strip()
    if "." not in text:
        return ""
    return "." + text.rsplit(".", 1)[-1].lower()


def stem_of(name: str) -> str:
    """去掉扩展名的文件名。"""
    text = (name or "").strip()
    suffix = suffix_of(text)
    return text[: -len(suffix)] if suffix and suffix != text else text


def is_subtitle_name(name: str) -> bool:
    """按扩展名判断是不是字幕。"""
    return suffix_of(name) in SUB_SUFFIXES


def is_subtitle_dir(name: str) -> bool:
    """目录名像字幕目录。字幕组常写成 Subs(简体)、字幕[CHS]。"""
    text = (name or "").strip().lower()
    if not text:
        return False
    if text in SUB_DIR_NAMES:
        return True
    core = re.sub(r"[\(\[\{].*?[\)\]\}]", "", text).strip()
    return core in SUB_DIR_NAMES


_LANG_TAG_TAIL = re.compile(
    r"(?:[._-](?:sc|tc|chs|cht|zh-cn|zh-tw|zh-hans|zh-hant|gb|big5|jpn|jap|jpsc|jptc))+$",
    re.IGNORECASE,
)


def episode_of(name: str) -> int:
    """字幕文件名里的集数。认不出返回 0。"""
    stem = _LANG_TAG_TAIL.sub("", stem_of(name)).strip()
    parsed = parse_episode(stem)
    if parsed:
        return int(parsed[1])
    matched = _LEADING_NUMBER.match(stem)
    if matched:
        number = int(matched.group(1))
        return number if 0 < number < 1000 else 0
    matched = _BRACKET_NUMBER.search(stem)
    if matched:
        number = int(matched.group(1))
        return number if 0 < number < 1000 else 0
    matched = _TRAILING_NUMBER.search(stem)
    if matched:
        number = int(matched.group(1))
        return number if 0 < number < 1000 else 0
    return 0


def _same_stem(left: str, right: str) -> bool:
    """两个文件名去掉扩展名后是不是同一个。"""
    return stem_of(left).strip().casefold() == stem_of(right).strip().casefold()


def match_subtitles(files, video, episode: int, season: int = 0) -> list:
    """给一集找出字幕文件。

    顺序：视频同目录里的同名字幕；同目录里集数对得上的；
    再看别的目录（常见是 Subs、字幕）里集数对得上的。
    """
    home = _parent(video.path)
    video_stem = stem_of(video.name)
    same_dir = []
    elsewhere = []
    for item in files or []:
        if getattr(item, "is_dir", False):
            continue
        if not is_subtitle_name(item.name):
            continue
        if _parent(item.path) == home:
            same_dir.append(item)
        else:
            elsewhere.append(item)
    picked = []
    seen = set()

    def take(node):
        if node.path in seen:
            return
        seen.add(node.path)
        picked.append(node)

    for item in [*same_dir, *elsewhere]:
        # 同主干优先同样适用于 Subs 等子目录，不能先按集号混入异名短篇。
        # 常见字幕名是 video.SC.ass / video.TC.ass / video.zh-CN.srt。
        # 主干后带语言后缀时也应匹配，但不能把 Show - 01 匹配成 Show - 010。
        sub_stem = stem_of(item.name).casefold()
        if _same_stem(item.name, video_stem) or sub_stem.startswith(video_stem.casefold() + "."):
            take(item)
    if picked:
        # 有同主干字幕时，不再把同集号的另一部短篇/另一版本字幕混进来。
        return picked
    if episode > 0:
        for item in same_dir:
            if episode_of(item.name) == episode:
                take(item)
        for item in elsewhere:
            if episode_of(item.name) == episode:
                take(item)
    return picked


def _parent(path: str) -> str:
    text = (path or "").strip()
    if "/" not in text:
        return ""
    return text.rsplit("/", 1)[0]


def language_suffix(name: str) -> str:
    """字幕的语言码。

    Emby 认同目录同主干名的外挂字幕，但没语言码时客户端不一定自动选中文，
    所以写的时候补上 zh-CN；文件名里写明繁体的按繁体算（简繁双语仍按 zh-CN）。
    """
    text = (name or "").lower()
    if "简繁" in text or "簡繁" in text:
        return "zh-CN"
    if re.search(r"(?:^|[.\[\s_-])(?:tc|jptc|cht|zh-tw|zh-hant|big5)(?:[.\]\s_-]|$)", text) or any(
        word in text for word in ("繁体", "繁體", "繁中", "繁日")
    ):
        return "zh-TW"
    return "zh-CN"


def subtitle_relative(strm_relative: str, subtitle_name: str) -> str:
    """字幕要放在 .strm 旁边，名字只换扩展名。

    Emby 认的是「同目录、同主干名」：主干要一模一样，扩展名随意，
    中间可以再带一个语言码。
    """
    relative = (strm_relative or "").strip()
    suffix = suffix_of(subtitle_name) or ".ass"
    head, _, _tail = relative.rpartition("/")
    stem = stem_of(relative.rsplit("/", 1)[-1])
    name = f"{stem}.{language_suffix(subtitle_name)}{suffix}"
    if len(name.encode("utf-8")) > 240:
        room = 240 - len(f".{language_suffix(subtitle_name)}{suffix}".encode("utf-8"))
        stem = stem.encode("utf-8")[: max(room, 0)].decode("utf-8", "ignore").rstrip()
        name = f"{stem}.{language_suffix(subtitle_name)}{suffix}"
    return f"{head}/{name}" if head else name


def unpack(data: bytes, name: str) -> bytes:
    """字幕是 zip 时，取出里面的字幕文件。"""
    if suffix_of(name) != ".zip":
        return data
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                if suffix_of(info.filename) in SUB_SUFFIXES:
                    if info.file_size > MAX_SUB_BYTES:
                        raise ValueError(f"压缩包内字幕太大：{info.file_size} 字节")
                    return archive.read(info.filename)
    except ValueError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError) as exc:
        raise ValueError(f"字幕压缩包损坏：{exc}") from exc
    raise ValueError("字幕压缩包内没有可用字幕")


def fetch_bytes(url: str, timeout: int = 30) -> bytes:
    """按播放地址模板下载文件内容。字幕和视频走同一套 115 直链。

    请求要带 UA：115 的下载地址是按 UA 签的，换了 UA 会 403。
    边流式读取边校验上限，避免异常大文件直接占满内存。
    """
    import httpx

    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
    }
    chunks = []
    total = 0
    with httpx.Client(timeout=timeout, follow_redirects=True) as client:
        with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > MAX_SUB_BYTES:
                    raise ValueError(f"字幕太大：超过 {MAX_SUB_BYTES} 字节")
                chunks.append(chunk)
    data = b"".join(chunks)
    if not data:
        raise ValueError("字幕内容是空的")
    return data


def ass_title_matches(data: bytes, name: str) -> bool:
    """ASS 自报完整片名与有明确集号的文件名矛盾时拒绝挂载。

    缺省/无标题的字幕不作推断。只比较双方均使用 [集号] 的发布文件名，
    不根据字幕时长或内容猜剧名，也不修改字幕。
    """
    if suffix_of(name) not in {".ass", ".ssa"}:
        return True
    text = data.decode("utf-8-sig", errors="replace")
    title = next((line.split(":", 1)[1].strip() for line in text.splitlines()
                  if line.strip().lower().startswith("title:")), "")
    own_episode = _BRACKET_NUMBER.search(name)
    declared_episode = _BRACKET_NUMBER.search(title)
    if not own_episode or not declared_episode:
        return True
    def key(value):
        value = re.sub(r"(?i)(?:\.(?:ass|ssa|sc|tc|chs|cht|zh-cn|zh-tw))+$", "", value)
        value = re.sub(r"[\[【(][^\]】)]*[\]】)]", " ", value)
        return " ".join(re.sub(r"[\W_]+", " ", value.casefold()).split())
    own, declared = key(name), key(title)
    if not own or not declared:
        return True
    return own == declared and int(own_episode.group(1)) == int(declared_episode.group(1))


def write_sidecar(root: str, relative: str, data: bytes) -> str:
    """把字幕写到 strm 目录下的同名位置。"""
    from .anime_strm import write_bytes

    return write_bytes(root, relative, data)
