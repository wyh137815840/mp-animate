"""独立轻量容器（standalone）全链路单元测试：多源解析、熔断、MP 订阅监控、SQLite 迁移与 AV 同款跳转。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from standalone.config import AV_LAN_PLAY_BASE, AV_WAN_PLAY_BASE, ServiceConfig
from standalone.mp_watcher import SubscriptionWatcher, sub_key
from standalone.play import build_play_url, choose_strm_template, redirect_location, sign_user_agent
from standalone.runner import _cron_matches
from standalone.sources import (
    CircuitBreaker,
    MultiSourceAggregator,
    merge_torrents,
    parse_anime_garden_json,
    parse_mikan_rss,
    parse_nyaa_rss,
)
from standalone.store import StateStore
from standalone.subtitles import SubtitleBackfiller, needs_external_subtitle, score_subtitle_candidate


class MultiSourceParseTest(unittest.TestCase):
    def test_parse_anime_garden_json_decodes_base32_and_exact_size(self):
        payload = {
            "status": "OK",
            "resources": [{
                "id": 2468338,
                "provider": "dmhy",
                "title": "【喵萌奶茶屋】[葬送的芙莉莲 / Sousou no Frieren][29-38][BDRip][1080p]",
                "magnet": "magnet:?xt=urn:btih:RZHII4NSE3RRD233HN3UO3XMPA2AKLN5",
                "size": 8160437248,
                "createdAt": "2026-10-17T15:42:00.000Z",
            }],
        }
        items = parse_anime_garden_json(payload)
        self.assertEqual(len(items), 1)
        self.assertEqual(len(items[0].infohash), 40)
        self.assertEqual(items[0].size, 8160437248)
        self.assertIsNotNone(items[0].published)

    def test_parse_mikan_rss_extracts_hash_bytes_and_cn_pubdate(self):
        xml = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0" xmlns:ns0="https://mikanani.me/0.1/">
          <channel>
            <item>
              <title>[LoliHouse] 葬送的芙莉莲 - 28 [WebRip 1080p]</title>
              <link>https://mikanani.me/Home/Episode/8e4e8471b226e311eb7b3b77476eec7834052dbd</link>
              <ns0:torrent>
                <ns0:contentLength>8160437760</ns0:contentLength>
                <ns0:pubDate>2026-10-17T23:42:00</ns0:pubDate>
              </ns0:torrent>
              <enclosure type="application/x-bittorrent" length="8160437760" url="https://mikanani.me/Download/20261017/8e4e8471b226e311eb7b3b77476eec7834052dbd.torrent" />
            </item>
          </channel>
        </rss>"""
        items = parse_mikan_rss(xml)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].infohash, "8e4e8471b226e311eb7b3b77476eec7834052dbd")
        self.assertEqual(items[0].magnet, "magnet:?xt=urn:btih:8e4e8471b226e311eb7b3b77476eec7834052dbd")
        self.assertEqual(items[0].size, 8160437760)
        self.assertEqual(items[0].published.utcoffset().total_seconds(), 8 * 3600)

    def test_parse_nyaa_rss_and_merge_dedup(self):
        xml = """<?xml version="1.0" encoding="utf-8"?>
        <rss version="2.0" xmlns:nyaa="https://nyaa.si/xmlns/nyaa">
          <channel>
            <item>
              <title>[Nekomoe] Goblin Slayer [01-12][BDRip 1080p]</title>
              <pubDate>Sat, 17 Oct 2026 15:42:41 -0000</pubDate>
              <nyaa:infoHash>8E4E8471B226E311EB7B3B77476EEC7834052DBD</nyaa:infoHash>
              <nyaa:size>7.5 GiB</nyaa:size>
            </item>
          </channel>
        </rss>"""
        nyaa_items = parse_nyaa_rss(xml)
        self.assertEqual(len(nyaa_items), 1)
        self.assertEqual(nyaa_items[0].infohash, "8e4e8471b226e311eb7b3b77476eec7834052dbd")
        self.assertGreater(nyaa_items[0].size, 7 * 1024 ** 3)

        # 合并去重：同一 infohash 不重复，缺失体积自动补齐
        no_size = parse_anime_garden_json({
            "resources": [{
                "title": "dup",
                "magnet": "magnet:?xt=urn:btih:8e4e8471b226e311eb7b3b77476eec7834052dbd",
                "size": 0,
            }]
        })
        merged = merge_torrents([no_size, nyaa_items])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].size, nyaa_items[0].size)

    def test_circuit_breaker_trips_and_recovers(self):
        cb = CircuitBreaker(threshold=2, cooldown=60)
        self.assertTrue(cb.allow("dmhy"))
        cb.record_failure("dmhy", "429")
        self.assertTrue(cb.allow("dmhy"))
        cb.record_failure("dmhy", "429")
        self.assertFalse(cb.allow("dmhy"))
        snap = cb.snapshot()["dmhy"]
        self.assertGreater(snap["cooling_seconds"], 0)


class StoreMigrationAndWatcherTest(unittest.TestCase):
    def test_lossless_migration_from_mp_user_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            mp_db = Path(tmp) / "user.db"
            conn = sqlite3.connect(str(mp_db))
            conn.execute("CREATE TABLE plugindata (plugin_id TEXT, key TEXT, value TEXT)")
            conn.execute("CREATE TABLE systemconfig (key TEXT, value TEXT)")
            tasks = [
                {"infohash": "1" * 40, "show": "迷宫饭", "season": 1, "episode": 1, "status": "moved"},
                {"infohash": "2" * 40, "show": "迷宫饭", "season": 1, "episode": 2, "status": "submitted"},
            ]
            seen = {
                "hashes": {"1" * 40: {"status": "moved", "show": "迷宫饭"}},
                "episodes": {"迷宫饭|1|1": "1" * 40},
            }
            conn.execute("INSERT INTO plugindata VALUES ('Anime115', 'tasks', ?)", (json.dumps(tasks),))
            conn.execute("INSERT INTO plugindata VALUES ('Anime115', 'seen', ?)", (json.dumps(seen),))
            conn.execute("INSERT INTO plugindata VALUES ('Anime115', 'history', ?)", (json.dumps([{"job": "daily", "ok": True, "finished_at": "2026-11-15"}]),))
            conn.execute("INSERT INTO systemconfig VALUES ('plugin.Anime115', ?)", (json.dumps({"enabled": True}),))
            conn.commit()
            conn.close()

            store = StateStore(Path(tmp) / "anime115.db")
            res = store.migrate_from_mp_db(mp_db)
            self.assertTrue(res["ok"])
            self.assertEqual(res["tasks_imported"], 2)
            self.assertEqual(res["seen_hashes_imported"], 1)
            self.assertEqual(store.pending_task_count(), 1)
            self.assertEqual(store.load_seen()["episodes"]["迷宫饭|1|1"], "1" * 40)

    def test_subscription_watcher_detects_new_show_and_clears_mp_sites(self):
        cleared = []

        class _FakeMp:
            configured = True

            def __init__(self):
                self.rows = [
                    {"id": 1, "name": "葬送的芙莉莲", "type": "电视剧", "tmdbid": 209867, "season": 1, "state": "R", "sites": []},
                ]

            def list_subscriptions(self):
                return list(self.rows)

            def clear_subscription_sites_if_needed(self, row):
                if row.get("sites"):
                    cleared.append(row["id"])
                    row["sites"] = []
                    return True
                return False

        mp = _FakeMp()
        watcher = SubscriptionWatcher(mp, genres_of=lambda _id: [16], aliases_of=lambda _s: ["Sousou no Frieren"])
        # 首次基线初始化不重复触发
        init_shows, keys, _ = watcher.detect_new_anime(None)
        self.assertEqual(init_shows, [])
        self.assertEqual(len(keys), 1)

        # MP 中刚点了一个新动漫订阅（带默认 sites=[-1]）和一部普通美剧
        mp.rows.append({"id": 2, "name": "胆大党", "type": "电视剧", "tmdbid": 240411, "season": 1, "state": "R", "sites": [-1]})
        mp.rows.append({"id": 3, "name": "绝命毒师", "type": "电视剧", "tmdbid": 1396, "season": 1, "state": "R", "genre_ids": [18]})

        new_shows, keys2, _ = watcher.detect_new_anime(keys)
        self.assertEqual([s.keyword for s in new_shows], ["胆大党"])
        self.assertEqual(cleared, [2])
        self.assertEqual(len(keys2), 3)


class AvStrmPlayConsistencyTest(unittest.TestCase):
    def test_default_strm_matches_av_repo_redirect_format(self):
        cfg = ServiceConfig.load(env={})
        tpl = choose_strm_template(cfg.play_base, cfg.play_base_lan, cfg.strm_use_lan)
        self.assertEqual(tpl, AV_WAN_PLAY_BASE)
        url = build_play_url(tpl, "ayh5lcchofu1ghfcl", "Show - 01 [1080p].mkv")
        self.assertEqual(
            url,
            "https://mp.yuanhot.top:8443/api/v1/plugin/Av115Scraper/redirect"
            "?pickcode=ayh5lcchofu1ghfcl&file_name=Show%20-%2001%20%5B1080p%5D.mkv",
        )
        # 空 UA 必须原样保留（Emby 服务端探测用空 UA）
        self.assertEqual(sign_user_agent(None), "")
        self.assertEqual(sign_user_agent(""), "")

        # 内网客户端访问 WAN 入口时自动 302 到 LAN 入口
        loc = redirect_location(
            host="mp.yuanhot.top:8443",
            forwarded_host="",
            peer="192.168.3.25",
            forwarded_for="192.168.3.25",
            real_ip="",
            pickcode="ayh5lcchofu1ghfcl",
            filename="a.mkv",
            play_base=AV_WAN_PLAY_BASE,
            play_base_lan=AV_LAN_PLAY_BASE,
        )
        self.assertTrue(loc.startswith("http://192.168.3.9:3000/api/v1/plugin/Av115Scraper/redirect?"))

    def test_cron_matcher(self):
        dt = datetime(2026, 11, 25, 10, 15, tzinfo=timezone.utc)
        self.assertTrue(_cron_matches("15 10 * * *", dt))
        self.assertFalse(_cron_matches("16 10 * * *", dt))
        self.assertTrue(_cron_matches("*/15 * * * *", dt))


class SubtitleBackfillTest(unittest.TestCase):
    def test_needs_external_subtitle_filters_hardsub_and_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            season = Path(tmp) / "【我推的孩子】 (2023)" / "Season 03"
            season.mkdir(parents=True)
            raw_strm = season / "【我推的孩子】 (2023) - S03E02 - Oshi no Ko 2023 S01E26-[1080p][BDRIP][AV1.OPUS].strm"
            raw_strm.write_text("http://example/1", encoding="utf-8")
            chi_strm = season / "【我推的孩子】 (2023) - S03E02 - [LoliHouse] Oshi no Ko - 26 [简繁内封].strm"
            chi_strm.write_text("http://example/2", encoding="utf-8")
            self.assertTrue(needs_external_subtitle(raw_strm))
            self.assertFalse(needs_external_subtitle(chi_strm))

            # 已有外挂字幕后应跳过
            sub = raw_strm.with_name(raw_strm.stem + ".chi.ass")
            sub.write_text("[Script Info]\nTitle: test\n", encoding="utf-8")
            self.assertFalse(needs_external_subtitle(raw_strm))

    def test_score_subtitle_candidate_rejects_wrong_episode_and_picks_ass(self):
        wrong_ep = {
            "name": "[Sakurato] Oshi no Ko [12][CHS].ass",
            "ext": "ass",
            "languages": ["简体"],
            "url": "https://example.com/12.ass",
        }
        sc, _ = score_subtitle_candidate(wrong_ep, "【我推的孩子】", [26, 2], aliases=("Oshi no Ko",))
        self.assertLess(sc, 0)

        right_ep = {
            "name": "[Sakurato] Oshi no Ko [26][CHS].ass",
            "ext": "ass",
            "languages": ["简体&日语"],
            "url": "https://example.com/26.ass",
            "duration": 1454000,
        }
        sc2, _ = score_subtitle_candidate(right_ep, "【我推的孩子】", [26], season=3, aliases=("Oshi no Ko",), duration_ms=1450000)
        self.assertGreaterEqual(sc2, 80)

        # 第 2 季第 1 集绝不能误匹配没有 S2 标记的第 1 季第 1 集字幕
        s1_ep1 = {
            "name": "[简体中文] 【我推的孩子】 1.ass",
            "ext": "ass",
            "languages": ["简体"],
            "url": "https://example.com/1.ass",
        }
        sc3, _ = score_subtitle_candidate(s1_ep1, "【我推的孩子】", [1], season=2, aliases=("Oshi no Ko",))
        self.assertLess(sc3, 0)

    def test_backfill_path_writes_chi_ass(self):
        with tempfile.TemporaryDirectory() as tmp:
            season = Path(tmp) / "【我推的孩子】 (2023)" / "Season 03"
            season.mkdir(parents=True)
            strm = season / "【我推的孩子】 (2023) - S03E02 - Oshi no Ko 2023 S01E26-[1080p][BDRIP][AV1.OPUS].strm"
            strm.write_text("http://example/1", encoding="utf-8")

            bf = SubtitleBackfiller(gap_seconds=0)
            bf.search_xunlei = lambda _q: [
                {
                    "name": "[Sakurato] Oshi no Ko [26][CHS].ass",
                    "ext": "ass",
                    "languages": ["简体&日语"],
                    "url": "https://sub.example/26.ass",
                }
            ]

            class _Resp:
                content = "[Script Info]\n; Aegisub\nTitle: Oshi no Ko 26\n".encode("utf-8")
                def raise_for_status(self):
                    return None

            bf.http.get = lambda _u, **kw: _Resp()
            try:
                res = bf.backfill_path(strm, aliases=("Oshi no Ko",))
                self.assertEqual(res["action"], "written")
                out = strm.with_name(strm.stem + ".chi.default.ass")
                self.assertTrue(out.is_file())
                self.assertIn("Oshi no Ko 26", out.read_text(encoding="utf-8-sig"))
            finally:
                bf.close()

    def test_score_prefers_simplified_over_traditional(self):
        trad = {
            "name": "[Sakurato] Oshi no Ko [26][CHT].ass",
            "ext": "ass",
            "languages": ["繁体"],
            "url": "https://example.com/cht.ass",
        }
        simp = {
            "name": "[Sakurato] Oshi no Ko [26][CHS].ass",
            "ext": "ass",
            "languages": ["简体"],
            "url": "https://example.com/chs.ass",
        }
        s_trad, _ = score_subtitle_candidate(trad, "【我推的孩子】", [26], season=3, aliases=("Oshi no Ko",))
        s_simp, _ = score_subtitle_candidate(simp, "【我推的孩子】", [26], season=3, aliases=("Oshi no Ko",))
        self.assertGreater(s_simp, s_trad)
        self.assertGreater(s_trad, 0)

    def test_new_subscribe_deferred_when_job_lock_busy(self):
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"DATA_DIR": tmp, "DB_PATH": str(Path(tmp) / "a.db")})
            svc = AnimeService(cfg)
            try:
                svc._known_sub_keys = {"1:old"}
                svc.watcher.detect_new_anime = lambda known, **kw: (
                    [Show(keyword="百武装战记", season=1), Show(keyword="百武装战记", season=1)],
                    {"1:old", "2:new"},
                    {},
                )
                svc.run_shows_now = lambda shows, caps, trigger="daily": {
                    "ok": False,
                    "error": "已有任务在运行",
                    "job": "daily",
                }
                res = svc.check_subscriptions_once()
                self.assertTrue(res.get("deferred"))
                # 锁忙时不能推进 _known_sub_keys，确保下一轮继续重试
                self.assertEqual(svc._known_sub_keys, {"1:old"})

                called = []
                svc.run_shows_now = lambda shows, caps, trigger="daily": (
                    called.append([s.keyword for s in shows]) or {"ok": True, "submitted": []}
                )
                res2 = svc.check_subscriptions_once()
                self.assertTrue(res2.get("ok"))
                self.assertEqual(called, [["百武装战记"]])  # 已去重
                self.assertEqual(svc._known_sub_keys, {"1:old", "2:new"})
            finally:
                svc.stop()


