"""代码审查缺陷修复的回归测试集（v1.0.87）。"""

from __future__ import annotations

import io
import sys
import tempfile
import types
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1] / "plugins.v2" / "anime115"
_pkg = types.ModuleType("anime115")
_pkg.__path__ = [str(_ROOT)]
_pkg.__package__ = "anime115"
sys.modules.setdefault("anime115", _pkg)

from anime115.anime_dmhy import SearchOptions, Torrent, select_one  # noqa: E402
from anime115.anime_flatten import Node, propose  # noqa: E402
from anime115.anime_jobs import (  # noqa: E402
    JobConfig,
    _OwnedIndex,
    _include_seen,
    _resolve_episode,
    run_daily,
    run_organize,
    run_split,
)
from anime115.anime_names import Show, explicit_season, parse_episode, parse_episode_range, title_matches  # noqa: E402
from anime115.anime_pan import Pan115, _checked  # noqa: E402
from anime115.anime_playurl import classify_request  # noqa: E402
from anime115.anime_subs import MAX_SUB_BYTES, episode_of, language_suffix, unpack  # noqa: E402
from anime115.anime_subscribe import classify_subscription, parse_cap_overrides  # noqa: E402


NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)


class _DummySession:
    def __init__(self, dirs=None, offline=None):
        self.dirs = dirs or {}
        self.offline = offline if offline is not None else []
        self.moves = []
        self.cancel = None

    def check_login(self):
        return True

    def sleep(self, _seconds):
        return None

    def quota(self):
        return {"data": {"surplus": 99}}

    def ensure_dir(self, path):
        return type("Folder", (), {"fileid": "99", "path": path})()

    def list_offline(self, _page):
        return {"data": {"tasks": self.offline, "page": 1, "page_count": 1}}

    def list_dir(self, path):
        return list(self.dirs.get(path, []))

    def move(self, node, dest_dir, new_name):
        self.moves.append((node.path, dest_dir, new_name))
        return True

    def delete_dir(self, _path):
        return True

    def add_offline(self, magnet, _fileid):
        return {"state": True, "code": 0, "data": []}


class InboxIsolationTest(unittest.TestCase):
    def test_empty_shared_inbox_is_not_marked_empty_pack(self):
        day = "/离线下载/动漫/20261115"
        session = _DummySession(
            dirs={"/离线下载/动漫": [Node(day, "20261115", True)], day: []},
            offline=[],
        )
        tasks = [{
            "infohash": "1" * 40,
            "show": "迷宫饭",
            "season": 1,
            "episode": 5,
            "title": "[LoliHouse] 迷宫饭 - 05 [1080p].mkv",
            "folder": day,
            "status": "submitted",
        }]
        result = run_organize(tasks, session, JobConfig(dry_run=False, library_root="/动漫"))
        self.assertEqual(result["moves"][0]["action"], "leave")
        self.assertTrue(result["moves"][0]["reason"].startswith("找不到这一包"))
        self.assertEqual(tasks[0]["status"], "submitted")
        self.assertEqual(tasks[0]["pack_miss_count"], 1)

    def test_loose_file_of_other_show_is_never_stolen(self):
        day = "/离线下载/动漫/20261115"
        other_name = "[LoliHouse] 葬送的芙莉莲 - 05 [1080p].mkv"
        session = _DummySession(
            dirs={day: [Node(f"{day}/{other_name}", other_name, False, 800 * 1024 * 1024)]},
            offline=[],
        )
        tasks = [{
            "infohash": "2" * 40,
            "show": "迷宫饭",
            "season": 1,
            "episode": 5,
            "title": "[LoliHouse] 迷宫饭 - 05 [1080p].mkv",
            "folder": day,
            "status": "submitted",
        }]
        result = run_organize(tasks, session, JobConfig(dry_run=False, library_root="/动漫"))
        self.assertEqual(result["moves"][0]["action"], "leave")
        self.assertEqual(session.moves, [])
        self.assertEqual(tasks[0]["status"], "submitted")


