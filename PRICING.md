# 模型费率核对记录

2026-12-25 维护 **51 个具名费率**（v2.3.0 补齐 `gemini-helium` 与 `kimi-k3.2-flash` 官方费率卡及思考档位/渠道别名）及 1 个通用兜底项，基于**历史分段生效计价（`effective_periods`）+ 防启动回溯覆盖门禁 + 每周动态价格与优惠扫描机制**。标准价表见 [pricing.default.yaml](pricing.default.yaml)。单位为每百万 Token，币种见各项 currency。运行时优先读取用户目录下的 `.agent-usage-hub/pricing.yaml`，默认配置只补缺失项（含 `pricing_sources` 官方来源清单）。

历史用量按事件发生时刻（UTC 左闭右开 `[effective_from, effective_to)`）匹配对应历史生效分段，新增未来调价或促销截止不会回溯覆盖历史账单。启动时若磁盘 `pricing.yaml` 变更且影响历史金额，默认只记录待确认 Dry-Run 差异（`GET /api/v1/pricing/audit`），严禁静默改写全库历史，需经预览后通过 `POST /api/v1/pricing/recompute` 或 CLI 显式确认。来源明确上报的金额优先，包括零值。订阅调用仅计算等效价值，固定月费、赠金与账户配置另行管理。没有厂商出账记录的按量调用仍为估算，不能凭看板金额确认扣款。

## 定价依据

| 范围 | 本次取值依据及适用条件 |
|---|---|
| OpenAI | [官方价表](https://developers.openai.com/api/docs/pricing)及 [6.3 Astra](https://developers.openai.com/api/docs/models/gpt-6.3-astra)、[6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra)、[6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol)、[6.1 Sol](https://developers.openai.com/api/docs/models/gpt-6.1-sol)、[6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra)、[6 Astra](https://developers.openai.com/api/docs/models/gpt-6-astra)、[5.6 Sol](https://developers.openai.com/api/docs/models/gpt-5.6-sol) 模型页。采用标准档，显式缓存写按短时档；OpenAI Responses 自动前缀缓存未配置付费保留时归入普通未缓存输入（1.0×，不加收 1.25× 缓存写溢价）。单次输入超过 272,000 时整笔输入和缓存按两倍，输出按 1.5 倍。|
| Google | [Gemini 费率](https://aistudio.google.com/docs/pricing)及[缓存规则](https://aistudio.google.com/docs/caching)。以 `effective_periods` 显式分段：[Argon](https://blog.google/innovation-and-ai/models-and-research/gemini-models/introducing-gemini-4-argon/) 和 [Carbon](https://blog.google/innovation-and-ai/models-and-research/gemini-models/gemini-4-carbon-now-available/) 首发价到 2026-11-30，3.8 Flash 于 2027-01-01 切价，Gemini 4 / Gemini Helium（`$1.50/$0.075/$1.50/$7.50`，1M 上下文）于 2027-01-12 调整独立写入费。日期按 UTC 左闭右开划分。|
| Anthropic | [Claude 全球标准价](https://platform.claude.com/docs/en/about-claude/pricing)，取 5 分钟写入档，分别核对四款 Opus、三款 Sonnet、Fable 5（`$10/$1/$12.5/$50`）、Fable 5.2（`claude-fable-5-2`，2026-11-09 起 `$8/$0.20/$10/$40`）和 Haiku 4.5。|
| xAI | [Grok API](https://docs.grok.com/developers/pricing) 4.5、4.6 和 4.7 在输入达到 200,000 时整笔调价。|
| Kimi | [Kimi 开放平台](https://platform.kimi.com/)及[缓存文档](https://platform.kimi.com/docs/guide/context-caching)，K3 系列取 5 分钟写入档；K3.2 Flash（`kimi-k3.2-flash`，含 `k3.2-flash` / `kimi-coding/k3.2-flash` 别名）取官方 `$0.30/$0.006/$0.30/$1.20`（1M 上下文）。旧型号采用[腾讯云参考价](https://cloud.tencent.com/document/product/1823/130055/)及[百炼价表](https://help.aliyun.com/zh/model-studio/model-pricing)。[Kimi Code 型号表](https://www.kimi.com/code/docs/kimi-code/models.html)中的 kimi-for-coding 按 K2.8 Preview 估算。历史别名可能有变化。|
| DeepSeek | [峰谷价格](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/)按北京时间计算。周末和[2026 年](https://www.beijing.gov.cn/cs/gncs/zcwj/202603/t20260327_4568275.html)、[2027 年](https://www.gov.cn/zhengce/content/202611/content_7085101.htm)公布的放假日期按空闲价。2028 年前需更新假期表。|
| 千问 | [百炼北京价](https://help.aliyun.com/zh/model-studio/model-pricing)和[缓存价](https://help.aliyun.com/zh/model-studio/context-cache)。采用标准原价及隐式读取档；3.7 Plus 按 256K 分档。阿里云百炼夜间 4 折（22:00–08:00 CST）仅适用于 Token Plan / 生态订阅而非纯按量 API，故按量价表保持标准原价。|
| 智谱 | [GLM 标准价](https://docs.bigmodel.cn/cn/guide/start/pricing)，5.3 和 5.4 的价格未变。|
| MiniMax | [MiniMax 标准价](https://platform.minimax.cn/docs/pricing/overview)，M3 按 512K 分档。M2.5、M2.7 取[百炼托管价](https://help.aliyun.com/zh/model-studio/model-pricing)作为参考。|

## 动态巡检与更新边界

- **每周动态扫描**：通过 `py -3.12 scripts/pricing_weekly_scan.py --scan` 或 `POST /api/v1/pricing/scan` 定期检查 9 大厂商官方价表来源、未来 45 天内生效/到期节点（如 `2027-01-01`、`2027-01-12` 与节假日表到期）及活跃兜底未定价模型，报告落盘至 `~/.agent-usage-hub/pricing_scans/`，**绝不自动改写现网费率或历史账单**。
- **单次输入与分段口径**：单次输入由未缓存输入、缓存读取、缓存写入三个互斥字段相加；模型输出含推理用量；千问、MiniMax 的 K 按 1024 折算；时间条件按 UTC 左闭右开 `[effective_from, effective_to)`；`off_peak` 支持显式单价或按当前分档动态乘数 `multiplier`。
- `codex-auto-review` 和 `kimi-k3-agent` 无法确认独立公开单价，沿用既有估值。未知模型仍走 `default` 并计入兜底统计。
- 无独立写价时，单独记录的写入量一般按普通输入估值。MiniMax M3 及更新型号沿用原有写入字段口径。无法从明细确定的加速服务、地域附加费、长时缓存、图片生成、工具及渠道优惠均未另计。
- 下次更新须核对默认文件与用户覆盖项，优先追加 `effective_from` 新分段而非直接改写旧单价；先备份并在副本上验证（`--preview-recompute`），按同一组事件对比新旧金额，验证明细、每日汇总、任务汇总与工作台账守恒后再正式生效。