class RoadmapP0P1ImprovementsTest(unittest.TestCase):
    def test_organize_cache_and_exponential_backoff(self):
        from anime115.anime_jobs import JobConfig, Node, run_organize

        list_calls = []

        class _Sess:
            def check_login(self):
                return True

            def list_offline(self, page=1):
                if page > 1:
                    return {"tasks": [], "page_count": 1}
                return {"tasks": [{"info_hash": "a" * 40, "status": 2, "name": "MissingShow", "file_id": "999"}], "page_count": 1}

            def list_dir(self, path):
                list_calls.append(path)
                if path == "/离线下载/动漫/20261128":
                    return [Node("/离线下载/动漫/20261128/DirA", "DirA", True)]
                return []

            def sleep(self, _s):
                pass

        tasks = [{"infohash": "a" * 40, "show": "MissingShow", "season": 1, "episode": 1, "inbox": "/离线下载/动漫/20261128", "status": "submitted"}]
        cfg = JobConfig(dry_run=False, library_root="/动漫", organize_backoff=True)
        res1 = run_organize(tasks, _Sess(), cfg)
        self.assertTrue(res1["ok"])
        self.assertEqual(tasks[0]["organize_backoff_count"], 1)
        self.assertGreater(tasks[0]["next_organize_at"], 0)
        calls_after_first = len(list_calls)

        # 冷却期内再次调用 run_organize，应直接跳过，不再探目录
        res2 = run_organize(tasks, _Sess(), cfg)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["moves"], [])
        self.assertEqual(len(list_calls), calls_after_first)

    def test_18_char_pickcode_and_api_token_auth(self):
        from standalone.play import is_valid_pickcode, verify_api_token

        # 兼容 17 位与 18 位 pickcode
        self.assertTrue(is_valid_pickcode("ayh5lcchofu1ghfcl"))
        self.assertTrue(is_valid_pickcode("fbircktbdn5oe8wsmo"))
        self.assertFalse(is_valid_pickcode("bad"))
        self.assertFalse(is_valid_pickcode("fbircktbdn5oe8ws-!"))

        # 未配置令牌时放行；配置令牌后校验 X-API-Key / Bearer / query token
        self.assertTrue(verify_api_token("", {}))
        self.assertFalse(verify_api_token("secret-token-123", {}))
        self.assertFalse(verify_api_token("secret-token-123", {"X-API-Key": "wrong"}))
        self.assertTrue(verify_api_token("secret-token-123", {"X-API-Key": "secret-token-123"}))
        self.assertTrue(verify_api_token("secret-token-123", {"Authorization": "Bearer secret-token-123"}))
        self.assertTrue(verify_api_token("secret-token-123", {}, query_token="secret-token-123"))

    def test_sqlite_online_backup_and_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "anime115.db")
            store.set_kv("hello", "world")
            bdir = Path(tmp) / "backup"
            bdir.mkdir()
            # 预先放 3 个旧快照测试 keep=2 滚动清理
            for old_day in ("20261120", "20261121", "20261122"):
                (bdir / f"anime115-{old_day}.db").write_bytes(b"old")
            res = store.backup_db(bdir, keep=2)
            self.assertTrue(res["ok"])
            self.assertEqual(res["kept"], 2)
            self.assertEqual(res["pruned"], 2)
            self.assertTrue(Path(res["path"]).is_file())
            # 确认备份库可读且内容完整
            conn = sqlite3.connect(res["path"])
            try:
                val = conn.execute("SELECT value FROM kv WHERE key='hello'").fetchone()[0]
                self.assertEqual(json.loads(val), "world")
            finally:
                conn.close()

    def test_airing_schedule_turbo_poller(self):
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "ANIME115_DB_PATH": str(Path(tmp) / "a.db")})
            svc = AnimeService(cfg)
            try:
                s1 = Show(keyword="今天开播番", tmdb_id=1001, season=1)
                s2 = Show(keyword="已抓完番", tmdb_id=1002, season=1)
                svc.watcher.load_all = lambda *a, **kw: ([s1, s2], [], {}, [])
                svc.tmdb.airing_episodes_today = lambda tid, moment=None: [(1, 8)] if tid in (1001, 1002) else []
                # 标记 s2 的 S01E08 已入库
                svc.store.save_seen({
                    "hashes": {"f" * 40: {"status": "moved"}},
                    "episodes": {"已抓完番|1|8": "f" * 40},
                })
                triggered = []
                svc.run_shows_now = lambda shows, caps, trigger="daily": (
                    triggered.append(([s.keyword for s in shows], trigger)) or {"ok": True, "submitted": []}
                )
                res = svc.check_airing_once()
                self.assertTrue(res["ok"])
                self.assertEqual(triggered, [(["今天开播番"], "airing_turbo")])
            finally:
                svc.stop()


class ReviewFixesB1242a1Test(unittest.TestCase):
    def test_h1_turbo_window_disables_organize_backoff(self):
        import time
        from anime115.anime_jobs import Node
        from standalone.runner import AnimeService

        class _Sess:
            def check_login(self):
                return True

            def list_offline(self, page=1):
                if page > 1:
                    return {"tasks": [], "page_count": 1}
                return {
                    "tasks": [{"info_hash": "b" * 40, "status": 2, "name": "TurboShow", "file_id": "101"}],
                    "page_count": 1,
                }

            def list_dir(self, path):
                if path == "/离线下载/动漫/20261129":
                    return [Node("/离线下载/动漫/20261129/Other", "Other", True)]
                return []

            def sleep(self, _s):
                pass

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "ANIME115_DB_PATH": str(Path(tmp) / "a.db"),
                    "ORGANIZE_BACKOFF": "true",
                    "DRY_RUN": "false",
                    "LIBRARY_ROOT": "/动漫",
                }
            )
            svc = AnimeService(cfg)
            try:
                svc.watcher.load_all = lambda *a, **kw: ([], [], {}, [])
                svc._session = lambda: _Sess()
                svc.store.save_tasks([
                    {
                        "infohash": "b" * 40,
                        "show": "TurboShow",
                        "season": 1,
                        "episode": 1,
                        "inbox": "/离线下载/动漫/20261129",
                        "status": "submitted",
                    }
                ])

                # Turbo 激活期间：首次 leave 不设退避，下一轮仍纳入 work
                svc._turbo_until = time.monotonic() + 300
                res1 = svc.execute_organize()
                self.assertTrue(res1["ok"])
                self.assertEqual(len(res1["moves"]), 1)
                saved1 = svc.store.load_tasks()[0]
                self.assertNotIn("next_organize_at", saved1)
                self.assertNotIn("organize_backoff_count", saved1)
                self.assertEqual(svc.store.due_pending_task_count(), 1)

                res2 = svc.execute_organize()
                self.assertTrue(res2["ok"])
                self.assertEqual(len(res2["moves"]), 1)

                # Turbo 结束后的空闲轮：按 cfg.organize_backoff 正常生效并跳过冷却期
                svc._turbo_until = 0.0
                res3 = svc.execute_organize()
                self.assertTrue(res3["ok"])
                self.assertEqual(len(res3["moves"]), 1)
                saved3 = svc.store.load_tasks()[0]
                self.assertEqual(saved3["organize_backoff_count"], 1)
                self.assertGreater(saved3["next_organize_at"], time.time())
                self.assertEqual(svc.store.due_pending_task_count(), 0)

                res4 = svc.execute_organize()
                self.assertTrue(res4["ok"])
                self.assertEqual(res4["moves"], [])

                # 再次进入 turbo：即使任务带有冷却时间戳，也不因退避跳过
                svc._turbo_until = time.monotonic() + 300
                res5 = svc.execute_organize()
                self.assertTrue(res5["ok"])
                self.assertEqual(len(res5["moves"]), 1)
            finally:
                svc.stop()

    def test_m1_organize_exception_branch_applies_backoff(self):
        import time
        from unittest.mock import patch
        import anime115.anime_jobs as anime_jobs
        from anime115.anime_jobs import JobConfig, run_organize

        class _Sess:
            def check_login(self):
                return True

            def list_offline(self, page=1):
                if page > 1:
                    return {"tasks": [], "page_count": 1}
                return {
                    "tasks": [{"info_hash": "c" * 40, "status": 2, "name": "CrashShow", "file_id": "202"}],
                    "page_count": 1,
                }

            def list_dir(self, _path):
                return []

            def sleep(self, _s):
                pass

        tasks = [
            {
                "infohash": "c" * 40,
                "show": "CrashShow",
                "season": 1,
                "episode": 1,
                "inbox": "/离线下载/动漫/20261129",
                "status": "submitted",
            }
        ]
        cfg = JobConfig(dry_run=False, library_root="/动漫", organize_backoff=True)
        with patch.object(anime_jobs, "_organize_one", side_effect=RuntimeError("boom")):
            before = time.time()
            res1 = run_organize(tasks, _Sess(), cfg)
            self.assertTrue(res1["ok"])
            self.assertEqual(len(res1["moves"]), 1)
            self.assertEqual(res1["moves"][0]["reason"], "整理失败")
            self.assertEqual(tasks[0]["organize_backoff_count"], 1)
            self.assertGreaterEqual(tasks[0]["next_organize_at"], before + 590)

            # 冷却期内不再重复触发异常任务
            res2 = run_organize(tasks, _Sess(), cfg)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["moves"], [])

            # 冷却期到期后再次异常，退避计数递增且步长拉长（第二步 1800s）
            tasks[0]["next_organize_at"] = 0
            before2 = time.time()
            res3 = run_organize(tasks, _Sess(), cfg)
            self.assertTrue(res3["ok"])
            self.assertEqual(tasks[0]["organize_backoff_count"], 2)
            self.assertGreaterEqual(tasks[0]["next_organize_at"], before2 + 1790)

    def test_m2_airing_cross_season_absolute_episode_resolution(self):
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "ANIME115_DB_PATH": str(Path(tmp) / "a.db")})
            svc = AnimeService(cfg)
            try:
                show_s1 = Show(keyword="我推的孩子", tmdb_id=203737, season=1)
                show_s3 = Show(keyword="我推的孩子", tmdb_id=203737, season=3)
                caps = {
                    ("我推的孩子", 1): 11,
                    ("我推的孩子", 2): 13,
                    ("我推的孩子", 3): 11,
                }
                svc.watcher.load_all = lambda *a, **kw: ([show_s1, show_s3], [], caps, [])
                # TMDB 合并为单季并报 S1E29（11 + 13 + 5 => S3E5）
                svc.tmdb.airing_episodes_today = lambda tid, moment=None: [(1, 29)] if tid == 203737 else []

                triggered = []
                svc.run_shows_now = lambda shows, c, trigger="daily": (
                    triggered.append(([(s.keyword, s.season) for s in shows], trigger))
                    or {"ok": True, "submitted": []}
                )

                # 未入库时：应换算成 S03E05 并仅命中第 3 季订阅，不漏抢也不误触第 1 季
                res1 = svc.check_airing_once()
                self.assertTrue(res1["ok"])
                self.assertEqual(res1["airing_due"], ["我推的孩子 (S03E05)"])
                self.assertEqual(triggered, [([("我推的孩子", 3)], "airing_turbo")])

                # 已以换算后的键 我推的孩子|3|5 入库时：应正确匹配 seen，不误判 missing、不重复搜
                triggered.clear()
                svc.store.save_seen({
                    "hashes": {"d" * 40: {"status": "moved"}},
                    "episodes": {"我推的孩子|3|5": "d" * 40},
                })
                res2 = svc.check_airing_once()
                self.assertTrue(res2["ok"])
                self.assertEqual(res2["airing_due"], [])
                self.assertEqual(triggered, [])
            finally:
                svc.stop()

    def test_l1_cached_organize_session_ensure_dir_invalidates_parent(self):
        from anime115.anime_jobs import Node, _CachedOrganizeSession

        list_calls = []

        class _Inner:
            def __init__(self):
                self.tree = {
                    "/动漫": [],
                    "/动漫/番剧": [],
                }

            def list_dir(self, path):
                list_calls.append(path)
                return list(self.tree.get(path, []))

            def ensure_dir(self, path):
                self.tree["/动漫"] = [Node("/动漫/番剧", "番剧", True)]
                self.tree["/动漫/番剧"] = [Node("/动漫/番剧/Season 01", "Season 01", True)]
                self.tree[path] = []
                return Node(path, "Season 01", True)

        inner = _Inner()
        cached = _CachedOrganizeSession(inner)

        # 预热父级与祖父级目录缓存
        self.assertEqual(cached.list_dir("/动漫"), [])
        self.assertEqual(cached.list_dir("/动漫/番剧"), [])
        # 命中缓存不增加底层调用
        self.assertEqual(cached.list_dir("/动漫/番剧"), [])
        self.assertEqual(list_calls.count("/动漫/番剧"), 1)
        self.assertEqual(list_calls.count("/动漫"), 1)

        # 新建子目录后，父级（及连带建出的上级）list_dir 缓存均应失效并重新读取
        cached.ensure_dir("/动漫/番剧/Season 01")
        parent_entries = cached.list_dir("/动漫/番剧")
        self.assertEqual([n.name for n in parent_entries], ["Season 01"])
        self.assertEqual(list_calls.count("/动漫/番剧"), 2)

        grandparent_entries = cached.list_dir("/动漫")
        self.assertEqual([n.name for n in grandparent_entries], ["番剧"])
        self.assertEqual(list_calls.count("/动漫"), 2)


