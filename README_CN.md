# Agent Usage Hub — 多 Agent 实时用量与成本看板

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB.svg)](https://www.python.org/)
[![Node.js 22+](https://img.shields.io/badge/Node.js-22%2B-339933.svg)](https://nodejs.org/)
[![Local-First](https://img.shields.io/badge/Mode-Local--First%20%C2%B7%20Read--Only-0f766e.svg)](#安全模型)

**[English](README.md)** · **[定价依据](PRICING.md)** · **[安全政策](SECURITY.md)** · **[更新日志](CHANGELOG.md)**

本地优先、纯只读的多 Agent 用量与成本观测看板。

统一只读观测 **Codex**（含纯只读 **Skydive** 活动观察）、**Antigravity**、**Claude Code**、**Kimi（Kimi Work + Kimi Code）**、**Hanako / OpenHanako**、**DeepSeek Harness (`dsh`)**、**Gemini CLI** 与 **OpenCode** 的本地会话日志，实时呈现：五维 Token 拆解、任务与项目归因、订阅 vs API 实付杠杆、带证据仲裁的配额水位，以及零误差守恒的工作项目台账。

> **架构级隐私边界：** 所有采集与分析全部留在本机完成——不代理、不拦截任何上游 API 流量，不爬取浏览器 Cookie，不上传任何日志。
>
> **原生中英双语界面（English / 简体中文）：** 首次打开按浏览器语言自动匹配（英文默认 `$`、中文默认 `¥`），也可随时通过顶栏 `EN / 中` 按钮或 `?lang=en|zh` 一键切换，所有页面、图表、弹窗与诊断建议 0ms 同步切换。

![Agent Usage Hub 总览界面（内置合成演示数据）](docs/images/zh/overview.png)
*本仓库全部展示截图均由内置 `--demo` 合成演示数据生成，不含任何真实个人日志或账单。*

---

## 60 秒上手（零风险先试玩）

环境要求：**Python 3.12+** 与 **Node.js 22+**（仅首次构建前端时需要）。

```bash
# 1. 安装后端依赖
pip install -r requirements.txt

# 2. 构建前端静态产物（首次构建一次，产物落于 frontend/dist 由后端托管）
cd frontend
npm ci
npm run build
cd ..

# 3a. 一键体验隔离演示模式（全合成数据，绝不读取真实日志或 ~/.agent-usage-hub）
python -m backend.app --demo

# 3b. 或启动正式本机服务（只读扫描本机各 Agent 日志 -> http://127.0.0.1:8787/）
python -m backend.app
```

- Windows 在构建完前端后，可直接双击 `start_hub.cmd`，或运行 `powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1` 注册当前用户登录静默自启（`-Uninstall` 卸载）。
- 首次正式运行会自动创建 `~/.agent-usage-hub/`。可通过 `AGENT_USAGE_HUB_DATA_DIR` 重定位运行目录（请置于云同步目录之外，避免 SQLite 文件锁冲突）。
- 如果尚未构建前端就访问 `http://127.0.0.1:8787/`，浏览器会展示清晰的构建引导页而非冷冰冰的报错。

---

## 架构

```mermaid
flowchart LR
    subgraph SRC["本地 Agent 日志（只读）"]
        CX["Codex<br/>~/.codex"]
        AG["Antigravity<br/>~/.gemini/antigravity"]
        CL["Claude Code<br/>~/.claude"]
        KM["Kimi Work / Code"]
        HK["Hanako / OpenHanako<br/>~/.hanako"]
    end

    subgraph HUB["Agent Usage Hub · 127.0.0.1:8787"]
        AD["适配器<br/>增量游标 · 去重 · 防抖"]
        DB[("usage_hub.sqlite<br/>WAL + 物化汇总")]
        WL[("work_ledger.sqlite<br/>单写者侧车")]
        BK["计费核<br/>整数微美元 · FEFO 赠金"]
        QE["配额证据仲裁<br/>四档可信度"]
        API["FastAPI<br/>REST + SSE"]
    end

    UI["React 看板<br/>frontend/dist"]
    MCP["Antigravity MCP 插件<br/>Hanako 伴生 App"]
    EXT["自定义 Agent<br/>POST /api/v1/ingest/batch"]

    SRC --> AD --> DB
    DB --> WL
    DB --> BK
    DB --> QE
    BK --> API
    QE --> API
    WL --> API
    API --> UI
    API --> MCP
    EXT --> API
```

## 八端支持矩阵

| Agent | 本地读取路径 | 去重 / 防抖 | 配额探测 |
|---|---|---|---|
| **Codex** | `~/.codex/sessions/**/*.jsonl`（含 `archived_sessions`）、`state_5.sqlite`、`.codex-global-state.json`、`skydive/**/primary.sqlite3`（只读元数据） | EOF 感知增量游标；`response_id` / 序号去重；重命名标题同步；已滚动线程的分叉继承基数扣减与子线程 BFS 展开 | 内嵌 `rate_limits` 快照（`embedded_log`）与重置倒计时；Skydive 活动窗通过官方 `7d_weekly` 差分独立估算（不解密密文） |
| **Antigravity** | `~/.gemini/antigravity/brain/*/.system_generated/logs/transcript.jsonl`、`conversation_summaries.db`、`config/projects/*.json`、annotations | 确定性内容指纹 + 分叉祖先链；原生侧栏项目夹映射与 EOF 标题/项目同步；独立子代理严格保护 | 官方 `agy usage --json` CLI 轮询（90 秒）：`7d_gemini`、`5h_rolling`、`7d_claude` |
| **Claude Code** | `~/.claude/projects/**/*.jsonl` | `requestId` 流式去重；子代理日志折叠；跨平台项目目录名还原 | 诚实本地估算（滚动 5h / 7d 实耗） |
| **Kimi Work / Code** | Kimi Work `daimon`（Kimi 桌面端本地存储目录）`sessions/`；`~/.kimi-code/sessions/**/wire.jsonl` | `usage.record` 去重；有限深度 scandir；`state.json` 会话 ID 映射 | Kimi Code OAuth → API `remaining`；HTTP 401 自动回落长效 API Key |
| **Hanako / OpenHanako** | `~/.hanako/usage-ledger.sqlite`、`session-manifest.db`、`task-runtime.sqlite`、实时 JSONL | `entry_order` / `requestId` 去重；SQLite + WAL 签名跳过；JSON 任务包装解包与 220 字标题保真 | 本地密钥读取供应商余额 API（Moonshot / DeepSeek）；阿里云百炼 Token Plan 官方 CLI（`bl usage token-plan --output json`，OAuth 刷新损坏直出 `bl login` 指引）；其余按预算估算 |
| **DeepSeek Harness (`dsh`)** | `~/.dsh/sessions/**/*.{jsonl,jsonl.zstd,jsonl.zst}`、可选 `sessions.sqlite`/`dsh.db` | 增量 JSONL 偏移 + zstd 游标；`--cwd--` 路径还原；缓存命中/未命中守恒 | 本地密钥查询 DeepSeek 余额 |
| **Gemini CLI** | `~/.gemini/tmp/*/chats/session-*.{jsonl,json}` + `.project_root` | 增量 JSONL / 传统 JSON 游标（与 `~/.gemini/antigravity` 隔离）；`cached`/`thoughts`/`tool` 守恒 | 预算估算（`gemini-api`） |
| **OpenCode** | `opencode.db`（`OPENCODE_DATA` / `XDG_DATA_HOME` / `~/.local/share/opencode` / `%LOCALAPPDATA%`） | 纯只读 WAL 快照；兼容 JSON `data` 与扁平列双 Schema；保留父子会话层级 | 按模型所属供应商自动路由计费 |
| **自定义 Agent** | `POST /api/v1/ingest/batch`（Push Ingest） | 调用方提供稳定 `event_id` | 受限 Schema 下的调用方自报快照 |

## v2.3.0 核心能力

- **八端本地编码助手接入 + Codex Skydive 纯只读黑盒观察**：原生支持 **Codex**、**Antigravity**、**Claude Code**、**Kimi**、**Hanako**、**DeepSeek Harness (`dsh`)**、**Gemini CLI** 与 **OpenCode**（未安装助手默认不在首页占地，安装或使用后自动出现）；新增独立隔离的 **Codex Skydive** 黑盒活动观察器（`quota_delta_est`），仅读明文任务标题与活动时间线并结合官方 `7d_weekly` 快照差分归因，严禁解密密文、严禁向精确账单注入合成 Token。
- **结构性元数据保真与 51 项官方费率卡**：补齐 Antigravity 原生侧栏项目夹映射与 EOF 更名同步、Codex 更名线程同步、Hanako JSON 包装解包与历史截断标题修复、早期历史回补子线程 BFS 展开，以及 `gemini-helium` 与 `kimi-k3.2-flash` 官方费率卡。

- **原生中英双语功能界面（English / 简体中文）**：覆盖全部 8 大页签、弹窗抽屉、ECharts 图表、灵活打包、工作台账与九维健康诊断建议；按浏览器语言自动识别并支持顶栏 `EN / 中` 瞬时切换与 `?lang=en|zh` 直达，配套自动化零漏译门禁。
- **大数据量流畅智能搜索与输入法保护**：预编译中英模糊匹配引擎配合任务文档缓存、工作台账按 `run_id` 不可变段索引及命中任务集定向 SQL 查询；前端统一接入输入法组合态（IME）保护、650ms 防抖、回车/按钮直搜、在途请求自动取消、搜索期 SSE 30 秒节流与专题包明细默认 100 行分页（顶部汇总与图表仍全量精确核算）。

- **专题任务包（灵活打包）与跨天用量统计**：支持把分散在多天、多 Agent 窗口里的相关任务自由组装成可复用的「专题任务包」——跨搜索手工勾选记忆篮与统一检索规则取并集，支持任意深度子任务展开、排除项优先、按任务级时间窗精确裁剪、零重复计费与可解释命中证据（详见下方口径说明）。
- **五维 Token 拆解**：未缓存输入 / 缓存读取 / 缓存写入 / 输出 / 推理，逐事件、任务、模型、项目、按日汇总，含缓存节省与上下文膨胀曲线。
- **历史分段生效计价与每周价格巡检**：新增 UTC 左闭右开 `[effective_from, effective_to)` 分段生效费率（`effective_periods`）与动态错峰倍率；启动防历史回溯篡改（默认 Dry-Run 差异预演 + 显式作用域重算 `POST /api/v1/pricing/recompute`）；内置 SSRF 护栏的每周公开价格/优惠巡检器（`scripts/pricing_weekly_scan.py`、`/api/v1/pricing/audit|scans|scan`）。
- **四档配额可信度、官方 CLI 实测与采样新鲜度**：每个窗口标注 `official` / `cli_calibrated` / `local_estimate` / `unknown`；支持 `agy usage --json` 与阿里云百炼 Token Plan 官方 CLI（`bl usage token-plan --output json`）单飞异步缓存探针，异常时自动保留最近有效值或回退预算估算。重置优先仲裁区分固定窗真重置、时钟偏差（`pending_reset`）、滚动窗自然释放、同周期骤降（`suspect`）与跨源 >25pp 冲突（`contradicted`）；过期快照回退 `unknown`。
- **只读配额建议**：`GET /api/v1/quotas/advice`（Schema 2.0）、MCP 工具 `get_quota_advice` 与 CLI `advice`：峰谷定价窗与下次翻转时刻、FEFO 下一笔赠金到期、现金溢出风险、原始采样时间 `observed_at` 与陈旧秒数 `observed_age_seconds`，以及通用推荐排序。未知 / 过期 / 冲突 / 耗尽（≤2%）池严禁进入正面推荐。
- **工作项目台账与跨窗口工单归组**：板块 → 工作项 → 会话片段 → 按需脱敏轮次证据；支持无目录命中时的跨日显式多段工单归组，按项目/工作区及括号/分期/分区限定词严格隔离防误并，并保留独立短工作段。全部金额以整数微美元（刻度 1,000,000）核算并采用确定性最大余数分摊，四口径 `conservation_diff_micro == 0`，改归幂等（`expected_revision`，冲突返回 HTTP 409）。
- **FEFO 赠金账本**：多笔订阅赠金按先到期先核销回放；每笔事件清晰拆分为独立 API 实付 / 赠金抵扣 / 订阅等效价值。
- **九维健康诊断**：缓存命中漂移、上下文膨胀、非主对话开销、高阶模型低效使用、轮次震荡、慢响应、额度与同步健康、跨会话重复、未定价模型回退；每条结论附严重度与潜在节省估算。
- **非阻塞运行稳定性与 SQLite WAL 防护**：`/api/v1/health` 改纯异步零阻塞；仓外自动滚动脱敏运行/崩溃/故障日志（Windows 为 `%LOCALAPPDATA%\AgentUsageHub\logs`，Linux/macOS 为 `~/.local/state/agent-usage-hub/logs`）；SQLite 坏连接淘汰与停机排空防死锁；活库读取统一 `mode=ro` + `query_only=ON` 快照事务，JSONL 半行不前进游标。
- **成本溯源与有效活跃时长**：任务级透出 `source_reported` / `rate_card` / `mixed_with_fallback` / `fallback_only`（来源实报金额含零值优先）；3 分钟停顿截断与全局区间并集去重，避免并发父子任务重复累加专注时长。

### 专题任务包（灵活打包）如何统计跨天用量

- **统一检索语法**：任务页、专题包关键词与单列历史补估共用同一套检索规则，覆盖标题、任务 ID、项目名、工作区路径及所选日期内调用过的模型名。空格表示多词同时命中（可跨字段），`|`、`,`、`、`、`;` 分隔多组 OR 条件，带平台前缀的任务 ID 按字面匹配。
- **任意深度折叠与排除优先**：手工勾选与关键词命中取并集，排除项始终优先。开启包含子任务后按父子链逐层展开，遇到排除项即停止；其下独立手选或命中关键词的子任务仍可入包。多个入口命中同一任务时归并至最高入选祖先，每笔事件严格只计一次，折叠后再四舍五入且仅统计时间窗内有请求的贡献者。
- **时间窗裁剪与独立口径**：打开专题包默认统计全部历史，可一键切至任务页所选日期（按账本时区含首尾日）；单任务可另设精确时间窗，子任务默认继承最近一级时间窗。分析接口返回 `selection_scope`、`match_source`、`match_evidence` 与 `children`，预览已保存专题时支持临时清空手选或关键词而不改动原包；API 实付、赠金抵扣与订阅等效金额始终分列呈现。

## 更多界面预览（合成演示数据）

### 订阅 vs API 杠杆与多平台额度水位
![额度与成本](docs/images/zh/quotas.png)

### 工作项目台账（四口径零误差守恒）
![工作项目台账](docs/images/zh/work-ledger.png)

### 九维健康诊断
![九维健康诊断](docs/images/zh/diagnostics.png)

<details>
<summary>手机竖屏响应式预览（390×844）</summary>

![手机端总览](docs/images/zh/mobile-overview.png)

</details>

## 配置说明

| 文件 | 用途 |
|---|---|
| [`config.example.yaml`](config.example.yaml) | 带完整注释的配置模板：服务、采集、账户路由、分段账单、赠金、续费测算 |
| `config.default.yaml` | 脱敏默认值，**仅在内存中合并**，绝不回写磁盘上已有的 `config.yaml` / `pricing.yaml` |
| `~/.agent-usage-hub/config.yaml` | 用户实际生效配置：`server.access_token`、账户、月费、币种（`USD` / `CNY` / `AUD`）、`billing_periods`、`credit_grants`、`renewal_plan` |
| [`pricing.default.yaml`](pricing.default.yaml) | 每百万 Token 费率卡，含上下文分档、缓存规则与错峰时段 |
| [`PRICING.md`](PRICING.md) | 每一条单价的公开依据与估算边界；采信任何费用数字前建议先读一遍 |

若通过隧道或局域网在本机回环之外访问看板，请务必设置 `server.access_token`。前端会自动弹出登录门禁，CLI 与 MCP 通过 `AGENT_USAGE_HUB_TOKEN` 或 `--token` 透传。

## Antigravity MCP 插件与 Hanako 伴生 App

执行一键部署，将侧边栏 / 辅助栏 MCP App 与 `usage-hub` 技能安装到本地（`requirements.txt` 已包含 `mcp<2` 依赖）：

```bash
python antigravity-plugin/deploy_antigravity_plugin.py
```

MCP 工具：`open_usage_dashboard`、`get_usage_summary`、`get_quota_advice`、`ensure_hub_running`——全部只读并遵循同一访问令牌。配套独立发布的 **Hanako v2 App**（[`hanako-usage-dashboard`](https://github.com/hshenhao97-debug/hanako-usage-dashboard)）可完全脱机扫描本地账本，并在本机 Hub 运行时通过回环按需联动。

## 测试与无头多端巡检

所有浏览器巡检脚本默认在**随机空闲端口拉起隔离合成服务端**，不读取任何真实用户日志，也不干扰本机已运行的 Hub。

```bash
# 后端完整测试（含开源隐私卫生门禁）
python -m pytest -q

# 可选无头 Playwright 多端几何与交互巡检
pip install playwright
python -m playwright install chromium

python tests/ui_i18n_playwright.py ./_ui_i18n_out                # 5 视口英文零漏译 + 实时 EN/中 切换巡检
python tests/ui_audit_playwright.py ./_ui_audit_out              # 5 视口 + 鉴权锁屏流程
python tests/ui_work_ledger_playwright.py ./_ui_work_ledger_out  # 4 视口工作台账下钻 + 配额徽章
python tests/ui_quota_sort_playwright.py ./_ui_quota_sort_out    # 6 视口鼠标/触屏/键盘卡片排序
```

如需审计本机已运行实例，给任意巡检脚本加上 `--url http://127.0.0.1:8787/` 即可。

## 安全模型

默认仅绑定本机回环（`127.0.0.1:8787`）；可选 `access_token` 搭配可撤销 `HttpOnly` 会话 Cookie 与 60 秒一次性引导码；全写接口强制同源 CSRF 校验；外部写入采用受限 Schema；L4 原句证据按需开启且自动脱敏密钥。远程访问方案（Cloudflare Tunnel + Zero Trust、Tailscale）与完整威胁模型见 [`SECURITY.md`](SECURITY.md)。

## Push Ingest 接入协议

自定义 Agent 可向 `POST /api/v1/ingest/batch` 推送标准事件（配置 `ingest_token` / `access_token` 时附带 `Authorization: Bearer <token>` 或 `X-Ingest-Token`）：

```json
{
  "tasks": [{
    "task_id": "custom:job_001",
    "agent_id": "my-agent",
    "title": "Sample Task",
    "status": "running",
    "workspace_path": "/work/project"
  }],
  "events": [{
    "event_id": "custom:req_001",
    "agent_id": "my-agent",
    "task_id": "custom:job_001",
    "provider": "openai",
    "model_raw": "gpt-6.2-sol",
    "input_uncached": 4200,
    "cache_read": 18000,
    "output_total": 850,
    "duration_ms": 3200,
    "duration_quality": "exact",
    "occurred_at": "2026-12-01T13:00:00Z"
  }]
}
```

外部写入不能修改内部采集游标，也不能伪造官方（`exact_api` / `embedded_log`）配额快照——受限 Schema 会以 HTTP 422 拒绝。

## 仓库目录结构

```text
backend/            FastAPI 应用、五端适配器、聚合器、计费核、诊断引擎、价格巡检、WorkLedger、demo_seed
frontend/           React 18 + Vite + Tailwind + ECharts 前端（构建至 frontend/dist）
antigravity-plugin/ MCP App、MCP 服务、usage-hub CLI 技能与部署脚本
scripts/            独立只读维护脚本（每周公开价格与优惠巡检）
tests/              pytest 测试集与无头 Playwright 巡检脚本（全合成夹具）
config.example.yaml 带注释的通用配置模板
pricing.default.yaml 默认模型费率卡（含分段生效 effective_periods）· PRICING.md 依据与估算边界
```

## 贡献与开源协议

开发流程、模型单价提交规范与隐私卫生门禁详见 [`CONTRIBUTING.md`](CONTRIBUTING.md)。本项目基于 [MIT License](LICENSE) 开源。
