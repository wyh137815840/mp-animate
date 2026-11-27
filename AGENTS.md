# AGENTS.md — Anime115 Standalone 项目规范与协作指南

本仓库是 **Anime115 独立轻量容器服务（v2.0+）**，脱离 MoviePilot 插件进程常驻运行，负责秒级监控 MoviePilot 动漫订阅、多站点无验证码磁力聚合检索、提交 115 离线下载、自动拆包整理入库、生成与 AV 仓库完全一致的 `.strm` 文件、自动补全中文外挂字幕，并通知 Emby 刷新媒体库。

---

## 1. 目录结构

- `standalone/`：独立轻量容器核心包（FastAPI + 守护线程 + 多源聚合 + WAL SQLite + 字幕补全）
  - `config.py`：环境变量与 `/data/config.json` 配置加载（默认对齐 `Av115Scraper/redirect`）
  - `mp_watcher.py`：每 15s 轮询 MoviePilot `/api/v1/subscribe/`，识别新动漫订阅并自动清空非空 `sites`（防 MP 重复下载），过滤 `season == 0` 特典季
  - `sources.py`：5 源并发聚合（`anime_garden` JSON API + `mikan` RSS + `nyaa` RSS + `acgnx` RSS + `dmhy` RSS），40 位 InfoHash 归一化去重合并 + 连续 2 次失败熔断 300s
  - `runner.py`：主调度引擎（新订阅极速单剧搜片、锁忙防漏单延迟重试、60s 高频整理窗口、每日定时巡检）
  - `play.py`：与 `av115scraper` 完全一致的 `.strm` URL 构建、内网分流与空 `User-Agent` 原样签名 115 直链解析（600s `(pickcode, ua)` 缓存）
  - `subtitles.py`：纯生肉/BDRip 外挂中文字幕自动补全（简体优先、无简体回退繁体，多季防串季与集号强校验，命名 `{stem}.chi.default.<ext>` 供 Emby 默认开启）
  - `store.py`：独立 WAL SQLite（`/data/anime115.db`）及 MoviePilot `user.db` 历史无损迁移
  - `emby.py` / `tmdb.py` / `app.py` / `__main__.py`：Emby 指定库刷新预热、独立代理 TMDB 缓存、HTTP API（`:8095`）与 CLI
- `plugins.v2/anime115/`：复用的核心选片、文件名/集数解析、115 网盘操作与整包拆集引擎
- `tests/`：全量单元测试套件（`test_standalone.py`、`test_audit_fixes.py` 等）
- `Dockerfile`：`python:3.12-slim` 轻量容器构建文件

---

## 2. 核心业务红线（修改与审计必查）

1. **`.strm` 播放链路对齐 AV 仓库**：
   - 默认必须保持 `https://mp.yuanhot.top:8443/api/v1/plugin/Av115Scraper/redirect?pickcode={pickcode}&file_name={filename}`（内网模板 `http://192.168.3.9:3000/api/v1/plugin/Av115Scraper/redirect?...`），兼容 MediaWarp `9000` 端口 `http_strm`（`final_url: false`）。
   - `/redirect` 端点必须保留空 `User-Agent` 原样签名（`sign_user_agent(None) == ""`），严禁擅自填充默认浏览器 UA 导致 Emby 探测签名失效。
2. **MoviePilot 防冲突**：
   - MoviePilot 内的旧 `Anime115` 插件必须保持 `enabled = False`；
   - 新增动漫订阅检测到非空 `sites` 时自动清空为 `[]`；`season == 0`（特典季）必须跳过，不得混入 `S01`。
3. **选片与整理安全边界**：
   - 单集已齐全时不得重复提交同季区间整包与无集号全集包；
   - 认不准集数或目标季目录已有同集冲突（`collision`）时必须保留原地，宁可跳过也不覆盖或搬错文件；
   - 外挂字幕仅对无中字标记的生肉/BDRip 自动补全（跳过已有本地字幕及明确内封/硬字幕片源），防止双层字幕重叠。
4. **安全与密钥保护**：
   - **严禁**将 `/data/config.json`、任何 115 Cookie、API Key 或 `*.db` 提交进 Git 或打印到日志中（`httpx`/`httpcore` 日志级别保持 `WARNING`）。

---

## 3. 本地测试验证命令

任何代码变更提交前，必须运行全量单元测试并确保 **100% 通过**（当前基线 **368 项测试**）：

```bash
python -m unittest discover -s tests
```

---

## 4. 三方协同与自动编排规范（PC Antigravity / Docker `agy` / `dsh` Qwen）

- **共享记忆（`dsh-mneme`）**：统一使用标签 `project:anime115-standalone`（`agent_scope="global"`, `workspace_scope="global"`）同步最新线上 `HEAD SHA`、架构决策与审计结论。
- **操作前同步**：任何一端开始修改或审计前，必须先执行 `git fetch origin` 确认远端 `origin/main` 最新状态，避免多端冲突。
- **Docker `agy` 受控开发规范**：
  - 被派活执行修复时，只能在临时分支 `work/<task>` 上修改代码、补充回归测试并 `git commit`；
  - **禁止** `agy` 自行合并 `main`、直接 `git push origin main` 或自行执行 `docker build/run`；合并与上线部署统一由主控审计方（Qwen）在单测通过且 Diff 审核通过后执行。

---

## 5. Unraid 线上部署参考（仅限授权部署阶段）

- **宿主机源码路径**：`/mnt/user/appdata/anime115/src`（关联 `origin/main`）
- **宿主机数据卷**：`/mnt/user/appdata/anime115/data:/data`（含 `config.json` 与 `anime115.db`）
- **媒体库挂载**：`/mnt/user/media:/media`
- **构建与启动**：
  ```bash
  docker tag anime115:latest anime115:rollback || true
  docker build --network=host \
    --build-arg HTTP_PROXY=http://192.168.3.9:7890 \
    --build-arg HTTPS_PROXY=http://192.168.3.9:7890 \
    -t anime115:latest /mnt/user/appdata/anime115/src
  docker rm -f anime115 || true
  docker run -d --name anime115 \
    --restart unless-stopped \
    -p 8095:8095 \
    -e TZ=Asia/Shanghai \
    -v /mnt/user/appdata/anime115/data:/data \
    -v /mnt/user/media:/media \
    anime115:latest
  curl -fsS http://127.0.0.1:8095/health
  ```