class AuditSixIssuesFixesTest(unittest.TestCase):
    def test_fix1_unfinished_offline_applies_backoff_and_failed_retires(self):
        import time
        from anime115.anime_jobs import JobConfig, run_organize

        class _Sess:
            def __init__(self, st_code):
                self.st_code = st_code

            def check_login(self):
                return True

            def list_offline(self, page=1):
                if page > 1:
                    return {"tasks": [], "page_count": 1}
                return {
                    "tasks": [{"info_hash": "1" * 40, "status": self.st_code, "percentDone": 0, "name": "Stalled"}],
                    "page_count": 1,
                }

            def list_dir(self, _p):
                return []

            def sleep(self, _s):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "a.db")
            tasks = [{"infohash": "1" * 40, "show": "杜鹃的婚约", "season": 2, "episode": 11, "status": "submitted"}]
            store.save_tasks(tasks)
            self.assertEqual(store.due_pending_task_count(), 1)

            cfg = JobConfig(dry_run=False, library_root="/动漫", organize_backoff=True)
            res = run_organize(tasks, _Sess(1), cfg)
            self.assertTrue(res["ok"])
            store.save_tasks(tasks)
            # 0% 死种任务也必须写入退避时间戳，避免 due_tasks 永远 > 0 每 5 分钟空翻页
            self.assertEqual(store.due_pending_task_count(), 0)
            self.assertEqual(tasks[0]["organize_reason"], "115 离线未完成")

            # 115 明确报错状态连续 3 次后自动归档为 no_pack，释放死任务以便换源
            fail_tasks = [{"infohash": "1" * 40, "show": "杜鹃的婚约", "season": 2, "episode": 11, "status": "submitted"}]
            no_backoff_cfg = JobConfig(dry_run=False, library_root="/动漫", organize_backoff=False)
            for _ in range(3):
                run_organize(fail_tasks, _Sess(-1), no_backoff_cfg)
            self.assertEqual(fail_tasks[0]["status"], "no_pack")

    def test_fix2_turbo_hashes_only_exempt_new_tasks_not_sleeping_old_tasks(self):
        import time
        from anime115.anime_jobs import Node
        from standalone.runner import AnimeService

        probed_dirs = []

        class _Sess:
            def check_login(self):
                return True

            def list_offline(self, page=1):
                if page > 1:
                    return {"tasks": [], "page_count": 1}
                return {
                    "tasks": [
                        {"info_hash": "a" * 40, "status": 2, "name": "OldStuck", "file_id": "1"},
                        {"info_hash": "b" * 40, "status": 2, "name": "NewFresh", "file_id": "2"},
                    ],
                    "page_count": 1,
                }

            def list_dir(self, path):
                probed_dirs.append(path)
                if path in ("/离线下载/动漫/old", "/离线下载/动漫/new"):
                    return [Node(path + "/Sub", "Sub", True)]
                return []

            def sleep(self, _s):
                pass

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "ANIME115_DB_PATH": str(Path(tmp) / "a.db"),
                    "ORGANIZE_BACKOFF": "true",
                    "LIBRARY_ROOT": "/动漫",
                }
            )
            svc = AnimeService(cfg)
            try:
                svc.watcher.load_all = lambda *a, **kw: ([], [], {}, [])
                svc._session = lambda: _Sess()
                svc.store.save_tasks([
                    {
                        "infohash": "a" * 40,
                        "show": "老卡死番",
                        "season": 1,
                        "episode": 1,
                        "inbox": "/离线下载/动漫/old",
                        "status": "submitted",
                        "organize_backoff_count": 5,
                        "next_organize_at": time.time() + 43200,
                    },
                    {
                        "infohash": "b" * 40,
                        "show": "刚订阅新番",
                        "season": 1,
                        "episode": 1,
                        "inbox": "/离线下载/动漫/new",
                        "status": "submitted",
                    },
                ])
                svc._turbo_hashes = {"b" * 40}
                svc._turbo_until = time.monotonic() + 600
                res = svc.execute_organize()
                self.assertTrue(res["ok"])
                # 仅处理了刚提交的新番 b*40，绝不把睡眠 12h 的老任务 a*40 拉出来探目录
                self.assertEqual([m["task"] for m in res["moves"]], ["b" * 40])
                self.assertNotIn("/离线下载/动漫/old", probed_dirs)
                by_hash = {t["infohash"]: t for t in svc.store.load_tasks()}
                self.assertNotIn("next_organize_at", by_hash["b" * 40])
            finally:
                svc.stop()

    def test_fix3_movies_and_unlabeled_s1_packs_filtered_out(self):
        from anime115.anime_dmhy import SearchOptions, Torrent, select_one
        from anime115.anime_names import Show

        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        opts = SearchOptions(allow_batch=True, require_sub=False)

        s_kono = Show(keyword="为美好的世界献上祝福！", aliases=["Konosuba"], season=1)
        movie1 = Torrent("[7³ACG] 为美好的世界献上祝福！红传说/Konosuba The Movie Legend of Crimson [1080p][BDRip]", "1" * 40, "magnet:?xt=urn:btih:" + "1" * 40, 8_000_000_000, now)
        picks1, _ = select_one(s_kono, [movie1], opts, now)
        self.assertEqual(picks1, [])

        s_goto = Show(keyword="五等分的新娘", aliases=["Go-toubun no Hanayome"], season=1)
        movie2 = Torrent("[XKsub&LoliHouse] 电影 五等分的新娘 / Eiga Go-toubun no Hanayome [BDRip 1080p]", "2" * 40, "magnet:?xt=urn:btih:" + "2" * 40, 9_000_000_000, now)
        picks2, _ = select_one(s_goto, [movie2], opts, now)
        self.assertEqual(picks2, [])

        # 订阅第 2 季时，无季标记的第 1 季整包不得被当成 S2 选入
        s_maou_s2 = Show(keyword="异世界魔王与召唤少女的奴隶魔术", aliases=["Isekai Maou"], season=2)
        s1_bd = Torrent("[H-Enc] 异世界魔王与召唤少女的奴隶魔术 / Isekai Maou (BDRip 1080p HEVC FLAC)", "3" * 40, "magnet:?xt=urn:btih:" + "3" * 40, 15_000_000_000, now)
        picks3, notes3 = select_one(s_maou_s2, [s1_bd], opts, now)
        self.assertEqual(picks3, [])
        self.assertEqual(notes3[0]["reason"], "季数不对")

    def test_fix4_pack_with_trailing_sp_and_storyboard_subdir_moves_valid_episodes(self):
        from anime115.anime_jobs import Node, _decide_move

        pack = "/离线下载/动漫/20261128/[LoliHouse] TenPuru [01-13][WebRip 1080p]"
        files = [
            Node(f"{pack}/[LoliHouse] TenPuru - {ep:02d} [WebRip 1080p].mkv", f"[LoliHouse] TenPuru - {ep:02d} [WebRip 1080p].mkv", False, 500_000_000)
            for ep in range(1, 14)
        ]
        # 混入故事板子目录和 .5 总集篇，均应被自动忽略
        files.append(Node(f"{pack}/故事板/[TenPuru][Storyboard][26].mkv", "[TenPuru][Storyboard][26].mkv", False, 200_000_000))
        files.append(Node(f"{pack}/[LoliHouse] TenPuru - 07.5 [WebRip 1080p].mkv", "[LoliHouse] TenPuru - 07.5 [WebRip 1080p].mkv", False, 300_000_000))

        caps = {("庙不可言", 1): 12}
        d = _decide_move({"show": "庙不可言", "season": 1, "episode": 1, "title": "[LoliHouse] 庙不可言 / TenPuru [01-12+SP]"}, files, "/动漫", pack, caps)
        self.assertEqual(d["action"], "move")
        self.assertEqual([it["episode"] for it in d["items"]], list(range(1, 13)))

        # 安全边界校验：无明确 S2 标记的 12 集包绝不能被裁成 1..10 塞进第 2 季
        s1_files = [
            Node(f"/pack/Isekai Maou - {ep:02d}.mkv", f"Isekai Maou - {ep:02d}.mkv", False, 500_000_000)
            for ep in range(1, 13)
        ]
        d_refuse = _decide_move(
            {"show": "异世界魔王", "season": 2, "episode": 0, "title": "异世界魔王 Isekai Maou BDRip"},
            s1_files,
            "/动漫",
            "/pack/Isekai Maou BDRip",
            {("异世界魔王", 2): 10},
        )
        self.assertEqual(d_refuse["action"], "leave")
        self.assertIn("上限", d_refuse["reason"])

    def test_fix5_roman_numeral_seasons_ii_iii_iv_parsed_accurately(self):
        from anime115.anime_names import explicit_season, parse_episode

        self.assertEqual(parse_episode("【悠哈璃羽字幕社】[灵能百分百_Mob Psycho 100 III][12][x264 1080p][CHT].mp4"), (3, 12))
        self.assertEqual(parse_episode("[ANi] 哥布林殺手 II - 07 [1080P][Baha][WEB-DL][CHT].mp4"), (2, 7))
        self.assertEqual(explicit_season("[Overlord IV][01-13][1080P]"), 4)
        # OVA IV 中的罗马数字不能误当成第 4 季
        self.assertIsNone(explicit_season("[八重樱字幕组][噬血狂袭 OVA IV][01-04][1080P]"))

    def test_fix6_empty_airing_turbo_does_not_flood_recent_runs(self):
        import types
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "ANIME115_DB_PATH": str(Path(tmp) / "a.db")})
            svc = AnimeService(cfg)
            try:
                svc.sources.search_show = lambda s, cancel=None: []
                svc._session = lambda: type(
                    "S",
                    (),
                    {
                        "close": lambda self: None,
                        "check_login": lambda self: True,
                        "quota": lambda self: {"surplus": 100},
                        "list_dir": lambda self, _p: [],
                        "ensure_dir": lambda self, p: types.SimpleNamespace(path=p, fileid="12345"),
                    },
                )()
                res = svc.run_shows_now([Show(keyword="佐藤同学", season=1)], {}, trigger="airing_turbo")
                self.assertTrue(res["ok"])
                # 未出种的空抢更不写入 runs 历史表
                self.assertEqual(svc.store.recent_runs(10), [])
                # 手动或定时 daily 仍正常记录历史
                res2 = svc.run_shows_now([Show(keyword="佐藤同学", season=1)], {}, trigger="daily")
                self.assertTrue(res2["ok"])
                self.assertEqual(len(svc.store.recent_runs(10)), 1)
            finally:
                svc.stop()