class SeasonCapAndOwnedIndexTest(unittest.TestCase):
    def test_missing_season1_cap_does_not_rewrite_s1_into_s2(self):
        caps = {("某番", 2): 12}
        self.assertEqual(_resolve_episode("某番", 1, 2, 5, caps), (1, 5))
        self.assertEqual(_resolve_episode("某番", 0, 1, 5, caps), (1, 5))

    def test_prefix_show_name_does_not_leak_caps_or_folders(self):
        caps = {("死神少爷与黑女仆", 1): 12}
        self.assertEqual(_resolve_episode("死神", 1, 1, 15, caps), (1, 15))
        session = _DummySession(dirs={
            "/动漫": [Node("/动漫/死神少爷与黑女仆 (2021)", "死神少爷与黑女仆 (2021)", True)],
            "/动漫/死神少爷与黑女仆 (2021)": [Node("/动漫/死神少爷与黑女仆 (2021)/Season 01", "Season 01", True)],
            "/动漫/死神少爷与黑女仆 (2021)/Season 01": [
                Node("/动漫/死神少爷与黑女仆 (2021)/Season 01/Show - 01.mkv", "Show - 01.mkv", False, 100),
            ],
        })
        owned = _OwnedIndex(session, JobConfig(library_root="/动漫"))
        self.assertIs(owned.has(types.SimpleNamespace(show="死神", season=1, episode=1, pack=None)), False)

    def test_season2_unmarked_files_and_absolute_pack_are_indexed(self):
        caps = {("测试番", 1): 12, ("测试番", 2): 12}
        session = _DummySession(dirs={
            "/动漫": [Node("/动漫/测试番 (2024)", "测试番 (2024)", True)],
            "/动漫/测试番 (2024)": [Node("/动漫/测试番 (2024)/Season 02", "Season 02", True)],
            "/动漫/测试番 (2024)/Season 02": [
                Node("/动漫/测试番 (2024)/Season 02/[组] 测试番 - 01.mkv", "[组] 测试番 - 01.mkv", False, 100),
                Node("/动漫/测试番 (2024)/Season 02/[组] 测试番 - 14.mkv", "[组] 测试番 - 14.mkv", False, 100),
                Node("/动漫/测试番 (2024)/Season 02/[组] 测试番 - 03.ass", "[组] 测试番 - 03.ass", False, 10),
                Node("/动漫/测试番 (2024)/Season 02/BDPack", "BDPack", True),
            ],
            "/动漫/测试番 (2024)/Season 02/BDPack": [
                Node("/动漫/测试番 (2024)/Season 02/BDPack/DeepDir", "DeepDir", True),
            ],
            "/动漫/测试番 (2024)/Season 02/BDPack/DeepDir": [
                Node("/动漫/测试番 (2024)/Season 02/BDPack/DeepDir/[组] 测试番 - 04.mkv", "[组] 测试番 - 04.mkv", False, 100),
            ],
        })
        owned = _OwnedIndex(session, JobConfig(library_root="/动漫", season_caps=caps))
        self.assertIs(owned.has(types.SimpleNamespace(show="测试番", season=2, episode=1, pack=None)), True)
        self.assertIs(owned.has(types.SimpleNamespace(show="测试番", season=2, episode=2, pack=None)), True)
        self.assertIs(owned.has(types.SimpleNamespace(show="测试番", season=2, episode=3, pack=None)), False)
        self.assertIs(owned.has(types.SimpleNamespace(show="测试番", season=2, episode=4, pack=None)), False)
        self.assertIs(owned.has(types.SimpleNamespace(show="测试番", season=1, episode=13, pack=(13, 14))), True)
        self.assertIs(owned.has(types.SimpleNamespace(show="测试番", season=1, episode=13, pack=(13, 15))), False)

    def test_owned_candidates_do_not_starve_later_missing_episodes(self):
        show = Show(keyword="测试番")
        owned_files = [
            Node(f"/动漫/测试番/Season 01/测试番 - {ep:02d}.mkv", f"测试番 - {ep:02d}.mkv", False, 100)
            for ep in range(1, 10)
        ]
        session = _DummySession(dirs={
            "/动漫": [Node("/动漫/测试番", "测试番", True)],
            "/动漫/测试番": [Node("/动漫/测试番/Season 01", "Season 01", True)],
            "/动漫/测试番/Season 01": owned_files,
        })
        torrents = [
            Torrent(f"[组] 测试番 - {ep:02d} [1080p][简体]", f"{ep:040x}", f"magnet:?xt=urn:btih:{ep:040x}", 500 * 1024 * 1024, NOW)
            for ep in range(1, 11)
        ]
        cfg = JobConfig(dry_run=True, library_root="/动漫", max_submit_per_run=1)
        result = run_daily([show], session, lambda _s: torrents, {}, NOW, cfg)
        self.assertEqual([p["episode"] for p in result["picks"]], [10])


