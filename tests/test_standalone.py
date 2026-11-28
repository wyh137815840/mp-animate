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


if __name__ == "__main__":
    unittest.main()