class DeadSeedHealerTest(unittest.TestCase):
    def test_classify_dead_seed_boundaries(self):
        from standalone.healer import classify_dead_seed

        now = 1_800_000_000.0
        old_iso = datetime.fromtimestamp(now - 7 * 3600, tz=timezone.utc).isoformat()
        fresh_iso = datetime.fromtimestamp(now - 2 * 3600, tz=timezone.utc).isoformat()

        # 0% 超 6 小时 -> 死种
        dead, why = classify_dead_seed({"status": "submitted", "at": old_iso}, {"status": 1, "percentDone": 0}, now_ts=now, dead_seed_hours=6)
        self.assertTrue(dead)
        self.assertIn("0%死种停滞", why)

        # 0% 未满 6 小时 -> 继续等待
        dead2, _ = classify_dead_seed({"status": "submitted", "at": fresh_iso}, {"status": 1, "percentDone": 0}, now_ts=now, dead_seed_hours=6)
        self.assertFalse(dead2)

        # status=-1 离线失败超过宽限期 -> 立即判死
        fail_iso = datetime.fromtimestamp(now - 1800, tz=timezone.utc).isoformat()
        dead3, why3 = classify_dead_seed({"status": "submitted", "at": fail_iso}, {"status": -1, "percentDone": 0}, now_ts=now, dead_seed_hours=6)
        self.assertTrue(dead3)
        self.assertIn("status=-1", why3)

        # 已完成 (percentDone=100 或有 file_id) 绝不误判为死种
        dead4, _ = classify_dead_seed({"status": "submitted", "at": old_iso}, {"status": 2, "percentDone": 100, "file_id": "999"}, now_ts=now, dead_seed_hours=6)
        self.assertFalse(dead4)

    def test_execute_heal_deletes_115_blacklists_dead_hash_and_regrabs_healthy_source(self):
        import types
        from anime115.anime_dmhy import Torrent
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        dead_ih = "a" * 40
        good_ih = "b" * 40
        now_dt = datetime.now(timezone.utc)
        old_iso = datetime.fromtimestamp(now_dt.timestamp() - 8 * 3600, tz=timezone.utc).isoformat()

        deleted_hashes: list[tuple[str, bool]] = []
        added_magnets: list[str] = []

        class FakeSession:
            cancel = None

            def close(self):
                pass

            def check_login(self):
                return True

            def sleep(self, _s):
                pass

            def quota(self):
                return {"data": {"surplus": 100}}

            def list_dir(self, _p):
                return []

            def ensure_dir(self, p):
                return types.SimpleNamespace(path=p, fileid="88888")

            def list_offline(self, page=1):
                return {
                    "data": {
                        "page": 1,
                        "page_count": 1,
                        "count": 1,
                        "tasks": [{"info_hash": dead_ih, "status": 1, "percentDone": 0, "add_time": int(now_dt.timestamp() - 8 * 3600)}],
                    }
                }

            def delete_offline(self, ih, delete_files=False):
                deleted_hashes.append((ih, delete_files))
                return {"state": True}

            def add_offline(self, magnet, _folder):
                added_magnets.append(magnet)
                return {"state": True, "code": 0, "data": {}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "ANIME115_DB_PATH": str(Path(tmp) / "heal.db"),
                    "DRY_RUN": "false",
                    "WATCHLIST": "灵能百分百 | Mob Psycho 100 | season=3",
                }
            )
            svc = AnimeService(cfg)
            try:
                svc.store.save_tasks([
                    {
                        "infohash": dead_ih,
                        "show": "灵能百分百",
                        "season": 3,
                        "episode": 12,
                        "title": "[UHA-WINGS][Mob Psycho 100 S3][12][1080p][CHS].mp4",
                        "folder": "/离线下载/动漫/20261130",
                        "status": "submitted",
                        "at": old_iso,
                    }
                ])
                svc.store.save_seen({
                    "hashes": {
                        dead_ih: {
                            "at": old_iso,
                            "show": "灵能百分百",
                            "season": 3,
                            "episode": 12,
                            "status": "submitted",
                            "folder": "/离线下载/动漫/20261130",
                            "title": "[UHA-WINGS][Mob Psycho 100 S3][12][1080p][CHS].mp4",
                        }
                    },
                    "episodes": {"灵能百分百|3|12": dead_ih},
                })
                svc._session = lambda: FakeSession()
                svc.sources.search_show = lambda _s, cancel=None: [
                    Torrent("[UHA-WINGS][Mob Psycho 100 S3][12][1080p][CHS].mp4", dead_ih, f"magnet:?xt=urn:btih:{dead_ih}", 450_000_000, now_dt),
                    Torrent("[LoliHouse] Mob Psycho 100 III - 12 [WebRip 1080p][简繁内封].mkv", good_ih, f"magnet:?xt=urn:btih:{good_ih}", 520_000_000, now_dt),
                ]

                res = svc.execute_heal(dead_seed_hours=6, regrab=True)
                self.assertTrue(res["ok"])
                self.assertEqual(res["healed_count"], 1)
                self.assertEqual(deleted_hashes, [(dead_ih, False)])
                # 自动换源重抓应跳过被拉黑的 dead_ih，成功提交备用源 good_ih
                self.assertEqual(res["regrab"]["submitted"], 1)
                self.assertEqual(added_magnets, [f"magnet:?xt=urn:btih:{good_ih}"])

                seen_after = svc.store.load_seen()
                self.assertEqual(seen_after["hashes"][dead_ih]["status"], "dead_seed")
                self.assertEqual(seen_after["episodes"]["灵能百分百|3|12"], good_ih)
            finally:
                svc.stop()


class IntroSkipTest(unittest.TestCase):
    def test_format_chapter_time_and_aniskip_validation(self):
        from standalone.emby import format_chapter_time
        from standalone.intro_skip import parse_aniskip_response

        self.assertEqual(format_chapter_time(85.5), "00:01:25.500")
        self.assertEqual(format_chapter_time(6.576), "00:00:06.576")

        sample = {
            "found": True,
            "results": [
                {"skipType": "op", "interval": {"startTime": 6.576, "endTime": 96.576}},
                {"skipType": "ed", "interval": {"startTime": 1320.0, "endTime": 1410.0}},
            ],
        }
        op, ed = parse_aniskip_response(sample, runtime_sec=1420.0)
        self.assertEqual(op, (6.576, 96.576))
        self.assertEqual(ed, (1320.0, 1410.0))

        # 超出正片实际时长的异常时间轴应被过滤
        op2, ed2 = parse_aniskip_response(sample, runtime_sec=1200.0)
        self.assertEqual(op2, (6.576, 96.576))
        self.assertIsNone(ed2)

    def test_sync_episodes_writes_markers_and_persists_done_cache(self):
        from standalone.emby import EmbyClient
        from standalone.intro_skip import IntroSkipper

        written_calls = []

        class FakeEmby(EmbyClient):
            def __init__(self):
                super().__init__("http://emby.local:8096", "key")

            def has_chapter_api(self, force_check=False):
                return True

            def list_library_episodes(self, library_name, fields=""):
                return [
                    {
                        "Id": "4994",
                        "SeriesName": "葬送的芙莉莲",
                        "ParentIndexNumber": 1,
                        "IndexNumber": 2,
                        "RunTimeTicks": 14_400_000_000,
                        "Chapters": [],
                        "Path": "/media/动漫/葬送的芙莉莲 (2023)/Season 01/葬送的芙莉莲 - S01E02 - [Nekomoe] Sousou no Frieren [02].strm",
                    }
                ]

            def set_intro_markers(self, item_id, op_range, ed_range=None, *, force=False):
                written_calls.append((item_id, op_range, ed_range))
                return {"action": "written", "item_id": str(item_id)}

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "intro.db")
            skipper = IntroSkipper(FakeEmby(), store=store)
            try:
                skipper._arm_mal_ids = lambda tid: [52991] if tid == 209867 else []
                skipper.fetch_skip_times = lambda mid, ep, runtime_sec=0.0: ((6.5, 96.5), (1325.0, 1415.0))

                r1 = skipper.sync_episodes("动漫", show_meta_of=lambda _s, _sn: (209867, ["Sousou no Frieren"]))
                self.assertTrue(r1["ok"])
                self.assertEqual(r1["written"], 1)
                self.assertEqual(len(written_calls), 1)

                # 二次执行幂等跳过（命中 intro_skip_done 缓存）
                r2 = skipper.sync_episodes("动漫", show_meta_of=lambda _s, _sn: (209867, ["Sousou no Frieren"]))
                self.assertEqual(r2["written"], 0)
                self.assertEqual(len(written_calls), 1)
            finally:
                skipper.close()


class WatchStewardAndAssistantTest(unittest.TestCase):
    def test_watch_steward_prewarms_next_episode_strm_and_near_end_refresh(self):
        from standalone.runner import AnimeService
        from standalone.steward import extract_pickcode_from_strm

        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "media"
            season_dir = strm_root / "葬送的芙莉莲 (2023)" / "Season 01"
            season_dir.mkdir(parents=True)
            ep1 = season_dir / "葬送的芙莉莲 - S01E01 - [VCB-Studio] Frieren [01][BDRip 1080p].strm"
            ep2 = season_dir / "葬送的芙莉莲 - S01E02 - [VCB-Studio] Frieren [02][BDRip 1080p].strm"
            ep1.write_text("https://mp.yuanhot.top:8443/api/v1/plugin/Av115Scraper/redirect?pickcode=abcd1234abcd12345&file_name=ep1.mkv\n", encoding="utf-8")
            ep2.write_text("https://mp.yuanhot.top:8443/api/v1/plugin/Av115Scraper/redirect?pickcode=efgh5678efgh56789&file_name=ep2.mkv\n", encoding="utf-8")

            pc, fname = extract_pickcode_from_strm(ep2)
            self.assertEqual(pc, "efgh5678efgh56789")
            self.assertEqual(fname, "ep2.mkv")

            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "ANIME115_DB_PATH": str(Path(tmp) / "w.db"),
                    "STRM_ROOT": str(strm_root),
                    "COOKIE_115": "UID=123_A1; CID=1; SEID=1",
                }
            )
            svc = AnimeService(cfg)
            resolved_calls: list[tuple[str, str]] = []
            try:
                svc.resolver.resolve = lambda code, ua="": (resolved_calls.append((code, ua)) or "https://cdn.115.com/ep2.mkv")
                svc.subtitles.backfill_path = lambda p, aliases=(): {"action": "written", "path": str(p.with_suffix(".chi.default.ass"))}

                # 阶段 1：开播 12% 触发下一集直链 + 简中字幕预热
                r1 = svc.watch_steward.handle_playback_signal(
                    path=str(ep1),
                    series_name="葬送的芙莉莲",
                    season=1,
                    episode=1,
                    progress_pct=12.0,
                    user="wyh",
                )
                self.assertTrue(r1["prewarmed"])
                self.assertEqual(resolved_calls, [("efgh5678efgh56789", "")])

                # 同一阶段重复轮询不重复打 115
                r_dup = svc.watch_steward.handle_playback_signal(
                    path=str(ep1),
                    series_name="葬送的芙莉莲",
                    season=1,
                    episode=1,
                    progress_pct=35.0,
                    user="wyh",
                )
                self.assertEqual(r_dup.get("cached_stage"), 1)
                self.assertEqual(len(resolved_calls), 1)

                # 阶段 2：播放到 80% 临近片尾再次续热直链，确保切集 0 延迟
                r2 = svc.watch_steward.handle_playback_signal(
                    path=str(ep1),
                    series_name="葬送的芙莉莲",
                    season=1,
                    episode=1,
                    progress_pct=80.0,
                    user="wyh",
                )
                self.assertTrue(r2["prewarmed"])
                self.assertEqual(len(resolved_calls), 2)
                self.assertEqual(len(svc.watch_steward.recent_events()), 2)
            finally:
                svc.stop()

    def test_cursor_model_guard_and_tool_execution_loop(self):
        from unittest.mock import patch
        from standalone.runner import AnimeService
        from standalone.steward import normalize_cursor_model
        from standalone.ui import render_cockpit_html

        # 严禁使用 qwen，自动归一到 cursor/auto
        self.assertEqual(normalize_cursor_model("qwen3.7-max"), "cursor/auto")
        self.assertEqual(normalize_cursor_model(""), "cursor/auto")
        self.assertEqual(normalize_cursor_model("grok-4.7@500k"), "cursor/grok-4.7@500k")

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "ANIME115_DB_PATH": str(Path(tmp) / "ast.db"),
                    "LLM_BASE_URL": "http://192.168.3.9:3430/v1",
                    "LLM_API_KEY": "test-key",
                    "LLM_MODEL": "qwen4-max",
                }
            )
            self.assertEqual(cfg.llm_model, "cursor/auto")
            html = render_cockpit_html()
            self.assertIn("cursor/auto", html)
            self.assertNotIn("qwen", html.lower())

            svc = AnimeService(cfg)
            try:
                svc.store.save_tasks([
                    {
                        "infohash": "c" * 40,
                        "show": "测试番剧",
                        "season": 1,
                        "episode": 5,
                        "title": "Test Ep5",
                        "status": "submitted",
                        "next_organize_at": 9999999999.0,
                    }
                ])
                act_res = svc.task_action("cccccccc", "archive")
                self.assertTrue(act_res["ok"])
                self.assertEqual(svc.store.pending_task_count(), 0)

                cap_res = svc.set_dynamic_season_cap("死神", 1, 366)
                self.assertTrue(cap_res["ok"])
                self.assertIn("死神|1=366", svc._merged_cap_overrides())

                # 模拟 Magpie OpenAI 兼容端点两轮 tool_calls 交互
                fake_responses = [
                    {
                        "model": "cursor/auto",
                        "choices": [
                            {
                                "message": {
                                    "content": None,
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {"name": "get_system_overview", "arguments": "{}"},
                                        }
                                    ],
                                }
                            }
                        ],
                    },
                    {
                        "model": "cursor/auto",
                        "choices": [{"message": {"content": "当前待整理队列为 0，服务运行正常。"}}],
                    },
                ]

                class FakeResp:
                    def __init__(self, data):
                        self.status_code = 200
                        self._data = data
                        self.text = json.dumps(data)

                    def json(self):
                        return self._data

                call_idx = {"i": 0}

                def fake_post(self_client, url, headers=None, json=None):
                    self.assertEqual(json["model"], "cursor/auto")
                    idx = call_idx["i"]
                    call_idx["i"] += 1
                    return FakeResp(fake_responses[idx])

                with patch("httpx.Client.post", new=fake_post):
                    ans = svc.assistant.chat("查看服务状态", model="qwen-plus")
                self.assertTrue(ans["ok"])
                self.assertEqual(ans["model"], "cursor/auto")
                self.assertEqual(len(ans["tool_traces"]), 1)
                self.assertEqual(ans["tool_traces"][0]["tool"], "get_system_overview")
                self.assertIn("0", ans["reply"])
            finally:
                svc.stop()

    def test_auto_healer_noop_silent_and_cockpit_ui_contract(self):
        from standalone.runner import AnimeService
        from standalone.ui import render_cockpit_html

        class EmptyOfflineSession:
            cancel = None

            def close(self):
                pass

            def list_offline(self, page=1):
                return {"data": {"page": 1, "page_count": 1, "count": 0, "tasks": []}}

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "ANIME115_DB_PATH": str(Path(tmp) / "contract.db")})
            svc = AnimeService(cfg)
            try:
                svc._session = lambda: EmptyOfflineSession()
                # 仅存在已落地但整理跳过的老任务时，不应触发死种翻页巡检
                svc.store.save_tasks([
                    {"infohash": "d" * 40, "show": "旧番", "season": 1, "episode": 1, "status": "submitted", "organize_reason": "uncertain"}
                ])
                self.assertFalse(svc._has_heal_candidates())

                # 存在仍在等待 115 下载的任务时，应允许死种巡检
                svc.store.save_tasks([
                    {"infohash": "e" * 40, "show": "新番", "season": 1, "episode": 2, "status": "submitted", "organize_reason": "115 离线未完成"}
                ])
                self.assertTrue(svc._has_heal_candidates())

                # auto_healer 空巡检不写入 runs 历史表；手动触发仍记录
                r_auto = svc.execute_heal(trigger="auto_healer", regrab=False)
                self.assertTrue(r_auto["ok"])
                self.assertEqual(svc.store.recent_runs(10), [])
                r_man = svc.execute_heal(trigger="manual", regrab=False)
                self.assertTrue(r_man["ok"])
                self.assertEqual(len(svc.store.recent_runs(10)), 1)

                # 前后端字段契约校验：UI 必须读取真实熔断字段 cooling_seconds，且 cockpit_snapshot 包含全部渲染主键
                svc.sources.breaker.record_failure("dmhy", "429")
                svc.sources.breaker.record_failure("dmhy", "429")
                snap = svc.cockpit_snapshot(include_shows=True)
                for key in (
                    "offline_quota", "task_counts", "pending_tasks", "due_tasks",
                    "sources", "active_sessions", "watch_events", "intro_skip_count",
                    "subscriptions", "queue_tasks", "dead_seed_tasks", "recent_runs",
                ):
                    self.assertIn(key, snap)
                self.assertIn("cooling_seconds", snap["sources"]["dmhy"])
                self.assertGreater(snap["sources"]["dmhy"]["cooling_seconds"], 0)

                html = render_cockpit_html()
                self.assertIn("cooling_seconds", html)
                self.assertNotIn("cooldown_remaining_s", html)
                self.assertNotIn("info.available", html)
            finally:
                svc.stop()