class CollisionBackfillAndPanTest(unittest.TestCase):
    def test_organize_collision_backfill_does_not_duplicate_moves(self):
        day = "/离线下载/动漫/20261115"
        video = "[组] 测试剧 - 05.mkv"
        dest = "/动漫/测试剧/Season 01"
        session = _DummySession(
            dirs={
                day: [Node(f"{day}/{video}", video, False, 500 * 1024 * 1024, raw={"pc": "inboxpc"})],
                "/动漫": [Node("/动漫/测试剧", "测试剧", True)],
                dest: [Node(f"{dest}/{video}", video, False, 500 * 1024 * 1024, raw={"pc": "libpc123"})],
            },
            offline=[{"info_hash": "a" * 40, "status": 2, "name": video}],
        )
        tasks = [{
            "infohash": "a" * 40,
            "show": "测试剧",
            "season": 1,
            "episode": 5,
            "title": video,
            "folder": day,
            "status": "submitted",
        }]
        with tempfile.TemporaryDirectory() as tmp:
            cfg = JobConfig(
                dry_run=False,
                library_root="/动漫",
                strm_root=tmp,
                play_base="http://192.168.1.9:3000/redirect?pickcode={pickcode}",
            )
            result = run_organize(tasks, session, cfg)
            self.assertEqual(len(result["moves"]), 1)
            self.assertEqual(result["moves"][0]["reason"], "补写 strm")
            self.assertEqual(tasks[0]["status"], "moved")
            strms = list(Path(tmp).rglob("*.strm"))
            self.assertEqual(len(strms), 1)
            self.assertIn("libpc123", strms[0].read_text(encoding="utf-8"))

    def test_pan_secondary_405_falls_back_to_web_and_enters_cooldown(self):
        class _Resp:
            def __init__(self, status_code, body):
                self.status_code = status_code
                self._body = body

            def json(self):
                return self._body

        calls = []

        class _Http:
            def __init__(self):
                self.block_all = False

            def request(self, method, url, **kwargs):
                calls.append(url)
                if self.block_all:
                    return _Resp(405, {})
                if "natsort" in url:
                    return _Resp(405, {})
                if "proapi" in url and len(calls) > 2:
                    return _Resp(405, {})
                return _Resp(200, {"state": True, "data": [{"fid": "1", "fc": "1", "fn": "01.mkv", "fs": 10}]})

        http = _Http()
        pan = Pan115("UID=123_1", http=http, gap=0, client_factory=lambda _c: object())
        # 第 1 次：aps 405 -> 切到 proapi 成功
        self.assertEqual(len(pan.list_children("10")), 1)
        # 第 2 次：proapi 也 405 -> 自动再切到 webapi 成功（不重试 65s）
        self.assertEqual(len(pan.list_children("10")), 1)
        self.assertTrue(any("webapi.115.com/files" in u for u in calls))
        # 第 3 次：全部 405 -> 进入冷却
        http.block_all = True
        with self.assertRaises(RuntimeError):
            pan.list_children("10")
        before = len(calls)
        with self.assertRaises(RuntimeError) as ctx:
            pan.list_children("10")
        self.assertIn("冷却", str(ctx.exception))
        self.assertEqual(len(calls), before)

    def test_checked_catches_camelcase_errno_and_expired_task_list_raises(self):
        class _Resp:
            status_code = 200

            def json(self):
                return {"state": False, "errNo": 990001, "error": "登录已过期"}

        with self.assertRaises(RuntimeError):
            _checked(_Resp(), "/files/move")

        class _BadClient:
            def clouddownload_task_list(self, _payload):
                return {"state": False, "errNo": 99, "error": "请重新登录"}

        pan = Pan115("UID=123_1", http=object(), gap=0, client_factory=lambda _c: _BadClient())
        with self.assertRaises(RuntimeError):
            pan.list_tasks(1)

    def test_delete_uses_webapi_rb_delete_with_indexed_fid(self):
        captured = []

        class _Resp:
            status_code = 200

            def json(self):
                return {"state": True, "errno": 0}

        class _Http:
            def request(self, method, url, **kwargs):
                captured.append((method, url, kwargs))
                return _Resp()

        pan = Pan115("UID=123_1", http=_Http(), gap=0, client_factory=lambda _c: object())
        pan.delete("999", "111")
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "POST")
        self.assertEqual(captured[0][1], "https://webapi.115.com/rb/delete")
        self.assertEqual(captured[0][2]["data"]["fid[0]"], "999")
        self.assertEqual(captured[0][2]["data"]["pid"], "111")


