---
name: usage-hub
runtime: both
description: |
  多 Agent 实时用量与成本看板快捷入口——查询 Codex、Antigravity、Kimi、Hanako、Claude Code 的实时运行任务、Token 消耗、平台剩余额度、反重力 Gemini/Claude 双池用量及「订阅 vs API」三色成本杠杆，支持一键打开看板页面、校准额度百分比，并提供只读配额建议（余量、重置倒计时、赠金到期与峰谷费率排序）。
metadata:
  version: "1.1.0"
---

# 多 Agent 用量看板入口

## 定位与入口

统一对接本机常驻服务 **Agent Usage Hub**（默认 `http://127.0.0.1:8787/`，数据目录 `~/.agent-usage-hub/`）。

- 如启用了 `server.access_token`，可通过 `--token`、环境变量 `AGENT_USAGE_HUB_TOKEN` 或 `~/.agent-usage-hub/config.yaml` 自动透传。
- 通过 `AGENT_USAGE_HUB_APP_DIR` 指定服务源码目录（如未设置则按仓库相对路径或 `~/.agent-usage-hub/hub_app_dir` 解析）。

## 常用操作

### 1. 查询多 Agent 实时汇总与订阅/API 杠杆

```powershell
python scripts/usage_hub_cli.py summary --period today
python scripts/usage_hub_cli.py summary --period 30d
python scripts/usage_hub_cli.py summary --period all
```

### 2. 打开桌面可视化看板

```powershell
python scripts/usage_hub_cli.py open
```

### 3. 命令行快速校准订阅剩余额度百分比

```powershell
python scripts/usage_hub_cli.py calibrate --account antigravity-plan --window 7d_gemini --remaining 65
python scripts/usage_hub_cli.py calibrate --account kimi-code-sub --window 5h_rolling --remaining 80
```

### 4. 只读配额建议（v1.1.0 新增）

汇总各额度池余量、重置倒计时、赠金下一笔有效到期（FEFO，取最早到期的有效赠金而非最晚到期日）、按费率卡独立计算的峰谷时段，并给出通用规则排序的可用池建议。证据未知、已过期、相互矛盾或已耗尽（剩余 ≤2%）的池不会进入正面推荐。

```powershell
python scripts/usage_hub_cli.py advice
python scripts/usage_hub_cli.py advice --task-kind general
python scripts/usage_hub_cli.py advice --json
```

- `--task-kind` 为可选通用任务标签，默认 `general`；v2.0 建议排序为任务无关的通用规则。
- `--json` 输出冻结 schema 2.0 完整 JSON（`pools` / `pricing_windows` / `recommendations` / `summary_text`）。
- 遇 401/403 明确报错并以非零码退出，不会绕过鉴权；后端低于 v2.0.0（无 advice 端点）时同样明确报错。

MCP 侧对应只读工具 `get_quota_advice(task_kind: str = "general")`：透传已有 Bearer token 调用本地 `/api/v1/quotas/advice`，返回中文摘要与关键池余量、重置倒计时；未鉴权（401/403）时直接返回明确的鉴权错误提示。