class MissingEpisodeHunterTest(unittest.TestCase):
    def test_search_missing_queries_all_five_sources_without_short_circuit(self):
        from anime115.anime_names import Show

        agg = MultiSourceAggregator(["anime_garden", "mikan", "nyaa", "acgnx", "dmhy"])
        called: list[tuple[str, str, int]] = []

        def fake_fetch(provider: str, keyword: str, page: int = 1):
            called.append((provider, keyword, page))
            return []

        agg.fetch_provider = fake_fetch
        try:
            s = Show(keyword="葬送的芙莉莲", aliases=["Sousou no Frieren"], season=1)
            agg.search_missing(s, [15, 16])
            providers_hit = {p for p, _kw, _pg in called}
            self.assertEqual(providers_hit, {"anime_garden", "mikan", "nyaa", "acgnx", "dmhy"})
            self.assertTrue(any("15" in kw for _p, kw, _pg in called))
            self.assertTrue(any("Sousou no Frieren 15" == kw for p, kw, _pg in called if p == "nyaa"))

            # 大片缺集模式应触发 anime_garden 翻页 (page=2) + 全源合集词
            called.clear()
            s2 = Show(keyword="无职转生", aliases=["Mushoku Tensei"], season=2)
            agg.search_missing(s2, list(range(1, 13)))
            self.assertTrue(any(p == "anime_garden" and pg == 2 for p, _kw, pg in called))
            self.assertTrue(any(p == "nyaa" and "BDRip" in kw for p, kw, _pg in called))
        finally:
            agg.close()

    def test_funnel_excludes_unaired_episodes_and_merges_split_folders(self):
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "media"
            # 分裂目录场景：同番 1~4 在短名带年份目录，5~12 在长副标题目录
            d1 = strm_root / "落第贤者的学院无双 (2026)" / "Season 01"
            d2 = strm_root / "落第贤者的学院无双～第二次转生的S级开外挂魔术师冒险录～" / "Season 01"
            d1.mkdir(parents=True)
            d2.mkdir(parents=True)
            for ep in range(1, 5):
                (d1 / f"S01E{ep:02d} - ep{ep}.strm").write_text("http://x\n", encoding="utf-8")
            for ep in range(5, 13):
                (d2 / f"S01E{ep:02d} - ep{ep}.strm").write_text("http://x\n", encoding="utf-8")

            # 连载番场景：总集数 12，已播 8，本地已有 1~8 -> 缺集必须为 []
            d3 = strm_root / "女友的朋友 (2026)" / "Season 01"
            d3.mkdir(parents=True)
            for ep in range(1, 9):
                (d3 / f"S01E{ep:02d} - ep{ep}.strm").write_text("http://x\n", encoding="utf-8")

            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "ANIME115_DB_PATH": str(Path(tmp) / "f.db"),
                    "STRM_ROOT": str(strm_root),
                }
            )
            svc = AnimeService(cfg)
            try:
                today_iso = datetime.now().strftime("%Y-%m-%d")
                svc.store.set_kv("tmdb_season_bounds", {"day": today_iso, "seasons": {"336654|1": [12, 8]}})
                svc.watcher.load_all = lambda _w, _c: (
                    [
                        Show(keyword="落第贤者的学院无双～第二次转生的S级开外挂魔术师冒险录～", season=1, tmdb_id=999001),
                        Show(keyword="女友的朋友", season=1, tmdb_id=336654),
                    ],
                    [],
                    {("落第贤者的学院无双～第二次转生的S级开外挂魔术师冒险录～", 1): 12, ("女友的朋友", 1): 12},
                    [],
                )
                funnel = svc.build_subscription_funnel(ttl_seconds=0.0)
                by_show = {r["show"]: r for r in funnel}
                self.assertEqual(by_show["落第贤者的学院无双～第二次转生的S级开外挂魔术师冒险录～"]["owned_count"], 12)
                self.assertEqual(by_show["落第贤者的学院无双～第二次转生的S级开外挂魔术师冒险录～"]["missing_episodes"], [])
                self.assertEqual(by_show["女友的朋友"]["aired_total"], 8)
                self.assertEqual(by_show["女友的朋友"]["missing_episodes"], [])
            finally:
                svc.stop()

    def test_two_track_selection_and_false_moved_unlock(self):
        from anime115.anime_dmhy import SearchOptions, Torrent
        from anime115.anime_names import Show
        from standalone.missing_hunter import select_missing_picks, unlock_false_moved_seen

        now = datetime.now(timezone.utc)
        show = Show(keyword="葬送的芙莉莲", aliases=["Sousou no Frieren"], season=1)
        opts = SearchOptions(resolution="1080", require_sub=True, allow_batch=True, lookback_hours=100000)

        # E15 有中字源（含 naive 与 aware 混合发布时间，测试 merge_torrents 归一防 TypeError），E16 只有生肉 BDRip (RAW)
        naive_dt = datetime(2026, 11, 1, 12, 0, 0)
        t_sub15_a = Torrent("[LoliHouse] 葬送的芙莉莲 / Sousou no Frieren - 15 [WebRip 1080p][简繁内封].mkv", "1" * 40, "magnet:?xt=urn:btih:" + "1" * 40, 500_000_000, now)
        t_sub15_b = Torrent("[ANi] 葬送的芙莉莲 / Sousou no Frieren - 15 [1080P][Baha][CHS].mp4", "3" * 40, "magnet:?xt=urn:btih:" + "3" * 40, 480_000_000, naive_dt)
        t_raw16 = Torrent("[Snow-Raws] Sousou no Frieren [16][Ma10p_1080p][BDRip][RAW].mkv", "2" * 40, "magnet:?xt=urn:btih:" + "2" * 40, 800_000_000, now)
        merged = merge_torrents([[t_sub15_a], [t_sub15_b, t_raw16]])
        picks, fb_cnt = select_missing_picks(show, merged, [15, 16], opts, now, allow_raw_fallback=True)
        self.assertEqual(len(picks), 2)
        self.assertEqual(fb_cnt, 1)
        self.assertEqual({p.episode for p in picks}, {15, 16})

        # 假已入库解锁：seen_episodes 标 moved 的 E15 解锁放行新源
        old_ih = "9" * 40
        seen = {
            "hashes": {old_ih: {"status": "moved", "show": "葬送的芙莉莲", "season": 1, "episode": 15}},
            "episodes": {"葬送的芙莉莲|1|15": old_ih},
        }
        unlocked = unlock_false_moved_seen(seen, "葬送的芙莉莲", 1, [15])
        self.assertEqual(unlocked, 1)
        self.assertNotIn("葬送的芙莉莲|1|15", seen["episodes"])
        self.assertEqual(seen["hashes"][old_ih]["status"], "missing_retry")


class FourDimAdmissionGateTest(unittest.TestCase):
    """四维正片准入门槛策略：语义黑名单、外语字幕拦截、季-集防误拆、15MB 物理底线。"""

    def test_valid_small_episode_and_season_dash_episodes_pass(self):
        from anime115.anime_dmhy import SearchOptions, Torrent, _size_gate, score_torrent, select_one
        from anime115.anime_names import Show, parse_episode, parse_episode_range

        now = datetime.now(timezone.utc)
        opts = SearchOptions(resolution="1080", require_sub=True, allow_batch=True, lookback_hours=100000)
        self.assertEqual(opts.min_episode_mb, 15)

        # 116MB 的《女友的朋友》E09 【今晚月色真美】简日内嵌 正常通过
        gf_show = Show(keyword="女友的朋友", season=1)
        gf_ep9 = Torrent(
            "【今晚月色真美】[女友的朋友][09][无修正][1080P][简日内嵌][MP4]",
            "a" * 40,
            "magnet:?xt=urn:btih:" + "a" * 40,
            116 * 1024 * 1024,
            now,
        )
        score, reason = score_torrent(gf_show, gf_ep9, opts, now)
        self.assertIsNotNone(score, reason)
        picks, _notes = select_one(gf_show, [gf_ep9], opts, now)
        self.assertEqual(len(picks), 1)
        self.assertEqual(picks[0].episode, 9)

        # 444MB 的「碧藍之海 3 - 12」、579MB 的「為美好的世界獻上祝福！3 - 13」不再被误当整包拆算
        grand_blue = "[ANi] 碧藍之海 3 - 12 [1080P][Baha][WEB-DL][AAC AVC][CHT].mp4"
        konosuba = "[LoliHouse] 為美好的世界獻上祝福！3 - 13 [WebRip 1080p HEVC-10bit AAC][简繁内封字幕].mkv"
        self.assertIsNotNone(parse_episode(grand_blue))
        self.assertIsNone(parse_episode_range(grand_blue))
        self.assertIsNotNone(parse_episode(konosuba))
        self.assertIsNone(parse_episode_range(konosuba))

        strict_opts = SearchOptions(min_episode_mb=150, max_episode_gb=8, max_pack_gb=120)
        self.assertEqual(_size_gate(grand_blue, 444 * 1024 * 1024, strict_opts), "")
        self.assertEqual(_size_gate(konosuba, 579 * 1024 * 1024, strict_opts), "")

        # 真实集数范围仍按整包识别
        self.assertEqual(parse_episode_range("[字幕组] 碧藍之海 [01-12][1080p]"), (1, 12))
        self.assertEqual(parse_episode_range("Show 05 - 06 [1080p]"), (5, 6))

    def test_semantic_foreign_and_tiny_shell_rejections(self):
        from anime115.anime_dmhy import SearchOptions, Torrent, score_torrent
        from anime115.anime_names import Show

        now = datetime.now(timezone.utc)
        show = Show(keyword="女友的朋友", aliases=["Kanojo no Tomodachi"], season=1)
        opts = SearchOptions(resolution="1080", require_sub=True, allow_batch=True, lookback_hours=100000)

        cases = [
            # 音乐 / OST / Hi-Res / Single
            ("[EAC] 女友的朋友 EDテーマ「恋の記憶」[320K][MP3]", 51 * 1024 * 1024, "非正片/广告"),
            ("女友的朋友 OST原声集 [FLAC]", 142 * 1024 * 1024, "非正片/广告"),
            ("女友的朋友 主題歌 [Hi-Res][96kHz/24bit][FLAC]", 93 * 1024 * 1024, "非正片/广告"),
            ("女友的朋友 OP Single [FLAC]", 120 * 1024 * 1024, "非正片/广告"),
            # 非正片视频 / 图文 / 纯字幕
            ("[组] 女友的朋友 PV2 预告 [1080p]", 45 * 1024 * 1024, "非正片/广告"),
            ("[组] 女友的朋友 NCOP [1080p]", 60 * 1024 * 1024, "非正片/广告"),
            ("[组] 女友的朋友 - 01 纯字幕 外挂字幕包", 20 * 1024 * 1024, "非正片/广告"),
            # 广告 / 垃圾
            ("女友的朋友 - 09 澳门威尼斯人博彩招代理 [1080p]", 200 * 1024 * 1024, "非正片/广告"),
            ("女友的朋友 - 09 破解版.exe", 50 * 1024 * 1024, "非正片/广告"),
            # 外语字幕组
            ("[FênixFansub] Kanojo no Tomodachi - 09 [1080p][PT-BR].mkv", 260 * 1024 * 1024, "外语字幕"),
            ("[Team] Kanojo no Tomodachi - 09 [1080p][VOSTFR].mkv", 260 * 1024 * 1024, "外语字幕"),
            # 10MB 空壳假文件
            ("【今晚月色真美】[女友的朋友][09][1080P][简日内嵌][MP4]", 10 * 1024 * 1024, "体积过小"),
        ]
        for idx, (title, size, expected_reason) in enumerate(cases):
            t = Torrent(title, f"{idx:040x}", f"magnet:?xt=urn:btih:{idx:040x}", size, now)
            score, reason = score_torrent(show, t, opts, now)
            self.assertIsNone(score, f"应被拦截但放行了: {title}")
            self.assertEqual(reason, expected_reason, f"拦截原因不符: {title}")

        # raw fallback (require_sub=False) 仍应拦截外语字幕与音乐 OST
        raw_opts = SearchOptions(resolution="1080", require_sub=False, allow_batch=True, lookback_hours=100000)
        ptbr = Torrent("[FênixFansub] Kanojo no Tomodachi - 09 [1080p][PT-BR].mkv", "b" * 40, "magnet:?xt=urn:btih:" + "b" * 40, 260 * 1024 * 1024, now)
        self.assertEqual(score_torrent(show, ptbr, raw_opts, now), (None, "外语字幕"))

    def test_no_false_positives_on_sp_pack_lpcm_flac_or_album_show(self):
        from anime115.anime_dmhy import SearchOptions, Torrent, score_torrent
        from anime115.anime_names import Show

        now = datetime.now(timezone.utc)
        opts = SearchOptions(resolution="1080", require_sub=True, allow_batch=True, lookback_hours=100000)

        # 含 SP 的正常整包 + FLAC 音轨 + LPCM 不被误杀
        show = Show(keyword="葬送的芙莉莲", season=1)
        sp_pack = Torrent(
            "[VCB-Studio] 葬送的芙莉莲 [01-12+SP][Ma10p_1080p][x265_flac][LPCM][简繁内封]",
            "c" * 40,
            "magnet:?xt=urn:btih:" + "c" * 40,
            18 * 1024 ** 3,
            now,
        )
        score, reason = score_torrent(show, sp_pack, opts, now)
        self.assertIsNotNone(score, reason)

        # 含 Album 番名（无音乐上下文）不被误杀
        wa = Show(keyword="White Album 2", season=1)
        wa_ep = Torrent(
            "[LoliHouse] White Album 2 - 05 [WebRip 1080p HEVC-10bit][简繁内封].mkv",
            "d" * 40,
            "magnet:?xt=urn:btih:" + "d" * 40,
            350 * 1024 * 1024,
            now,
        )
        score, reason = score_torrent(wa, wa_ep, opts, now)
        self.assertIsNotNone(score, reason)

    def test_service_config_min_episode_mb_default_and_explicit(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_default = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp})
            self.assertEqual(cfg_default.min_episode_mb, 15)

            cfg_env = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "MIN_EPISODE_MB": "150"})
            self.assertEqual(cfg_env.min_episode_mb, 150)

            cfg_file = Path(tmp) / "config.json"
            cfg_file.write_text(json.dumps({"min_episode_mb": 42}), encoding="utf-8")
            cfg_loaded = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp}, config_file=cfg_file)
            self.assertEqual(cfg_loaded.min_episode_mb, 42)


