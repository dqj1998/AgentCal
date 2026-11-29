# 失败自愈 Agent（SelfHealAgent）实施计划 — 2026-11-29

## 背景

2026-11-28 的 `LocalLLM-Part2发布` 任务：Medium（primary）以
`human_required:no_source_text` 失败，7 个兄弟 outlet 先 `defer:waiting_for_medium`
重试 5 次，最终也全部以 `no_source_text` 进入 `blocked_human`。8 个失败任务，
同一个根因。用户的诉求不是手工改 `marketing.py`，而是建立一个自动监视失败、
调用 LLM 修复对应 Agent 的机制。

## 范围与边界

- 这是用户明确要求的新能力，属于架构 v4 §0「no agent-to-agent handoff」之外的一次
  显式扩展。为尽量不破坏既有分层，SelfHealAgent **不是** `REGISTRY` 里的角色
  Agent，不接任务、不进 worker，而是 Supervisor 层的控制面组件：只读失败数据，
  写自己的账本表，所有任务状态写入仍走 `Fsm`。
- LLM 通道：复用 `LlmRouter`（用户确认）。新增公开的 `LlmRouter.generate()`，
  schema 约束解码 + 一次修复重试，调用记入 `llm_calls`。
- 修改范围：源码 + 配置，白名单限制（用户确认）。默认只允许
  `src/agentcal/agents/**.py`、`config/playbooks/**`、`config/products/**`；
  测试文件写在 `tests/test_selfheal_*.py`。`config/agentcal.toml`（含密钥）永不入选。
- 运行方式：默认接入 `serve` 循环（用户确认），但 **Git 提交必须等用户在
  Telegram 选 A/B**。没有配置 LLM 时不动作。

## 数据流

```
tasks(state=failed|blocked_human) + runs.exit_reason + steps.error_class
        │  （只读，按签名归并：同一根因的多 outlet 失败只报告一次）
        ▼
self_heal_runs（新表，去重/冷却/决策状态）
        │
        ├─ LlmRouter.generate(schema) → 结构化补丁
        │    {diagnosis, target_file, find, replace, tests[], suggested_delay_minutes}
        ├─ 静态校验：路径白名单、find 唯一、替换后整文件 ast.parse 通过、
        │            测试文件含 TestCase + test_ 且无危险调用
        ├─ 原子落盘（备份进 artifacts/selfheal/<id>/）
        ├─ 测试：py_compile + 派生既有测试模块 + 新生成测试模块（可注入 TestRunner）
        │
        ├─ 测试失败/校验失败 → 回滚 → state=failed → Telegram 详细报告（「无法修改」）
        └─ 测试通过 → state=ready → Telegram 报告 + 三个按钮：
              A 提交 Git 并在建议时间重跑 → fsm.retry_at → state=scheduled
              B 只提交 Git                          → state=committed
              C 我的指示 → 记录 instruction，重新调用 LLM（可后续直接回复自然语言）
```

「无法修改」后用户直接回复自由文本（或 `/heal <id> <指示>`）同样进入 C 的重做流程，
满足「接受我的下一步指示，比如调整修改方向」。

## 关键不变量

1. 失败签名不含 outlet：8 个兄弟失败归并为 1 次修复。
2. 同一签名在活跃/冷却期内不重复诊断，避免每 tick 刷屏。
3. 补丁未通过测试一律回滚，磁盘上不留半成品。
4. Git 只 `add` 明确列出的文件，不 `push`，不提交密钥文件。
5. 所有依赖（LLM / 测试执行 / Git）都可注入 fake，测试完全离线。

## 2026-11-29 追加：OpenRouter 后端

- 用户确认：自愈 LLM 走 OpenRouter；缺省用 DeepSeek 最新模型；尽量自动选“用户最多”的模型。
- 外部事实来源：
  - Gemini（Chrome 已登录会话）给出 OpenRouter 静态 API 规范：
    `/api/v1/chat/completions`、`Bearer` 认证、推荐 `HTTP-Referer`/`X-Title`、
    `response_format.json_schema` 结构、`/api/v1/models` 字段；其回答在动态信息处被截断，
    且明确说明无法实时联网。
  - 本机直连 `https://openrouter.ai/rankings.md`（实测）给出按周 token 排名，第一名
    `deepseek/deepseek-v4.1-flash-1017`（83.1T tokens/week）。
  - 本机直连 `/api/v1/models`（用现有 key，不打印）确认该模型存在、`created=1792225624`、
    上下文 1,048,576、支持 `response_format`/`structured_outputs`；该接口不含使用量字段。
- 实现：`llm/openrouter.py` 提供与 `LlmRouter.generate()` 同签名的后端；严格 schema 转换
  （全部属性 required + `additionalProperties:false`）、一次修复重试、`llm_calls` 记账；
  排名解析 + 支持参数过滤 + 缓存；失败回落到配置的 DeepSeek 默认模型。
- 实测：真实 key 的一次最小调用返回 `{"answer":"OK"}`，选中模型即
  `deepseek/deepseek-v4.1-flash-1017`。

### 2026-11-29 再追加：选模策略

- 用户要求：改为「用户最多的前三种里挑最便宜的」，并且每 48 小时重新检测并切换。
- 实现：取 `rankings.md` 前 3 名，用 `/api/v1/models` 的 `prompt + completion` 单价
  排序（并列时保留更靠前的排名），只考虑支持结构化输出的模型；内存与磁盘缓存均为
  `model_refresh_hours = 48`，到期后下一次调用自动重新检测并切换，失败则沿用旧模型。
- 实测：当前前 3 名中价格最低的是 `tencent/hy4-flash`
  （prompt 0.000000035 + completion 0.0000001405），代码选中结果与之一致。

## 改动清单

| 文件 | 作用 |
|---|---|
| `migrations/0011_self_heal.sql` | `self_heal_runs` + `tg_selfheal_callbacks` |
| `config.py` | `SelfHealConfig` + `AppConfig.self_heal` + TOML 解析 |
| `llm/router.py` | 新增 `generate()` |
| `fsm.py` | 新增 `retry_at()`（原子地重置尝试并设置重跑时间） |
| `selfheal.py` | 新模块：检测、归并、提示词、校验、落盘/回滚、测试、Git、决策 |
| `notifier.py` | `selfheal_report()` 卡片与按钮 |
| `telegram.py` | `h` 卡片回调、`/heal`、自由文本指示入口 |
| `supervisor.py` / `cli.py` | 接入与命令 |
| `config/agentcal.example.toml` / `README.md` | 文档 |
| `llm/openrouter.py` | OpenRouter 后端：严格 schema、排名自动选模、成本记账 |
| `tests/test_selfheal.py` | 覆盖上述不变量与 A/B/C/失败分支 |
| `tests/test_openrouter.py` | 覆盖 payload、headers、修复重试、选模、缓存与成本 |
