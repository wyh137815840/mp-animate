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
  - `healer.py`：死种自愈与自动换源引擎（识别 115 长期 0% 停滞或报错死种 -> 清理 115 云下载槽位 -> 拉黑死种 `infohash` -> 自动换源重抓）
  - `intro_skip.py`：自动片头片尾跳过（ARM / AniList / Bangumi + AniSkip 零下载提取 OP/ED 时间轴，经 Emby Chapter API 写入 `IntroStart` / `IntroEnd` / `CreditsStart`）
  - `steward.py`：观影感知管家（Emby `/Sessions` 零配置轮询 + `/webhook/emby` 下一集 115 直链/字幕/片头预热）+ 自然语言控番助手（对接 Magpie `cursor/auto` 免费极速模型，禁用 `qwen*`）
  - `ui.py`：零构建单文件暗色可视化追番驾驶舱（`GET /`，含放送周历、缺集漏斗、死种救援台与 Cursor AI 管家侧栏）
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

任何代码变更提交前，必须运行全量单元测试并确保 **100% 通过**（当前基线 **382 项测试**，随新增测试增长，以实际全绿为准）：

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

### 4.1 编排闭环（已落地，2026-11-29 首次完整跑通）

主控脚本在 NAS `/mnt/user/appdata/agy/{orchestrate,deploy,audit}.sh`（DSH 本地副本 `/workspace/anime115-ops/`）。

- **agy-worker 容器**：`agy-worker:latest`（`FROM python:3.12-slim` + git + fastapi/httpx≥0.27/uvicorn/p115client/tzdata），`--restart unless-stopped --network=host -v /mnt/user/appdata/agy:/root`。复用 OAuth token（无需重新授权）；启动包装 `/root/bin/agy-run`（`HOME=/root` + `SSH_CONNECTION` 触发无浏览器 OAuth + source `/root/agy.env` 代理）。`settings.json` 设 `toolPermission=always-proceed`。
- **安全 hooks（物理护栏）**：守卫 `/root/bin/pretool-guard.py`，master 副本 `/root/hooks-master.json`。
  - ⚠️ hooks **只对 agy 当前 cwd 自身的 `.agents/hooks.json` 生效**（全局 `~/.agents` 与父目录都不生效）。编排时须把 master 拷进克隆仓库的 `.agents/hooks.json` 并写入 `.git/info/exclude`（不入库）。
  - ⚠️ 守卫**只扫实际命令行 `toolCall.args.CommandLine`**，绝不扫 prompt 文本（prompt 里提到 merge/push main 会导致误拦所有命令）。
  - ⚠️ 合法 decision 值为 `allow`/`deny`/`ask`（`block`/`approve` 非法，会报 unsupported hook decision）。
  - 拦截：`git merge`、`git push … main|master`、任何 `docker`、`git reset --hard`、`git push -f`、`git checkout main`。
- **闭环步骤**（`orchestrate.sh <task> ...`）：
  1. `start <task> <spec_file>`：fetch→`checkout -B work/<task> origin/main`→拷 hooks→`agy -p "<spec>" --output-format json`（记 `conversation_id` 到 `worker:/root/tasks/<task>.conv`）→agy 提交并 push work 分支。
  2. **硬门禁1** `test <task>`：主控独立跑 `python3 -m unittest discover -s tests`，须全绿（不轻信 agy 回报）。
  3. **硬门禁2** `diff <task>`：主控独立审 `git diff origin/main...work/<task>`，逐条核对审查清单与红线。
  4. 不通过 → `rework <task> <feedback_file>`：`agy --conversation <id> -p "<意见>"` 原会话返工，**最多 3 轮**，超 3 轮停机保留分支向用户汇报。
  5. 通过 → `merge <task>`：主控 `git checkout main && reset --hard origin/main && merge --ff-only work/<task> && push origin main`，随后 `deploy.sh` 部署。
- **审计**：`audit.sh` 只读采集（代码版本/容器/health/status/日志/SQLite 队列）；每日 09:00 定时只读审计 + 红线核对，发现问题只汇报、等用户拍板才启动闭环。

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