class ParsingAndMegaSeasonFixTest(unittest.TestCase):
    def test_2_5_jigen_not_treated_as_half_recap_and_real_recap_still_blocked(self):
        from anime115.anime_jobs import _is_extra_video

        self.assertFalse(_is_extra_video("[LoliHouse] 2.5-jigen no Ririsa - 19 [WebRip 1080p HEVC-10bit AAC].mkv"))
        self.assertFalse(_is_extra_video("[LoliHouse] 2.5次元的诱惑 / 2.5-jigen no Ririsa - 15 [WebRip 1080p].mkv"))
        self.assertTrue(_is_extra_video("[LoliHouse] TenPuru - 07.5 [WebRip 1080p].mkv"))
        self.assertTrue(_is_extra_video("[Nekomoe] Show [12.5][1080p].mkv"))

    def test_sp2_special_pack_rejected_and_resolve_show_folder_reuses_punctuation_variant(self):
        from anime115.anime_dmhy import SearchOptions, Torrent, select_one
        from anime115.anime_jobs import resolve_show_folder
        from anime115.anime_names import Show

        now = datetime.now(timezone.utc)
        opts = SearchOptions(resolution="1080", require_sub=True, allow_batch=True, lookback_hours=100000)
        s = Show(keyword="五等分的新娘", aliases=["Go-Toubun no Hanayome"], season=1)
        sp2 = Torrent("[星空字幕组&VCB-Studio] 五等分的新娘＊ / Go-Toubun no Hanayome SP2 10-bit 1080p HEVC BDRip [Fin]", "1" * 40, "magnet:?xt=urn:btih:" + "1" * 40, 4 * 1024 ** 3, now)
        picks, _ = select_one(s, [sp2], opts, now)
        self.assertEqual(picks, [])

        # 引号/全半角标点差异应唯一复用已有目录，不再分裂新目录
        folder1, err1 = resolve_show_folder(["想结束这场「我爱你」的游戏 (2026)", "其他番"], "想结束这场“我爱你”的游戏")
        self.assertEqual(err1, "")
        self.assertEqual(folder1, "想结束这场「我爱你」的游戏 (2026)")

        folder2, err2 = resolve_show_folder(["男女之间存在纯友情吗？（不，不存在！！）"], "男女之间存在纯友情吗 （不，不存在!）")
        self.assertEqual(err2, "")
        self.assertEqual(folder2, "男女之间存在纯友情吗？（不，不存在！！）")

    def test_tmdb_single_season_mega_bundled_allows_s2_s3_without_breaking_normal_multiseason(self):
        from anime115.anime_dmhy import SearchOptions, Torrent, select_one
        from anime115.anime_names import Show

        now = datetime.now(timezone.utc)
        # Re:0 / 租借女友：TMDB 只有 S1 (60集)，没有 S2/S3 (bounds_of 返回 None)
        s_mega = Show(keyword="租借女友", aliases=["Kanojo, Okarishimasu"], season=1)
        opts_mega = SearchOptions(
            resolution="1080",
            require_sub=True,
            allow_batch=True,
            lookback_hours=100000,
            bounds_of=lambda _sh, sn: (60, 60) if sn == 1 else None,
        )
        t_s3 = Torrent("[LoliHouse] 租借女友 第三季 / Kanojo, Okarishimasu S03 - 05 [WebRip 1080p][简繁内封].mkv", "a" * 40, "magnet:?xt=urn:btih:" + "a" * 40, 400 * 1024 * 1024, now)
        picks_mega, _ = select_one(s_mega, [t_s3], opts_mega, now)
        self.assertEqual(len(picks_mega), 1)
        self.assertEqual((picks_mega[0].season, picks_mega[0].episode), (3, 5))

        # 正常多季番（异世界魔王 S1=12, S2=10）：订阅 S1 时绝不能收 S2
        s_normal = Show(keyword="异世界魔王", season=1)
        opts_normal = SearchOptions(
            resolution="1080",
            require_sub=True,
            allow_batch=True,
            lookback_hours=100000,
            bounds_of=lambda _sh, sn: (12, 12) if sn == 1 else ((10, 10) if sn == 2 else None),
        )
        t_normal_s2 = Torrent("[LoliHouse] 异世界魔王 S02 - 05 [WebRip 1080p][简繁内封].mkv", "b" * 40, "magnet:?xt=urn:btih:" + "b" * 40, 400 * 1024 * 1024, now)
        picks_normal, notes_normal = select_one(s_normal, [t_normal_s2], opts_normal, now)
        self.assertEqual(picks_normal, [])
        self.assertEqual(notes_normal[0]["reason"], "季数不对")