class ParsingSubsFlattenAndSecurityTest(unittest.TestCase):
    def test_season_episode_range_and_period_parsing(self):
        self.assertIsNone(parse_episode_range("[Group] 某番 Season 1 - 12 [1080p]"))
        self.assertEqual(parse_episode("[Group] 某番 Season 1 - 12 [1080p]"), (1, 12))
        self.assertEqual(explicit_season("某番 二期 - 03"), 2)
        self.assertEqual(explicit_season("某番 十二期 - 03"), 12)
        self.assertEqual(parse_episode("某番 十二期 - 03"), (12, 3))

    def test_short_ascii_alias_requires_word_boundary(self):
        show = Show(keyword="某部动画", extra_aliases=["Re", "BLEACH"])
        self.assertFalse(title_matches("[Group] Other Show - 01 [WebRip 1080p]", show))
        self.assertTrue(title_matches("[Group] Re - 01 [1080p]", show))
        self.assertTrue(title_matches("[Group] BLEACH - 01 [1080p]", show))

    def test_head_episode_respects_ova_and_bounds(self):
        show = Show(keyword="传说", season=1, airing=True)
        opts = SearchOptions(require_sub=False, bounds_of=lambda _s, _sn: (12, 3))
        ova = Torrent("传说 OVA 02", "1" * 40, "magnet:?xt=urn:btih:" + "1" * 40, 300 * 1024 * 1024, NOW)
        unreleased = Torrent("传说05", "2" * 40, "magnet:?xt=urn:btih:" + "2" * 40, 300 * 1024 * 1024, NOW)
        valid = Torrent("传说03", "3" * 40, "magnet:?xt=urn:btih:" + "3" * 40, 300 * 1024 * 1024, NOW)
        picks, notes = select_one(show, [ova, unreleased, valid], opts, NOW)
        self.assertEqual([p.episode for p in picks], [3])
        reasons = {n["title"]: n["reason"] for n in notes}
        self.assertEqual(reasons["传说05"], "尚未播出")

    def test_subtitle_episode_and_language_and_zip_guard(self):
        self.assertEqual(episode_of("Show - 01.sc.ass"), 1)
        self.assertEqual(episode_of("Show - 07.zh-CN.srt"), 7)
        self.assertEqual(language_suffix("[组] 繁花 - 01 [简繁].ass"), "zh-CN")
        self.assertEqual(language_suffix("Show.JPTC.ass"), "zh-TW")
        with self.assertRaises(ValueError):
            unpack(b"not-a-zip", "sub.zip")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("readme.txt", "hello")
        with self.assertRaises(ValueError):
            unpack(buf.getvalue(), "sub.zip")

    def test_flatten_catches_duplicate_dest_and_skips_non_season_subdirs(self):
        nodes = [
            Node("/root/Show", "Show", True),
            Node("/root/Show/Show", "Show", True),
            Node("/root/Show/Show/Subs", "Subs", True),
            Node("/root/Show/Season 01", "Season 01", True),
            Node("/root/Show/PackA", "PackA", True),
            Node("/root/Show/PackA/01.mkv", "01.mkv", False, 200 * 1024 * 1024),
            Node("/root/Show/PackB", "PackB", True),
            Node("/root/Show/PackB/01.mkv", "01.mkv", False, 200 * 1024 * 1024),
        ]
        proposals = propose(nodes, ["/root"], 80 * 1024 * 1024)
        ok_moves = [p for p in proposals if p.kind == "ok_eligible_non_collision"]
        collisions = [p for p in proposals if p.kind == "collision"]
        self.assertEqual(len(ok_moves), 1)
        self.assertEqual(len(collisions), 1)

        wrapper_nodes = [
            Node("/root/Show", "Show", True),
            Node("/root/Show/Show", "Show", True),
            Node("/root/Show/Show/BDMV", "BDMV", True),
        ]
        wrapper_props = propose(wrapper_nodes, ["/root"], 80 * 1024 * 1024)
        self.assertEqual(wrapper_props[0].kind, "skip")

    def test_public_ip_cannot_spoof_lan_header_and_anime_movie_is_filtered(self):
        intranet, _reason = classify_request(
            peer_ip="8.8.8.8",
            host="mp.yuanhot.top:8443",
            headers={"X-Anime115-Net": "lan"},
        )
        self.assertFalse(intranet)
        show, reason = classify_subscription({"type": "动漫电影", "name": "铃芽之旅", "state": "R"})
        self.assertIsNone(show)
        self.assertEqual(reason, "电影")
        caps = parse_cap_overrides("# 注释行\n某番=1:12,2:12\n")
        self.assertEqual(caps, {("某番", 1): 12, ("某番", 2): 12})

    def test_include_seen_skips_dead_no_pack_and_split_handles_single_show_root(self):
        tasks = []
        seen = {"hashes": {"d" * 40: {"status": "no_pack", "folder": "/inbox", "show": "某番"}}}
        _include_seen(tasks, seen)
        self.assertEqual(tasks, [])

        nested = "/动漫/测试番/Season 01/测试番 [01-02]"
        session = _DummySession(dirs={
            "/动漫/测试番": [Node("/动漫/测试番/Season 01", "Season 01", True)],
            "/动漫/测试番/Season 01": [Node(nested, "测试番 [01-02]", True)],
            nested: [
                Node(f"{nested}/测试番 - 01.mkv", "测试番 - 01.mkv", False, 500 * 1024 * 1024),
                Node(f"{nested}/测试番 - 02.mkv", "测试番 - 02.mkv", False, 500 * 1024 * 1024),
            ],
        })
        res = run_split(session, JobConfig(dry_run=True, library_root="/动漫", strm_root="/strm"), limit="/动漫/测试番")
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["items"]), 1)
        self.assertEqual(res["items"][0]["pack_episodes"], 2)

    def test_chinese_bracket_episode_and_mp4_suffix_not_parsed_as_e4(self):
        from anime115.anime_dmhy import _head_episode
        from anime115.anime_names import parse_episode

        self.assertEqual(parse_episode("【百武装战记】Hundred【02】【GB】1080P【MP4】"), (1, 2))
        self.assertEqual(_head_episode("【百武装战记】Hundred【GB】1080P【MP4】"), 0)
        self.assertEqual(_head_episode("某番剧 x264"), 0)
        self.assertEqual(_head_episode("于是10年后我成为了传说04"), 4)

    def test_special_season_zero_subscription_is_skipped(self):
        from anime115.anime_subscribe import classify_subscription

        row = {"id": 214, "name": "百武装战记", "type": "电视剧", "season": 0, "tmdbid": 66109, "state": "N", "genre_ids": [16]}
        show, reason = classify_subscription(row)
        self.assertIsNone(show)
        self.assertEqual(reason, "特典季")

    def test_select_one_drops_redundant_packs_when_singles_complete(self):
        from datetime import datetime, timezone
        from anime115.anime_dmhy import SearchOptions, Torrent, select_one
        from anime115.anime_names import Show

        show = Show(keyword="百武装战记", aliases=["Hundred"], season=1)
        now = datetime(2026, 11, 28, tzinfo=timezone.utc)
        torrents = [
            Torrent(f"百武装战记 Hundred - {ep:02d} [1080p][GB][MKV]", f"{ep:040x}", f"magnet:?xt=urn:btih:{ep:040x}", 500_000_000, now)
            for ep in range(1, 13)
        ]
        torrents.append(Torrent("【极影字幕社】 ★ 百武装战记 01-12 GB 1080P BDRIP MP4", "a" * 40, "magnet:?xt=urn:btih:" + "a" * 40, 5_000_000_000, now))
        torrents.append(Torrent("[ANK-Raws] 百武装战记 Hundred (BDrip 1920x1080 HEVC FLAC)", "b" * 40, "magnet:?xt=urn:btih:" + "b" * 40, 20_000_000_000, now))
        picks, notes = select_one(show, torrents, SearchOptions(allow_batch=True, require_sub=False), now)
        # 12 集单集已齐，不应再提交 01-12 区间包和无集号 BDrip 全集包
        self.assertEqual(len(picks), 12)
        self.assertTrue(all(not p.pack for p in picks))
        self.assertTrue(any("跳过整包" in n["reason"] for n in notes))
        self.assertTrue(any("跳过全集包" in n["reason"] for n in notes))


if __name__ == "__main__":
    unittest.main()