### 5.1 自动化部署（主控专用 `deploy.sh`）

`deploy.sh` 封装上述流程并加验收/回滚：`git fetch + reset --hard origin/main` 同步 → `docker tag latest rollback` 备份 → 代理构建 → `docker rm -f` + 规定参数 `run` → 轮询 `/health` 须 `ok:true` → **失败自动回滚 `anime115:rollback`**。严禁触碰 `/data/config.json` 与 `anime115.db`（backup 用 SQLite online backup 只读源库，写 `/data/backup/`）。

- ⚠️ **部署凭据坑（2026-11-29 首次部署踩到）**：NAS 宿主 `/mnt/user/appdata/anime115/src` 仓库默认**无 git 凭据**，`deploy.sh` 的 `git fetch` 会报 `could not read Username for 'https://github.com'`。须给该 repo 配本地凭据与代理：
  ```bash
  git -C /mnt/user/appdata/anime115/src config credential.helper "store --file=/mnt/user/appdata/agy/.git-credentials"
  git -C /mnt/user/appdata/anime115/src config http.proxy  http://192.168.3.9:7890
  git -C /mnt/user/appdata/anime115/src config https.proxy http://192.168.3.9:7890
  ```
- 部署后验收：容器 `(healthy)`、`/health` ok、`git -C src rev-parse HEAD` 与 `origin/main` 一致、`anime115:rollback` 镜像存在（可一键回滚）。

---

## 6. 已知坑与审查教训

1. **部署凭据**：见 §5.1，NAS src 仓库需单独配 credential.helper + 代理。
2. **hooks 作用域**：只对 cwd 的 `.agents/hooks.json` 生效；守卫只扫 `CommandLine` 不扫 prompt；decision 用 `allow`/`deny`（见 §4.1）。
3. **退避 vs turbo（b1242a1 审查 H1）**：指数退避若在 turbo 高频窗口期生效，会把新订阅首次未落地的任务推迟 10 分钟，削弱秒级入库。修法：turbo 期间（`time.monotonic() < turbo_until`）本轮强制 `organize_backoff=False`，空闲轮才退避。**新增「整理重试/退避」类逻辑时务必回归新订阅极速入库。**
4. **异常分支退避（M1）**：`run_organize` 的 `except Exception` 分支也要计退避，否则持续异常任务每轮高频重试。
5. **抢更跨季（M2）**：airing 抢更用 TMDB 原始季集，跨季合并/绝对集号须经 `_resolve_episode`+`season_caps` 换算后再比對 `seen_episodes` 键，否则漏抢或重复搜。
6. **缓存失效对称（L1）**：`_CachedOrganizeSession.ensure_dir` 须同时失效自身与父级目录缓存（与 `move` 一致）。
7. **测试环境**：DSH 工作区 python3.11 无 p115client 且 httpx 旧（`proxy=` 参数需 httpx≥0.27）；跑测试用 `/workspace/anime115-standalone/.audit-venv`（httpx 0.29）或 worker 容器（python3.12）。
8. **双向跨季编号兼容（选片 + 整理四象限 100% 闭环）**：
   - **正向**（MP 分季订阅、字幕组用绝对集号连着数，如《我推的孩子》S1=11/S2=13 发片写 `12-24` 或 `[15]`）：**选片阶段**由 `anime_dmhy._resolve_absolute_episode` + `SearchOptions.season_caps` 换算为 `S02E01-E13` / `S02E04`，**整理阶段**由 `anime_jobs._resolve_episode` + `season_caps` 换算入库；
   - **反向**（TMDB 单季大合集、字幕组分季编号，如《Re:0》S1=85、《租借女友》S1=60、《更衣人偶》S1=24、《我心里危险的东西》S1=25，TMDB 不存在 S2/S3 且 `season_caps` 未拆分该季）：由 `StandaloneTmdb.mega_season_offsets` 读取 TMDB 官方 `episode_groups` 的 `Seasons`（type=6，排除 `Cours` 半季）自动生成 `reverse_season_offsets`；**选片阶段**（`anime_dmhy._resolve_reverse_season`）与**整理阶段**（`anime_jobs._resolve_episode`）统一把 `S02E01` / `S04E01` 精准折算回 `Season 01` 绝对集号（如 `S01E26` / `S01E67`，且防 `S02E26` 双重叠加），绝不建假 `Season 02/04` 目录，也不误伤正常分季番。