class DeadHashPrefilterAndLlmFallbackTest(unittest.TestCase):
    def test_dead_hash_filtered_before_select_one_unblocks_backup_pack(self):
        import types
        from anime115.anime_dmhy import SearchOptions, Torrent
        from anime115.anime_jobs import JobConfig, run_daily
        from anime115.anime_names import Show

        now = datetime.now(timezone.utc)
        show = Show(keyword="杜鹃的婚约", aliases=["Kakkou no Iinazuke"], season=2)
        # 12 条死掉的单集（已标 no_pack）+ 1 个健康的 LoliHouse 01-12 合集
        dead_singles = [
            Torrent(
                f"[黒ネズミたち] 杜鹃的婚约 第二季 / Kakkou no Iinazuke Season 2 - {ep:02d} (B-Global 1920x1080 HEVC).mkv",
                f"{ep:040x}",
                f"magnet:?xt=urn:btih:{ep:040x}",
                400 * 1024 * 1024,
                now,
            )
            for ep in range(1, 13)
        ]
        pack_ih = "f" * 40
        pack_torrent = Torrent(
            "[LoliHouse] 杜鹃的婚约 第二季 / Kakkou no Iinazuke S2 [01-12 合集][WebRip 1080p HEVC-10bit][简繁内封]",
            pack_ih,
            f"magnet:?xt=urn:btih:{pack_ih}",
            4 * 1024 ** 3,
            now,
        )
        seen = {
            "hashes": {
                t.infohash: {"status": "no_pack", "show": "杜鹃的婚约", "season": 2, "episode": i + 1}
                for i, t in enumerate(dead_singles)
            },
            "episodes": {f"杜鹃的婚约|2|{i + 1}": t.infohash for i, t in enumerate(dead_singles)},
        }

        submitted_magnets = []

        class FakeSess:
            cancel = None

            def check_login(self):
                return True

            def quota(self):
                return {"data": {"surplus": 100}}

            def ensure_dir(self, p):
                return types.SimpleNamespace(path=p, fileid="999")

            def list_dir(self, _p):
                return []

            def sleep(self, _s):
                pass

            def add_offline(self, magnet, _fid):
                submitted_magnets.append(magnet)
                return {"state": True, "code": 0, "data": {}}

        cfg = JobConfig(
            dry_run=False,
            skip_owned=False,
            search=SearchOptions(resolution="1080", require_sub=True, allow_batch=True, lookback_hours=100000),
            offline_gap_seconds=0,
        )
        res = run_daily([show], FakeSess(), lambda _s: [*dead_singles, pack_torrent], seen, now, cfg)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["submitted"]), 1)
        self.assertEqual(res["submitted"][0]["infohash"], pack_ih)
        self.assertEqual(submitted_magnets, [pack_torrent.magnet])

    def test_llm_fallback_parser_guardrails_cache_and_decide_move_hook(self):
        from unittest.mock import patch
        from anime115.anime_dmhy import Torrent
        from anime115.anime_jobs import Node, _decide_move
        from standalone.llm_parser import LlmFallbackParser

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "llm.db")
            cfg = ServiceConfig.load(
                env={
                    "ANIME115_DATA_DIR": tmp,
                    "LLM_BASE_URL": "http://192.168.3.9:3430/v1",
                    "LLM_API_KEY": "test-key",
                    "LLM_PARSE_MODEL": "cursor/grok-4.7@500k",
                }
            )
            parser = LlmFallbackParser(cfg, store=store)
            self.assertTrue(parser.configured)
            self.assertEqual(parser.model, "cursor/grok-4.7@500k")

            calls = {"n": 0}
            scripted = [
                '{"season": 1, "episode": 7, "is_extra": false, "confidence": 0.94, "reason": "Roman VII"}',
                '{"season": 1, "episode": 99, "is_extra": false, "confidence": 0.95}',  # 超出 season_cap 必须拒绝
                '{"matched_folder": "相反的你和我 (2026)", "confidence": 0.93}',
                '{"matches": [{"index": 0, "season": 2, "episode": 5, "confidence": 0.91}]}',
            ]

            class FakeResp:
                def __init__(self, txt):
                    self.status_code = 200
                    self._txt = txt

                def json(self):
                    return {"choices": [{"message": {"content": self._txt}}]}

            def fake_post(self_c, url, headers=None, json=None):
                idx = calls["n"]
                calls["n"] += 1
                return FakeResp(scripted[idx])

            with patch("httpx.Client.post", new=fake_post):
                # 1. 高置信度解析成功并写入 SQLite 缓存，第二次命中缓存不增加 HTTP 次数
                self.assertEqual(parser.parse_episode_filename("测试番", "StrangeName_VII.mkv", 1, 12), (1, 7))
                self.assertEqual(parser.parse_episode_filename("测试番", "StrangeName_VII.mkv", 1, 12), (1, 7))
                self.assertEqual(calls["n"], 1)

                # 2. 超出 season_cap 的幻觉集号必须被物理护栏拒绝
                self.assertIsNone(parser.parse_episode_filename("测试番", "StrangeName_XCIX.mkv", 1, 12))
                self.assertEqual(calls["n"], 2)

                # 3. 目录别名去重匹配
                self.assertEqual(
                    parser.match_existing_folder("正相反的你与我", ["相反的你和我 (2026)", "其他番"]),
                    "相反的你和我 (2026)",
                )

                # 4. 缺集猎手批量兜底捞回
                cand = Torrent("AbbrevTitle ep_five 1080p.mkv", "e" * 40, "magnet:?xt=urn:btih:" + "e" * 40, 300_000_000)
                rescued = parser.rescue_missing_candidates("测试番", 2, [5], [cand])
                self.assertEqual(len(rescued), 1)
                self.assertEqual((rescued[0][1], rescued[0][2]), (2, 5))

            # 5. _decide_move 遇正则无法识别文件名时，安全调用 episode_parser 钩子
            weird_node = Node("/inbox/StrangeName_VII.mkv", "StrangeName_VII.mkv", False, 300_000_000)
            d = _decide_move(
                {"show": "测试番", "season": 1, "episode": 0, "title": "StrangeTitle"},
                [weird_node],
                "/动漫",
                "/inbox",
                {("测试番", 1): 12},
                episode_parser=parser.parse_episode_filename,
            )
            self.assertEqual(d["action"], "move")
            self.assertEqual((d["season"], d["episode"]), (1, 7))

    def test_forward_absolute_episode_selection_and_cross_season_isolation(self):
        """正向绝对集号选片换算（如我推的孩子 S2 的 12-24 合集与单集 [15]）及分季隔离，不破坏反向单季大合集。"""
        from datetime import datetime, timezone
        from anime115.anime_dmhy import SearchOptions, Show, Torrent, select_one

        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
        caps = {
            ("【我推的孩子】", 1): 11,
            ("【我推的孩子】", 2): 13,
            ("【我推的孩子】", 3): 11,
        }
        # TMDB 将三季合为一季（35 集），bounds_of(2) 返回 None
        tmdb_bounds = lambda _sh, sn: (35, 35) if sn == 1 else None
        opts = SearchOptions(
            resolution="1080",
            require_sub=True,
            allow_batch=True,
            lookback_hours=100000,
            bounds_of=tmdb_bounds,
            season_caps=caps,
        )
        show_s2 = Show(keyword="【我推的孩子】", aliases=["我推的孩子", "Oshi no Ko"], season=2)
        show_s1 = Show(keyword="【我推的孩子】", aliases=["我推的孩子", "Oshi no Ko"], season=1)

        t_pack = Torrent(
            "[桜都字幕组&7³ACG] 推しの子 (2024)/Oshi no Ko (2024)/我推的孩子 (2024) | 12-24 [简繁字幕] BDrip 1080p",
            "1" * 40,
            "magnet:?xt=urn:btih:" + "1" * 40,
            18 * 1024 ** 3,
            now,
        )
        t_single = Torrent(
            "[桜都字幕组] 【我推的孩子】 / Oshi no Ko [15][1080p][简体内嵌]",
            "2" * 40,
            "magnet:?xt=urn:btih:" + "2" * 40,
            650 * 1024 ** 2,
            now,
        )

        # 1) S2 订阅应将 12-24 换算为 S02E01..E13，将 [15] 换算为 S02E04
        picks_s2, _ = select_one(show_s2, [t_pack, t_single], opts, now)
        by_ih = {p.torrent.infohash: p for p in picks_s2}
        self.assertIn("1" * 40, by_ih)
        self.assertEqual((by_ih["1" * 40].season, by_ih["1" * 40].episode, by_ih["1" * 40].pack), (2, 1, (1, 13)))
        self.assertIn("2" * 40, by_ih)
        self.assertEqual((by_ih["2" * 40].season, by_ih["2" * 40].episode), (2, 4))

        # 2) S1 订阅不得因为 TMDB 单季大合集放行规则而抢走 S2 种子（season_caps 已显式拆分 S2）
        picks_s1, notes_s1 = select_one(show_s1, [t_pack, t_single], opts, now)
        self.assertEqual(picks_s1, [])
        self.assertTrue(all(n["reason"] == "季数不对" for n in notes_s1))

        # 3) 缺前置 S1 上限时绝不凭空猜测
        opts_no_s1 = SearchOptions(
            resolution="1080",
            require_sub=True,
            allow_batch=True,
            lookback_hours=100000,
            season_caps={("【我推的孩子】", 2): 13},
        )
        picks_missing_s1, _ = select_one(show_s2, [t_pack, t_single], opts_no_s1, now)
        self.assertEqual(picks_missing_s1, [])

        # 4) 反向单季大合集（Re:0 S1=85，season_caps 中无 S2）仍正常放行 S02 种子
        re0_s1 = Show(keyword="Re:从零开始的异世界生活", aliases=["Re:Zero"], season=1)
        re0_opts = SearchOptions(
            resolution="1080",
            require_sub=True,
            allow_batch=True,
            lookback_hours=100000,
            bounds_of=lambda _sh, sn: (85, 85) if sn == 1 else None,
            season_caps={("Re:从零开始的异世界生活", 1): 85},
        )
        re0_s2_torrent = Torrent(
            "[LoliHouse] Re:Zero S02 - 01-13 [1080p 简繁内封]",
            "3" * 40,
            "magnet:?xt=urn:btih:" + "3" * 40,
            10 * 1024 ** 3,
            now,
        )
        re0_picks, _ = select_one(re0_s1, [re0_s2_torrent], re0_opts, now)
        self.assertEqual(len(re0_picks), 1)
        self.assertEqual(re0_picks[0].season, 2)

    def test_heal_missing_strms_from_cloud_nested_pack_and_companion_sub(self):
        """第 0 层自愈：115 嵌套合集子目录已有正片但本地缺 .strm 时自动补生成标准 .strm + 简体伴随字幕，绝不覆盖已有文件且跳过 PV/特典目录。"""
        from unittest.mock import patch
        from anime115.anime_jobs import JobConfig, Node, _OwnedIndex
        from anime115.anime_names import Show
        from standalone.missing_hunter import heal_missing_strms_from_cloud

        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "media"
            # 预先存在 E01 .strm，验证绝不覆盖
            existing_dir = strm_root / "【我推的孩子】 (2023)" / "Season 02"
            existing_dir.mkdir(parents=True, exist_ok=True)
            existing_strm = existing_dir / "【我推的孩子】 (2023) - S02E01 - [DBD-Raws][Oshi no Ko S2][01].strm"
            existing_strm.write_text("KEEP_EXISTING\n", encoding="utf-8")

            tree = {
                "/动漫": [Node("/动漫/【我推的孩子】 (2023)", "【我推的孩子】 (2023)", True, 0)],
                "/动漫/【我推的孩子】 (2023)": [Node("/动漫/【我推的孩子】 (2023)/Season 02", "Season 02", True, 0)],
                "/动漫/【我推的孩子】 (2023)/Season 02": [
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集",
                        "[DBD-Raws] 01-13TV全集",
                        True,
                        0,
                    ),
                ],
                "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集": [
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/PV",
                        "PV",
                        True,
                        0,
                    ),
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/[DBD-Raws][Oshi no Ko S2][01].mkv",
                        "[DBD-Raws][Oshi no Ko S2][01].mkv",
                        False,
                        800 * 1024 * 1024,
                        raw={"pc": "pc_ep01"},
                    ),
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/[DBD-Raws][Oshi no Ko S2][04].mkv",
                        "[DBD-Raws][Oshi no Ko S2][04].mkv",
                        False,
                        850 * 1024 * 1024,
                        raw={"pc": "pc_ep04"},
                    ),
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/[DBD-Raws][Oshi no Ko S2][04].tcjp.ass",
                        "[DBD-Raws][Oshi no Ko S2][04].tcjp.ass",
                        False,
                        120_000,
                        raw={"pc": "pc_sub_tc"},
                    ),
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/[DBD-Raws][Oshi no Ko S2][04].scjp.ass",
                        "[DBD-Raws][Oshi no Ko S2][04].scjp.ass",
                        False,
                        125_000,
                        raw={"pc": "pc_sub_sc"},
                    ),
                ],
                "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/PV": [
                    Node(
                        "/动漫/【我推的孩子】 (2023)/Season 02/[DBD-Raws] 01-13TV全集/PV/[DBD-Raws][Oshi no Ko S2][05].mkv",
                        "[DBD-Raws][Oshi no Ko S2][05].mkv",
                        False,
                        100 * 1024 * 1024,
                        raw={"pc": "pc_pv05"},
                    ),
                ],
            }

            class FakeSess:
                cancel = None

                def list_dir(self, path):
                    return tree.get(path, [])

            cfg = JobConfig(
                dry_run=False,
                library_root="/动漫",
                strm_root=str(strm_root),
                play_base="https://mp.yuanhot.top:8443/api/v1/plugin/Av115Scraper/redirect?pickcode={pickcode}&file_name={filename}",
                play_base_lan="http://192.168.3.9:3000/api/v1/plugin/Av115Scraper/redirect?pickcode={pickcode}&file_name={filename}",
                min_episode_mb=15,
                season_caps={("【我推的孩子】", 1): 11, ("【我推的孩子】", 2): 13},
            )
            sess = FakeSess()
            owned = _OwnedIndex(sess, cfg)
            show = Show(keyword="【我推的孩子】", aliases=["我推的孩子"], season=2)

            requested_sub_urls = []

            class FakeSubResp:
                status_code = 200
                content = b"[Script Info]\nTitle: Simplified Chinese\n" + b"A" * 300

            def fake_get(url, headers=None, timeout=None, follow_redirects=None):
                requested_sub_urls.append(url)
                return FakeSubResp()

            with patch("standalone.missing_hunter.httpx.get", side_effect=fake_get):
                res = heal_missing_strms_from_cloud(sess, cfg, owned, show, 2, [1, 4, 5])

            # E01 已存在不覆盖；E05 在 PV 子目录应被跳过；仅 E04 被自愈且优先拉取 .scjp.ass
            self.assertEqual(res["healed_episodes"], [4])
            self.assertEqual(res["healed_strms"], 1)
            self.assertEqual(res["healed_subtitles"], 1)
            self.assertEqual(existing_strm.read_text(encoding="utf-8"), "KEEP_EXISTING\n")

            e04_strm = existing_dir / "【我推的孩子】 (2023) - S02E04 - [DBD-Raws][Oshi no Ko S2][04].strm"
            e04_sub = existing_dir / "【我推的孩子】 (2023) - S02E04 - [DBD-Raws][Oshi no Ko S2][04].chi.default.ass"
            self.assertTrue(e04_strm.exists())
            self.assertIn("pickcode=pc_ep04", e04_strm.read_text(encoding="utf-8"))
            self.assertTrue(e04_sub.exists())
            self.assertEqual(len(requested_sub_urls), 1)
            self.assertIn("pickcode=pc_sub_sc", requested_sub_urls[0])

    def test_progress_formatting_and_silent_noop_preserves_state(self):
        """新作业类型中文进度格式化正确，且后台静默空轮询不覆盖顶部已有进度。"""
        from anime115.anime_progress import advance
        from standalone.runner import AnimeService

        snap = advance(
            {},
            {
                "job": "fill_missing",
                "phase": "done",
                "dry_run": False,
                "index": 7,
                "total": 7,
                "healed_strms": 28,
                "submitted": 2,
                "skipped": 1,
            },
        )
        self.assertIn("补缺 7/7", snap["progress"])
        self.assertIn("云端自愈 28", snap["progress"])
        self.assertIn("已提交 2", snap["progress"])

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp})
            svc = AnimeService(cfg)
            svc._run_guarded(
                "fill_missing",
                lambda: {
                    "ok": True,
                    "dry_run": False,
                    "trigger": "cockpit_missing",
                    "scanned_shows": 3,
                    "healed_strms": 5,
                    "submitted": [{"show": "测试番"}],
                    "notes": [],
                },
            )
            before = svc.status_snapshot()["progress"]
            self.assertIn("补缺 3/3", before)
            self.assertIn("云端自愈 5", before)

            # 后台静默空轮询不得把已有进度冲刷回 0/0
            svc._run_guarded(
                "heal",
                lambda: {"ok": True, "dry_run": False, "trigger": "auto_healer", "checked": 0, "cleared": 0},
            )
            self.assertEqual(svc.status_snapshot()["progress"], before)

    def test_funnel_four_state_diagnosis_and_ui_filter(self):
        """漏斗准确区分 complete / active / queued / attention 四态，且 UI 包含需关注与待轮到筛选标签。"""
        from anime115.anime_names import Show
        from standalone.runner import AnimeService
        from standalone.ui import render_cockpit_html

        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "media"
            # ShowA S01 已有 2/2 -> complete
            d_a = strm_root / "番A" / "Season 01"
            d_a.mkdir(parents=True, exist_ok=True)
            (d_a / "番A - S01E01.strm").write_text("http://x\n", encoding="utf-8")
            (d_a / "番A - S01E02.strm").write_text("http://x\n", encoding="utf-8")

            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "STRM_ROOT": str(strm_root)})
            svc = AnimeService(cfg)
            svc.store.save_tasks(
                [
                    {"infohash": "a" * 40, "show": "番B", "season": 1, "episode": 1, "status": "submitted", "title": "t"},
                ]
            )
            svc.store.set_kv(
                "missing_hunt_history",
                {
                    "番C|1": {
                        "at": "12-02 23:50",
                        "torrents_found": 0,
                        "picks_selected": 0,
                        "submitted": 0,
                        "healed_strms": 0,
                        "reasons": [],
                    }
                },
            )
            shows = [
                Show(keyword="番A", season=1),
                Show(keyword="番B", season=1),
                Show(keyword="番C", season=1),
                Show(keyword="番D", season=1),
            ]
            caps = {("番A", 1): 2, ("番B", 1): 2, ("番C", 1): 2, ("番D", 1): 2}
            svc.watcher.load_all = lambda *_a, **_kw: (shows, [], caps, [])

            funnel = svc.build_subscription_funnel(ttl_seconds=0.0)
            by_show = {r["show"]: r for r in funnel}
            self.assertEqual(by_show["番A"]["hunt_status"], "complete")
            self.assertEqual(by_show["番B"]["hunt_status"], "active")
            self.assertEqual(by_show["番C"]["hunt_status"], "attention")
            self.assertIn("5源搜到 0 条", by_show["番C"]["hunt_note"])
            self.assertEqual(by_show["番D"]["hunt_status"], "queued")
            self.assertIn("尚未轮到", by_show["番D"]["hunt_note"])

            html = render_cockpit_html()
            self.assertIn("⚠️ 需关注", html)
            self.assertIn("⏳ 待轮到", html)
            self.assertIn("withBtnLoading", html)
            self.assertIn("JOB_LABELS", html)
            self.assertNotIn("灵能百分组", html)

    def test_five_sources_snapshot_and_steward_live_context(self):
        """5 大磁力源初始快照全量展示；AI 管家自动注入订阅上下文与动漫片名防 911 误判声明。"""
        from anime115.anime_names import Show
        from standalone.runner import AnimeService
        from standalone.sources import MultiSourceAggregator
        from standalone.steward import _SYSTEM_PROMPT

        agg = MultiSourceAggregator()
        snap = agg.breaker.snapshot()
        self.assertEqual(list(snap.keys()), ["anime_garden", "mikan", "nyaa", "acgnx", "dmhy"])
        agg.close()

        self.assertIn("我心里危险的东西", _SYSTEM_PROMPT)
        self.assertIn("严禁输出求助热线", _SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as tmp:
            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp})
            svc = AnimeService(cfg)
            svc.watcher.load_all = lambda *_a, **_kw: (
                [Show(keyword="我心里危险的东西", season=2), Show(keyword="租借女友", season=1)],
                [],
                {("我心里危险的东西", 2): 13, ("租借女友", 1): 60},
                [],
            )
            ctx = svc.assistant._build_live_context()
            self.assertIn("我心里危险的东西", ctx)
            self.assertIn("租借女友", ctx)
            self.assertIn("尚未轮到", ctx)

            # 有未补过的 queued 积压番 -> 积压高速档 (8部, 1800s)
            self.assertEqual(svc._next_missing_hunt_plan(), (8, 1800))
            # 全部缺集番均已至少扫过一轮 -> 自动降频至常态档 (6部, 7200s)
            svc.store.set_kv(
                "missing_hunt_history",
                {
                    "我心里危险的东西|2": {"at": "12-03 00:45", "ts": 100.0},
                    "租借女友|1": {"at": "12-03 00:45", "ts": 100.0},
                },
            )
            svc._funnel_cache = (0.0, [])
            self.assertEqual(svc._next_missing_hunt_plan(), (6, 7200))

    def test_scene_pack_unpack_silent_noop_rollback_and_bilingual_folder_merge(self):
        """回归三大线上异常：
        1. 欧美 Scene 点分隔整季包（Mob.Psycho.100.S01E01.REPACK...mkv）正确拆包而非报错「不止一个视频」；
        2. 静默空轮询（airing_turbo）中途上报 running 后，结束时必须还原旧进度而非卡在「状态：进行中」；
        3. 短中文名匹配中英双语连写目录（神之塔 -> 神之塔 -Tower of God (2020)），目录复用与漏斗计集均不分裂。
        """
        from anime115.anime_jobs import Node, _decide_move, resolve_show_folder
        from anime115.anime_names import Show
        from standalone.runner import AnimeService

        # 1) Scene 点分隔命名整季包
        pack_name = "[Legion] Mob Psycho 100 Season 1 v2 (BD 1080p HEVC 10-bit Opus)"
        files = [
            Node(
                f"/inbox/{pack_name}/Mob.Psycho.100.S01E{ep:02d}.REPACK.1080p.BluRay.Dual-Audio.Opus.2.0.x265-Legion.mkv",
                f"Mob.Psycho.100.S01E{ep:02d}.REPACK.1080p.BluRay.Dual-Audio.Opus.2.0.x265-Legion.mkv",
                False,
                800 * 1024 * 1024,
            )
            for ep in range(1, 13)
        ]
        task = {"infohash": "a" * 40, "show": "灵能百分百", "season": 1, "episode": 0, "title": pack_name}
        decision = _decide_move(task, files, "/动漫", pack_name, {("灵能百分百", 1): 12})
        self.assertEqual(decision["action"], "move")
        self.assertEqual(decision["pack_episodes"], 12)

        # 2) 双语连写目录复用（resolve_show_folder）
        folder, why = resolve_show_folder(["神之塔 -Tower of God (2020)", "其他番"], "神之塔")
        self.assertEqual(folder, "神之塔 -Tower of God (2020)")
        self.assertEqual(why, "")

        # 3) 漏斗中英双语目录统计 + 静默空轮询中途上报 running 后的状态回滚
        with tempfile.TemporaryDirectory() as tmp:
            strm_root = Path(tmp) / "media"
            s2_dir = strm_root / "神之塔 -Tower of God (2020)" / "Season 02"
            s2_dir.mkdir(parents=True, exist_ok=True)
            for ep in range(1, 4):
                (s2_dir / f"神之塔 - S02E{ep:02d}.strm").write_text("http://x\n", encoding="utf-8")

            cfg = ServiceConfig.load(env={"ANIME115_DATA_DIR": tmp, "STRM_ROOT": str(strm_root)})
            svc = AnimeService(cfg)
            svc.watcher.load_all = lambda *_a, **_kw: ([Show(keyword="神之塔", season=2)], [], {("神之塔", 2): 3}, [])
            funnel = svc.build_subscription_funnel(ttl_seconds=0.0)
            self.assertEqual(funnel[0]["owned_count"], 3)
            self.assertEqual(funnel[0]["missing_episodes"], [])

            # 先产生一个正常已完成的状态
            svc._run_guarded(
                "fill_missing",
                lambda: {"ok": True, "dry_run": False, "trigger": "cockpit_missing", "scanned_shows": 1, "healed_strms": 2, "submitted": [], "notes": []},
            )
            before_state = svc.status_snapshot()["state"]
            before_prog = svc.status_snapshot()["progress"]
            self.assertIn("已完成", before_state)

            # 模拟 airing_turbo 执行中途调用 _report(phase="running")，然后无产出结束
            def _silent_airing():
                svc._report({"job": "daily", "phase": "running", "dry_run": False, "index": 1, "total": 1, "current": "冰之城墙"})
                return {"ok": True, "dry_run": False, "trigger": "airing_turbo", "submitted": []}

            svc._run_guarded("daily", _silent_airing)
            after = svc.status_snapshot()
            self.assertEqual(after["state"], before_state)
            self.assertEqual(after["progress"], before_prog)

    def test_reverse_mega_season_tmdb_offsets_selection_and_organize_closed_loop(self):
        """反向跨季全链路闭环（TMDB 单季大合集如 Re:0 S1=85 <- 字幕组 S02/S04）：
        1. StandaloneTmdb.mega_season_offsets 精准解析 TMDB 官方 Seasons (type=6) 并忽略 Cours；
        2. 选片阶段将 S02 01-25 折算为 S01E26..E50、S04E01 折算为 S01E67，且 S02E26 不重复叠加；
        3. 整理阶段将 S02 整包与 S04 单集精准落盘至 Season 01 (E26..E28 / E85)，绝不建假 Season 02/04。
        """
        from datetime import datetime, timezone
        from anime115.anime_dmhy import SearchOptions, Show, Torrent, select_one
        from anime115.anime_jobs import Node, _decide_move
        from standalone.tmdb import StandaloneTmdb

        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "tmdb.db")
            tmdb = StandaloneTmdb(api_key="test-key", store=store)

            def fake_get(path, query=None):
                if path == "/3/tv/65942/episode_groups":
                    return {
                        "results": [
                            {"id": "g_arc", "name": "Story Arc", "type": 5},
                            {"id": "g_seasons", "name": "Seasons", "type": 6},
                        ]
                    }
                if path == "/3/tv/episode_group/g_seasons":
                    return {
                        "groups": [
                            {"order": 0, "name": "Specials", "episodes": [{"season_number": 0, "episode_number": 1}]},
                            {"order": 1, "name": "Season 1", "episodes": [{"season_number": 1, "episode_number": i} for i in range(1, 26)]},
                            {"order": 2, "name": "Season 2", "episodes": [{"season_number": 1, "episode_number": i} for i in range(26, 51)]},
                            {"order": 3, "name": "Season 3", "episodes": [{"season_number": 1, "episode_number": i} for i in range(51, 67)]},
                            {"order": 4, "name": "Season 4", "episodes": [{"season_number": 1, "episode_number": i} for i in range(67, 86)]},
                        ]
                    }
                if path == "/3/tv/207784/episode_groups":
                    return {"results": [{"id": "g_cours", "name": "Cours", "type": 6}]}
                return None

            tmdb._get = fake_get
            # 1) Re:0 精准识别 4 季，迷宫饭 (Cours) 不误拆
            self.assertEqual(tmdb.mega_season_offsets(65942), {1: (0, 25), 2: (25, 25), 3: (50, 16), 4: (66, 19)})
            self.assertEqual(tmdb.mega_season_offsets(207784), {})

            re0 = Show(keyword="Re：从零开始的异世界生活", aliases=["Re:Zero", "Re Zero"], season=1, tmdb_id=65942)
            caps = {("Re：从零开始的异世界生活", 1): 85}
            rev = tmdb.build_reverse_offsets([re0], caps)
            self.assertEqual(rev[("Re：从零开始的异世界生活", 2)], (25, 25))
            self.assertEqual(rev[("Re：从零开始的异世界生活", 4)], (66, 19))
            tmdb.close()

        # 2) 选片阶段双向折算 + 防双重叠加
        now = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        opts = SearchOptions(
            resolution="1080",
            require_sub=True,
            allow_batch=True,
            lookback_hours=100000,
            bounds_of=lambda _s, sn: (85, 85) if sn == 1 else None,
            season_caps=caps,
            reverse_season_offsets=rev,
        )
        t_s2_pack = Torrent(
            "[DBD-Raws] Re:Zero S02 - 01-25 [1080p 简繁外挂]",
            "a" * 40,
            "magnet:?xt=urn:btih:" + "a" * 40,
            25 * 1024 ** 3,
            now,
        )
        t_s4_ep1 = Torrent(
            "[TSDM] Re:Zero 4th Season - 01 [1080p 简体]",
            "b" * 40,
            "magnet:?xt=urn:btih:" + "b" * 40,
            600 * 1024 ** 2,
            now,
        )
        t_s2_abs26 = Torrent(
            "[KissSub] Re:Zero S02 - 26 [1080p CHS]",
            "c" * 40,
            "magnet:?xt=urn:btih:" + "c" * 40,
            550 * 1024 ** 2,
            now,
        )
        picks, _ = select_one(re0, [t_s2_pack, t_s4_ep1, t_s2_abs26], opts, now)
        by_ih = {p.torrent.infohash: p for p in picks}
        self.assertEqual((by_ih["a" * 40].season, by_ih["a" * 40].episode, by_ih["a" * 40].pack), (1, 26, (26, 50)))
        self.assertEqual((by_ih["b" * 40].season, by_ih["b" * 40].episode), (1, 67))
        self.assertEqual((by_ih["c" * 40].season, by_ih["c" * 40].episode), (1, 26))  # 26 不叠加成 51

        # 3) 整理阶段：S02 整包 -> Season 01 E26..E28；S04 单集 E19 -> Season 01 E85
        pack_dir = "[DBD-Raws][Re Zero kara Hajimeru Isekai Seikatsu S2][01-25]"
        s2_files = [
            Node(f"/in/{pack_dir}/[DBD-Raws][Re Zero kara Hajimeru Isekai Seikatsu S2][0{i}][1080P].mkv",
                 f"[DBD-Raws][Re Zero kara Hajimeru Isekai Seikatsu S2][0{i}][1080P].mkv", False, 800 * 1024 ** 2)
            for i in (1, 2, 3)
        ]
        d_pack = _decide_move(
            {"infohash": "a" * 40, "show": "Re：从零开始的异世界生活", "season": 1, "episode": 0, "title": pack_dir},
            s2_files,
            "/动漫",
            pack_dir,
            caps,
            reverse_offsets=rev,
        )
        self.assertEqual(d_pack["action"], "move")
        self.assertEqual(d_pack["season"], 1)
        self.assertTrue(d_pack["dest_dir"].endswith("/Season 01"))
        self.assertEqual([it["episode"] for it in d_pack["items"]], [26, 27, 28])

        s4_single = [
            Node("/in/[Feibanyama] ReZERO S04E19 [1080p].mkv", "[Feibanyama] ReZERO S04E19 [1080p].mkv", False, 700 * 1024 ** 2)
        ]
        d_single = _decide_move(
            {"infohash": "d" * 40, "show": "Re：从零开始的异世界生活", "season": 1, "episode": 85, "title": "[Feibanyama] ReZERO S04E19"},
            s4_single,
            "/动漫",
            "",
            caps,
            reverse_offsets=rev,
        )
        self.assertEqual(d_single["action"], "move")
        self.assertEqual((d_single["season"], d_single["episode"]), (1, 85))
        self.assertTrue(d_single["dest_dir"].endswith("/Season 01"))

    def test_standalone_s2_parse_episode_and_tmdb_id_auto_lookup(self):
        """独立季号 S2 [01] / S2][03] 不得被 parse_episode 误判为第 1 季；tmdb=None 订阅支持自动反查并缓存 TMDB ID。"""
        from anime115.anime_names import Show, parse_episode
        from standalone.tmdb import StandaloneTmdb

        # 1) S2 [01] 与 S2][03] 必须精确识别为第 2 季，绝不污染 S01 选片
        self.assertEqual(
            parse_episode("[桜都字幕组] 想要成为影之实力者！ S2 / Kage no Jitsuryokusha ni Naritakute! S2 [01][1080p]"),
            (2, 1),
        )
        self.assertEqual(
            parse_episode("【喵萌奶茶屋】★01月新番★[五等分的新娘∬/五等分的花嫁∬/Go-toubun no Hanayome S2][03][1080p]"),
            (2, 3),
        )
        # 2) 不误伤正常 S01E05 与不含独立季号的 [01]
        self.assertEqual(parse_episode("[LoliHouse] Some Anime - 05 [1080p ASS]"), (1, 5))
        self.assertEqual(parse_episode("[DBD-Raws][Oshi no Ko S2][04][1080P].mkv"), (2, 4))

        # 3) tmdb=None 订阅自动反查并缓存
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "tmdb_id.db")
            tmdb = StandaloneTmdb(api_key="test-key", store=store)
            calls = {"n": 0}

            def fake_get(path, query=None):
                calls["n"] += 1
                if path == "/3/search/tv":
                    return {"results": [{"id": 299999, "name": "你好，我是受心上人所托来做恋爱药的魔女"}]}
                return None

            tmdb._get = fake_get
            sh = Show(keyword="你好，我是受心上人所托来做恋爱药的魔女。", season=1, tmdb_id=None)
            self.assertEqual(tmdb.resolve_id_cached(sh), 299999)
            # 二次调用命中 SQLite 缓存，不发 HTTP 请求
            self.assertEqual(tmdb.resolve_id_cached(sh), 299999)
            self.assertEqual(calls["n"], 1)
            tmdb.close()

    def test_short_keywords_ascii_guard_s01_deep_search_and_double_integral_s2(self):
        """禁止把 Re：xxx 切成 2 字母泛词 'Re'；S01 大缺口自动追加 S01/第一季 搜词；∬ 识别为第 2 季。"""
        from anime115.anime_names import Show, explicit_season, parse_episode
        from standalone.sources import MultiSourceAggregator, _short_keywords

        # 1) _short_keywords 绝不输出 'Re'，转而提取有效中文副标题
        re0 = Show(keyword="Re：从零开始的异世界生活", aliases=["Re:Zero"], season=1)
        shorts = _short_keywords(re0)
        self.assertNotIn("Re", shorts)
        self.assertIn("从零开始的异世界生活", shorts)

        # 2) search_missing 大缺口模式对 season==1 自动拼接 S01 与 第一季
        agg = MultiSourceAggregator(sources=["anime_garden", "acgnx"])
        recorded: list[tuple[str, str, int]] = []
        agg.fetch_provider = lambda p, kw, page=1: (recorded.append((p, kw, page)) or [])
        agg.search_missing(re0, list(range(1, 25)))
        kws = {kw for _, kw, _ in recorded}
        self.assertIn("从零开始的异世界生活 S01", kws)
        self.assertIn("从零开始的异世界生活 第一季", kws)
        self.assertIn("Re:Zero S01", kws)
        agg.close()

        # 3) 五等分的新娘 ∬ 必须识别为第 2 季
        t_s2 = "[NC-Raws] 五等分的新娘 ∬ / Go-Toubun no Hanayome ∬ - 04 [WEB][1080p][CHS]"
        self.assertEqual(explicit_season(t_s2), 2)
        self.assertEqual(parse_episode(t_s2), (2, 4))


if __name__ == "__main__":
    unittest.main()