9. **正片准入门槛**：禁止用大体积阈值（如 150MB）充当正片判定，统一采用「语义黑名单（音乐/OST/PV/CM/广告）+ 外语字幕黑名单 + 15MB 物理防伪底线 + 整理阶段视频白名单」四维准入。
10. **云端到地自愈（`missing_hunter` 第 0 层）**：在 5 源搜片前优先扫描 115 `/动漫` 对应番剧的 `Season XX`（含最大深度 3 的未展平合集子目录，跳过 PV/特典/Scans/Fonts），对「115 已有但本地缺 `.strm`」的正片自动补生成标准 `.strm` 与简体优先伴随外挂字幕（绝不覆盖已有文件）并刷新 Emby，彻底消除“115库里已有这一集”导致的假缺集死循环。
11. **欧美 Scene/BDRip 点分隔整季包拆包**：`_pack_series_labels` 必须提取 `SxxExx` 之前的点/下划线归一化剧名前缀（如 `Mob.Psycho.100.S01E01.REPACK.1080p.BluRay.x265-Legion.mkv` → `Mob Psycho 100`），避免无括号的技术参数粘连在剧名上导致 `_pack_items` 误拒并回退报错 `不止一个视频`。
12. **静默空轮询进度回滚**：`_run_guarded` 在执行前必须快照 `prev_progress`；凡命中 `_is_silent_noop_run`（`airing_turbo`/`auto_healer`/`auto_missing` 无产出）提前返回时，必须将 `self._progress` 与 SQLite `kv["progress"]` 还原为 `prev_progress`，严禁中途上报的 `phase="running"` 残留在顶部状态栏造成“假进行中”。
13. **中英双语连写目录防分裂与短标题兼容**：像 `神之塔 -Tower of God (2020)` 这类 2–3 字短中文名 + 英文后缀的目录，`resolve_show_folder` 与 `_scan_local_strm_inventory` 均需按 `\s*[-–—/|]\s*(?=[A-Za-z])` 拆分双语段匹配，避免因 `len >= 4` 门槛导致漏斗漏计或云端自愈新建重复目录。
14. **后台缺集轮转与 AI 管家防误判**：后台缺集猎手必须走 Round-Robin（按 `missing_hunt_history.ts` 最久未补优先）+ 自适应双速（积压期 30 分钟/8 部，常态 2 小时/6 部），禁止只按缺集最少截断导致大缺口番永久饿死；AI 管家对话必须注入实时全库订阅清单与动漫片名防误判声明（防《我心里危险的东西》等片名触发安全护栏误报）。
15. **独立季号解析与无 TMDB ID 新番防误报**：`anime_names._seasons_in_text` 必须包含独立 `S\d{1,2}`（如 `S2 [01]`、`S2][03]`）与 `∬`（五等分第 2 季），严禁把第二季单集误判为 `(1, ep)` 顶替第一季缺集；MP 订阅缺少 `tmdb_id` 时由 `StandaloneTmdb.resolve_id_cached` 自动反查并按周缓存，防止未播出新番被总集数误报为缺集。
16. **短词截取防泛化与老番第 1 季深搜**：`sources._short_keywords` 严禁截出长度 `< 4` 的纯 ASCII 词（如把 `Re：从零开始的异世界生活` 切成 `"Re"`）；`search_missing` 大缺口模式对 `season == 1` 也必须拼接 `S01` / `第一季` 与 `{romaji} S01`，防止多季续作刷屏淹没老番第 1 季合集。
