# AgentCal 在线市场营销 Agent 实施计划（审核稿）

- 日期：2026-11-22
- 状态：**仅计划，未改运行代码**；审核通过后再实施
- 范围：AgentCal 平台内新增一个通用营销角色 Agent，按 Calendar 节拍持续营销指定产品
- 首个产品档案：SpotRecall（ChromeExtension）、MCPOrb / Builder（Windows / macOS App）
- 发布边界：媒体发布复用现有 `marketing` 角色 Agent 与 outlets，**不修改发布 Agent**

> 本计划的产品事实来自本机资料（SpotRecall 仓库、MCPOrb 仓库与既有营销文档），
> 没有抓取线上页面。线上站点、商店后台与目录站的实时核对，放到实施阶段按渠道逐个做。

---

## 0. 结论先行

1. **新增角色 Agent：`campaign`（营销策划 Agent）**，与现有 `marketing`（内容生成 + 发布 Agent）分开。
   - `campaign` 负责：产品/ playbook 选择、内容日历、选题与 brief、发布请求、复盘。
   - `marketing` 负责：按 outlet 生成文案、落盘 sealed copy、执行发布；**代码不动**。
2. **Calendar 仍是唯一触发面**：用周期事件触发“周度规划”和“月度复盘”；一次事件产生一次可审计的策划任务。
3. **SQLite 保存营销状态**：campaign、plan、item、publish_request、metrics_snapshot 新表；
   策划产物另存为本地 artifact，便于人工审核与追溯。
4. **与发布 Agent 的协作走控制面桥接**，不是 agent-to-agent 直连：
   `publish_request` → `commands` → `tasks(agent=marketing)` → 现有发布 Agent。
   这样既满足“与媒体发布 Agent 协作”，又不破坏 v4 的“单任务单 Agent、无 handoff”约束。
5. **默认 propose 模式**：策划 Agent 只产出计划与发布请求，人工逐条批准后才进入发布；
   批准后由现有 `marketing` Agent 执行。首期不启用免批准白名单；低风险渠道是否免批准留到 M2 再评估。
   非 outlet 渠道（Product Hunt、目录站、外联等）始终人工执行。
6. **两类产品用两套 playbook 配置**：渠道、节拍、自动化等级、KPI、合规守卫不同；产品档案可扩展到后续产品。

---

## 0.1 审核决定（2026-11-22）

- **命名与边界**：确认 `campaign` 策划 Agent；现有 `marketing` 角色 Agent 就是 AgentCal 的媒体发布 Agent。
- **首期模式**：逐条人工审批；批准后由 Agent 发布。Medium / X / LinkedIn 不设 `manual_publish`。
- **自动发布**：开启 `auto_low_risk`；低风险白名单为 Telegraph / Blogger / Substack / Hashnode 等博客镜像；Medium / X / LinkedIn 仍需逐条批准。
- **协作方式**：`publish_request → commands → tasks(agent=marketing)`；不是共享 JSON 文件；`plan.json` 只是策划 Agent 的输出 artifact，发布 Agent 只从 DB 拿任务。
- **Calendar**：维持现有设计；Calendar 只读触发，Agent 不写营销事件；人工创建周期事件，计划和审批在 DB/Telegram/CLI。
- **产品事实**：SpotRecall CWS/Edge 只读采集已确认；MCPOrb/Builder 公开事实以 MCPOrb.ai 为准，内部仓库用于核对实现。
- **外联**：LinkedIn / Email + X。

---

## 1. 目标与非目标

### 1.1 目标

- 输入一个产品 ID 与营销节拍，Agent 能持续产出：
  - 下一周期的渠道计划；
  - 每篇内容的选题、brief、目标 outlet / 渠道；
  - 需要人工执行的清单（目录提交、商店后台、社区互动、外联）；
  - 发布请求（交给现有发布 Agent）；
  - 周期复盘与下一步调整建议。
- 同一套 Agent 支持两类产品，通过 `product.type → playbook` 选择执行方案。
- 所有外部副作用可审计、可幂等、可人工拦截；发布失败不污染策划状态。
- 不采集 SpotRecall 用户数据，不违反其“无分析/无追踪”的产品承诺。

### 1.2 非目标（本期不做）

- 不做多 Agent 直接 handoff、不做 Agent 间对话协议。
- 不改 `src/agentcal/agents/marketing.py` 与 `src/agentcal/agents/outlets/*`。
- 不做验证码绕过、不伪造评论/投票、不做群发垃圾邮件。
- 不做付费广告自动投放；付费渠道只留人工开关与预算字段。
- 不做 Web UI；交互仍走 Calendar + Telegram + CLI。
- 不把 Product Hunt / Hacker News / Reddit 等强社区规则渠道自动化到“直接发”。

---

## 2. 现状与约束

### 2.1 现有能力（代码事实）

- 任务链：`Calendar → poller → commands → Scheduler → tasks → Executor → agent`。
- 现有 `MarketingAgent`：一个任务只投一个 outlet；先生成并封存 `artifacts/copy/<task>-<outlet>.json`，再发布；
  重试复用 sealed copy，不会重复改写。
- Calendar 事件支持周期实例；`idem_key = cal:<event_id>:<updated>`，同一实例不会重复建任务。
- `Scheduler` 对 `agent=marketing` 按 outlets 扇出；一个 outlet 一个任务。
- `Executor` 只对 `agent=marketing` 且 outlet 需要浏览器时申请 Chrome profile 锁。
- 每 Agent / 每 outlet 有独立域名白名单；浏览器动作受 policy gate 与 rate gate 约束。
- 所有外部副作用前写 `publish_intent`；未知副作用会把任务转入 `blocked_human`。
- 测试为 stdlib `unittest`，离线运行；当前 343 个测试。

### 2.2 架构约束

- v4 明确：**一个 Task 由一个 Agent 执行，Agent 之间不协作**；handoff 只在 M4 草案。
- SQLite 是任务状态唯一真相源；Calendar 只做输入与投影，不能反向驱动状态。
- Calendar description 不能放 URL、账号、token、payload；只能放 `payload_ref` + 签名摘要。
- 发布平台是 outlet 工具，不是 Agent；新增渠道不能注册成“平台 Agent”。

### 2.3 产品事实与渠道现状

**SpotRecall（ChromeExtension）**

- 产品：本地优先的页面召回 + 标签自动关闭；BM25 + 端侧语义搜索；中/英/日；AGPL-3.0；无账号、无云同步、无分析。
- 商店：Chrome Web Store 1.5.5；Edge Add-ons 同包；官网 `spotrecall.com` 已上线。
- 现有营销资产：
  - 约 28 个目录/launch 站已上线或已排期（TinyLaunch、Try Launch、Product Watch、ShipYard、VibeRank 等）；
  - Medium 系列与 AI-pair 系列已发布/已排期；
  - dev.to / Hashnode（canonical 已核实）/ Substack / Telegraph / Blogger / note 已打通；
  - X / Bluesky / LinkedIn 已登录。
- 主要缺口：CWS 商店页转化、可回链目录、长尾 SEO 页面、创作者/社区触达、评论与留存运营、日本市场持续内容。
- 隐私约束：产品没有 analytics；**不能为了营销埋点**。留存与安装数据只看商店后台/官网 UTM/公开指标。

**MCPOrb / Builder（Windows / macOS App）**

- 产品：把文档、手册、专家知识打包成单文件、可本地运行、可检查的 MCP Orb；面向 B2B 软件、咨询、培训、内部 AI 团队。
- 站点：`MCPOrb.ai`；商店/许可：`mcporb.store`；Builder 为桌面 App，年度订阅 + 离线 license token。
- 现有营销资产：landing page copy、GEO 建议、design partner 候选表模板与邀请话术、demo video script、访谈脚本、营销日志。
- 主要缺口：网站转化路径、MCP 生态/市场目录、教程与案例、design partner 外联节奏、演示视频与 webinar、合作伙伴。
- 合规约束：外联必须人工审阅；不做群发；不伪造 benchmark；价格、许可、安全声明必须与产品事实一致。

---

## 3. 总体架构

```
Calendar 周度规划事件 / 月度复盘事件
        │
        ▼
  poller → commands → Scheduler → tasks(agent=campaign)
                                        │
                                        ▼
                              Executor → CampaignAgent
                                        │
                          plan artifact（JSON + Markdown）
                                        │
                                        ▼
                       CampaignService（控制面，不在 Agent 里）
                    ┌───────────────┼────────────────┐
                    ▼               ▼                ▼
             campaign_items   publish_requests   metrics_snapshots
                    │               │
                    │      人工批准 / 自动白名单
                    │               ▼
                    │        Dispatcher → commands
                    │               ▼
                    │      tasks(agent=marketing, outlet=…)
                    │               ▼
                    │      现有发布 Agent + outlet
                    │               ▼
                    └────────── 结果 URL / 失败原因
                                    │
                                    ▼
                         复盘事件 → 下一周期计划
```

### 3.1 角色边界

| 组件 | 职责 | 明确不做 |
|---|---|---|
| `campaign` Agent | 选渠道、排内容日历、写 brief、生成计划/复盘 artifact | 不直接发布、不调用 `marketing`、不写 task/run 状态 |
| `CampaignService` | 摄取 plan artifact、落 campaign 表、执行频率/预算守卫、创建发布 command、同步发布结果 | 不生成文案、不做浏览器动作 |
| 现有 `marketing` Agent | 按 outlet 生成并发布文案 | 不改代码；不理解 campaign |
| outlets | X / Medium / LinkedIn / Telegraph / … 的发布工具 | 不注册为 Agent |
| Telegram | 计划摘要、发布请求批准、异常人工介入 | 不做业务判定 |
| Calendar | 触发规划/复盘；展示摘要 | 不保存状态 |

### 3.2 为什么不让两个 Agent 直接协作

- v4 的 handoff 协议尚未实现；直接调用会绕过 task/run、lease、policy、幂等与人工审批。
- 用 `publish_requests → commands → tasks` 桥接后：
  - 发布仍然是一个正常的 `marketing` 任务；
  - 重试、backoff、`publish_intent`、域名策略、Telegram 审批全部复用；
  - 策划与发布解耦，发布失败只回写 request 状态，不影响 campaign 计划。

---

## 4. 数据与配置契约

### 4.1 产品档案 `config/products/<id>.toml`

产品档案只放非敏感事实；URL 只存本机配置，不进 Calendar description。

```toml
# config/products/spotrecall.toml
id = "spotrecall"
type = "chrome_extension"
name = "SpotRecall"
website = "https://spotrecall.com/"
store_url = "https://chromewebstore.google.com/detail/spotrecall-auto-tab-close/lfdjmifmmmimonedmclkpckjebmcabcg"
edge_url = "https://microsoftedge.microsoft.com/addons/detail/hfeblljpbjjebgdedbiemhfbicoelmlf"
repo = "https://github.com/dqj1998/SpotRecall"
playbook = "chrome_extension"
languages = ["en", "ja", "zh"]
positioning = "Local-first recall for pages you saw; close tabs without losing anything. AI runs on device."
icp = ["knowledge workers", "tab hoarders", "privacy-conscious users", "bilingual users"]
differentiators = [
  "keyword + on-device semantic recall",
  "cross-lingual search",
  "safe auto tab close with 48h reopen",
  "no account, no cloud, no analytics",
]
assets_dir = "artifacts/marketing/spotrecall"
claims_file = "config/products/spotrecall.claims.md"
utm = { source = "utm_source", medium = "utm_medium", campaign = "utm_campaign" }
approval = "propose"
```

```toml
# config/products/mcporb.toml
id = "mcporb"
type = "desktop_app"
name = "MCPOrb / Builder"
website = "https://MCPOrb.ai"
store_url = "https://mcporb.store"
repo = ""  # 待确认仓库地址
playbook = "desktop_app"
platforms = ["macOS", "Windows", "Linux"]
languages = ["en"]
positioning = "The PDF for AI-native knowledge delivery: package docs into a portable, local MCP Orb."
icp = ["B2B software teams", "DevRel", "consulting firms", "training teams", "internal AI platform teams"]
differentiators = [
  "single-file portable Orb",
  "runs locally, no cloud upload",
  "inspectable local Web UI",
  "standard search_knowledge MCP tool",
]
assets_dir = "artifacts/marketing/mcporb"
claims_file = "config/products/mcporb.claims.md"
approval = "propose"
```

> `*.claims.md` 是“可用事实清单”：产品规格、价格、平台支持、隐私/安全声明。
> 策划 Agent 与 brief 只能引用清单内事实；数字、价格、URL 由 linter 校验。

**事实源优先级（2026-11-22 审核确认）**

- **SpotRecall**：CWS/Edge 后台允许本机只读采集；功能与隐私声明以产品仓库 `README.md` / `PRIVACY.md` 为准，商店文案以 CWS/Edge listing 为准。
- **MCPOrb / Builder**：公开事实（价格、许可周期、当前是否可下载、平台支持）以 **MCPOrb.ai** 为准；内部仓库只用于核对实现和发布物。
- 两者冲突时，先暂停相关文案，修官网或修产品；不能两套说法同时存在。
- 每条 claim 带 `source` 与 `checked_at`；超过 30 天重新核对。产品档案增加 `facts_source` 字段：
  - SpotRecall：`repo + CWS/Edge listing`
  - MCPOrb / Builder：`https://MCPOrb.ai`

### 4.2 产品类型 playbook `config/playbooks/<type>.toml`

Playbook 决定“这类产品应该打哪些渠道、什么节拍、哪些能自动发”。

```toml
# config/playbooks/chrome_extension.toml
id = "chrome_extension"
version = 1

[[channel]]
id = "cws_aso"
stage = "foundation"
automation = "assist"          # auto | assist | manual | future
cadence = "per_release"
kpi = ["store_impressions", "store_installs", "rating_count"]
notes = "Listing copy, screenshots, promo tiles, What's New paragraph; dashboard edits are human/browser-gated."

[[channel]]
id = "directories"
stage = "launch"
automation = "assist"
cadence = "3/week"
kpi = ["dofollow_links", "referral_sessions"]
notes = "Free tiers only; one submission per directory; captcha -> human."

[[channel]]
id = "longform"
stage = "content"
automation = "auto"
outlet = "medium"
cadence = "1/week"
kpi = ["reads", "canonical_links"]
notes = "Medium is canonical; mirrors carry the Medium URL."

[[channel]]
id = "mirrors"
stage = "content"
automation = "auto"
outlets = ["devto", "hashnode", "telegraph", "blogger", "substack", "note"]
cadence = "2/week"
kpi = ["mirror_reads", "canonical_correct"]
notes = "Canonical points to Medium; note.com is Japanese."

[[channel]]
id = "social"
stage = "social"
automation = "auto"
outlets = ["x", "bluesky", "linkedin"]
cadence = "6/week"
kpi = ["clicks", "installs"]
notes = "Thread copy from the same long-form; no duplicate cross-post within 24h."

[[channel]]
id = "community"
stage = "community"
automation = "assist"
cadence = "5 pitches/month"
kpi = ["replies", "features"]
notes = "Creator/newsletter pitches are drafted; sending stays human."

[[channel]]
id = "retention"
stage = "retention"
automation = "assist"
cadence = "weekly"
kpi = ["rating_count", "uninstall_rate"]
notes = "Review prompt experiment, release notes, onboarding copy; no telemetry added."
```

```toml
# config/playbooks/desktop_app.toml
id = "desktop_app"
version = 1

[[channel]]
id = "website"
stage = "foundation"
automation = "assist"
cadence = "monthly_review"
kpi = ["visit_to_download", "activation_rate"]
notes = "Landing page, pricing, docs, license activation, download page, trust/security."

[[channel]]
id = "geo"
stage = "foundation"
automation = "auto"
outlet = "blogger"            # or the product's own blog outlet
cadence = "monthly"
kpi = ["ai_citations", "branded_search"]
notes = "JSON-LD, FAQ, llms.txt, comparison pages; exact terminology alignment."

[[channel]]
id = "mcp_ecosystem"
stage = "launch"
automation = "assist"
cadence = "2/week for 4 weeks"
kpi = ["listing_views", "referrals"]
notes = "MCP directories, marketplace listings, client community showcases; rules checked per site."

[[channel]]
id = "longform"
stage = "content"
automation = "auto"
outlet = "medium"
cadence = "2/month"
kpi = ["reads", "demo_requests"]
notes = "Technical essays and case studies; canonical to the product blog when possible."

[[channel]]
id = "tutorials"
stage = "content"
automation = "assist"
cadence = "1/week"
kpi = ["activation_rate", "support_tickets"]
notes = "Quickstart, build-an-Orb, run in Claude/Cursor/VS Code, license activation."

[[channel]]
id = "social"
stage = "social"
automation = "auto"
outlets = ["x", "bluesky", "linkedin"]
cadence = "4/week"
kpi = ["engagement", "signups"]
notes = "Founder voice; technical, no hype."

[[channel]]
id = "design_partners"
stage = "launch"
automation = "assist"
cadence = "5 invites/week"
kpi = ["replies", "interviews", "design_partners"]
notes = "Personalized outreach only; human sends every message; track consent."

[[channel]]
id = "partnerships"
stage = "growth"
automation = "assist"
cadence = "5/month"
kpi = ["partner_conversations", "co_marketing"]
notes = "MCP clients, consultancies, documentation vendors; no logo use without permission."

[[channel]]
id = "demos"
stage = "content"
automation = "assist"
cadence = "1/month"
kpi = ["attendance", "trials"]
notes = "60–90s demo, 10-min walkthrough, monthly webinar."
```

### 4.3 数据库迁移 `0005_campaign.sql`

```sql
CREATE TABLE IF NOT EXISTS campaigns (
  id            TEXT PRIMARY KEY,              -- cmp_<ulid>
  product_id    TEXT NOT NULL,
  playbook      TEXT NOT NULL,
  stage         TEXT NOT NULL,                 -- foundation|launch|content|social|growth|retention
  status        TEXT NOT NULL,                 -- active|paused|completed
  approval_mode TEXT NOT NULL,                 -- propose|auto_low_risk
  daily_cap     INTEGER NOT NULL DEFAULT 2,
  weekly_cap    INTEGER NOT NULL DEFAULT 8,
  config_json   TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_plans (
  id            TEXT PRIMARY KEY,              -- pln_<ulid>
  campaign_id   TEXT NOT NULL REFERENCES campaigns(id),
  task_id       TEXT NOT NULL UNIQUE,          -- 策划任务，保证 plan 只摄取一次
  artifact_path TEXT NOT NULL,
  horizon_start TEXT NOT NULL,
  horizon_end   TEXT NOT NULL,
  state         TEXT NOT NULL,                 -- ingested|superseded|failed
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS campaign_items (
  id            TEXT PRIMARY KEY,              -- itm_<ulid>
  campaign_id   TEXT NOT NULL REFERENCES campaigns(id),
  plan_id       TEXT NOT NULL REFERENCES campaign_plans(id),
  item_key      TEXT NOT NULL,                 -- 计划内稳定键
  channel       TEXT NOT NULL,
  stage         TEXT NOT NULL,
  kind          TEXT NOT NULL,                 -- publish|assist|manual|metric
  title         TEXT NOT NULL,
  brief         TEXT NOT NULL,
  due_at        TEXT NOT NULL,
  priority      INTEGER NOT NULL DEFAULT 3,
  state         TEXT NOT NULL,                 -- planned|approved|dispatched|published|failed|skipped
  metadata_json TEXT NOT NULL DEFAULT '{}',
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE(campaign_id, item_key)
);

CREATE TABLE IF NOT EXISTS publish_requests (
  id                TEXT PRIMARY KEY,          -- req_<ulid>
  campaign_id       TEXT NOT NULL REFERENCES campaigns(id),
  item_id           TEXT NOT NULL REFERENCES campaign_items(id),
  product_id        TEXT NOT NULL,
  outlet            TEXT NOT NULL,
  language          TEXT NOT NULL DEFAULT 'en',
  title             TEXT NOT NULL,
  brief             TEXT NOT NULL,
  content_hash      TEXT NOT NULL,
  canonical_url     TEXT,
  canonical_from    TEXT,                      -- 依赖的 request id，取其 result_url
  depends_on        TEXT,                      -- 依赖的 request id
  source_refs_json  TEXT NOT NULL DEFAULT '[]',
  local_media_json  TEXT NOT NULL DEFAULT '[]',
  source_as_copy    INTEGER NOT NULL DEFAULT 0,
  due_at            TEXT NOT NULL,
  state             TEXT NOT NULL,             -- proposed|approved|rejected|dispatched|published|failed|canceled
  approved_by       TEXT,
  approved_at       TEXT,
  dispatch_task_id  TEXT,
  result_url        TEXT,
  error             TEXT,
  created_at        TEXT NOT NULL,
  updated_at        TEXT NOT NULL,
  UNIQUE(item_id, outlet)
);

CREATE TABLE IF NOT EXISTS metrics_snapshots (
  id            TEXT PRIMARY KEY,
  product_id    TEXT NOT NULL,
  channel       TEXT NOT NULL,
  captured_at   TEXT NOT NULL,
  source        TEXT NOT NULL,                 -- manual|cws|store|search_console|site
  metrics_json  TEXT NOT NULL,
  artifact_path TEXT,
  created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_campaign_items_due ON campaign_items(state, due_at);
CREATE INDEX IF NOT EXISTS ix_publish_requests_due ON publish_requests(state, due_at);
-- 去重由 dispatcher 在冷却窗口内检查；不建永久唯一索引，避免一年后无法复用同一主题。
CREATE INDEX IF NOT EXISTS ix_publish_requests_hash
  ON publish_requests(product_id, outlet, content_hash);
```

### 4.4 计划 artifact `artifacts/campaign/<task_id>/plan.json`

```json
{
  "schema_version": 1,
  "campaign_id": "cmp_...",
  "product_id": "spotrecall",
  "playbook": "chrome_extension",
  "horizon": {"start": "2026-11-24T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
  "summary": "本周以 Medium 长文 + 两个镜像 + 3 条 X 为主，补 5 个目录站。",
  "items": [
    {
      "key": "2026-11-25-medium-privacy-recall",
      "channel": "longform",
      "stage": "content",
      "kind": "publish",
      "title": "Why local recall beats cloud history search",
      "brief": "面向隐私敏感用户，讲本地索引、跨语言召回与可验证性。",
      "due_at": "2026-11-25T02:00:00Z",
      "priority": 1,
      "publish": [
        {
          "outlet": "medium",
          "language": "en",
          "source_refs": ["docs/plans/..."],
          "media_refs": [],
          "canonical_from": null
        }
      ]
    },
    {
      "key": "2026-11-26-directory-batch-a",
      "channel": "directories",
      "stage": "launch",
      "kind": "assist",
      "title": "Submit to 5 free directories",
      "brief": "按 directory-submissions 状态表挑 5 个未提交的 dofollow 站，使用统一 tagline。",
      "due_at": "2026-11-26T02:00:00Z",
      "priority": 2,
      "checklist": ["..."],
      "links": ["..."]
    }
  ],
  "metrics_to_watch": ["store_installs", "medium_reads", "referral_sessions"],
  "assumptions": ["CWS dashboard 由人工只读核对"],
  "warnings": [],
  "usage": {
    "model": "planner-model",
    "prompt_tokens": 0,
    "completion_tokens": 0,
    "latency_ms": 0
  }
}
```

计划 artifact 同时写一份 `plan.md`，供人工在本地直接读；JSON 是机器消费的真相。

`publish` 是数组：一个 item 可以带多个 outlet（例如同一篇长文的 Medium 首发 + 镜像），
每个 outlet 摄取为一条 `publish_requests`；普通 assist/manual item 省略该字段或给空数组。

### 4.5 发布请求生命周期

```
proposed ──approve──> approved ──dispatch──> dispatched ──success──> published
    │                     │                       │
    ├──reject──> rejected  └──cap/dup──> canceled   └──terminal fail──> failed
    └──dependency fail──> canceled
```

- campaign 由 `CampaignService` 在首次规划时按 `product_id` 创建；一个产品默认一个 `active` campaign，可用 CLI 另建（如 launch / evergreen）。
- 请求由 plan 摄取时创建，`state=proposed`。
- `approval_mode=auto_low_risk` 且 outlet 在 `auto_outlets` 白名单内，才允许跳过人工批准。
- 每次 dispatch 前检查：日/周上限、outlet 冷却、`content_hash` 去重、依赖状态、域名策略。
- 发布任务失败按现有 FSM 重试；终态失败只把 request 标 failed，不重跑计划。

### 4.6 需要新增的 intent 透传字段

现有 `Scheduler` 只把固定字段写进 task intent；为了让发布请求把信息交给现有发布 Agent，需要白名单透传（不改发布 Agent 代码）：

| 字段 | 用途 | 消费方 |
|---|---|---|
| `canonical_url` | dev.to 等镜像的 canonical | 现有 devto outlet（已支持 `intent["canonical_url"]`） |
| `local_media` | campaign 生成/引用的本地图片、视频 | Executor 校验后放入 `media` |
| `source_as_copy` | 已是成稿的 Markdown 直接发布 | 现有 MarketingAgent（已支持） |
| `campaign_request_id` | 追溯 request ↔ task | CampaignService / 审计 |

`local_media` 规则：只允许 `artifacts/marketing/<product>/media/` 下的路径；拒绝绝对路径、`..`、符号链接；
大小与 MIME 复用现有 attachment 限制（图片 20MB、视频 100MB、最多 8 个）。

### 4.7 新增产品是否需要改代码

不需要。产品身份是数据，不是代码：

- 产品档案：`config/products/<id>.toml`，`id` 需匹配 `^[a-z0-9][a-z0-9_-]*$`。
- 渠道 playbook：`config/playbooks/<type>.toml`，由 `product.playbook` 或 `product.type` 选择。
- 触发：Calendar 信封里写 `"campaign": "<id>"`，或 CLI 建一条 `agent=campaign` 的任务。

新增一个产品只需：加一个产品 TOML（可选 claims 文件）→ 用现有 playbook，或为新产品类型加一个 playbook TOML → 建一个周期事件。代码零改动。

只有三种情况需要改代码：

1. **新发布渠道**：outlet 是代码注册表（`agents/outlets/CODE_OUTLETS`），每个渠道有自己的自动化；新增渠道要写 outlet 实现。
2. **新渠道执行类型**：M3 的 directory / store / outreach / community 执行器，按渠道类型写一次，所有产品共用。
3. **新规划语义**：playbook 表达不了的新节拍/新规则，才改 `build_plan`。

目录站清单本身是数据：`directory_sites` 从现有清单导入，加站点是插行，不是改代码。

---

## 5. Calendar 使用方式

### 5.1 事件模板

这两个事件由人工创建一次（或由我提供模板/CLI 创建），不是 Agent 每周自动往 Google Calendar 写事件。Agent 只读触发事件，计划写本地 DB/artifact。

**周度规划（周期事件，建议每周一 08:00 JST）**

```
标题：ac: [campaign] SpotRecall weekly plan
描述 A 区（人类可读）：
  为 SpotRecall 规划本周营销：优先 content + social，补 3 个目录站。
  预算 0；模式 propose；最多 6 个 item。

描述 PARAMS 区：<HMAC 信封>
  {"agent":"campaign","campaign":"spotrecall","beat":"plan",
   "horizon_days":7,"mode":"propose","max_items":6}
```

**月度复盘（周期事件，建议每月 1 日 08:00 JST）**

```
标题：ac: [campaign] SpotRecall monthly review
PARAMS: {"agent":"campaign","campaign":"spotrecall","beat":"review","window_days":30}
```

**临时发布（沿用现有能力）**

```
标题：ac: 发布 SpotRecall 1.6 更新说明
描述：把附件 Markdown 发到 Medium，封面用附件图，再镜像到 dev.to / Hashnode。
PARAMS: {"agent":"marketing","outlets":["medium","devto","hashnode"],"language":"en"}
```

### 5.2 规则

- 事件标题带 `ac` 标记；`campaign` 相关事件同样走 HMAC 信封与 owner 校验。
- Calendar description 只放产品 ID、campaign ID、beat、horizon、mode、max_items；**不放 URL、账号、token、正文**。
- 正文与素材放本机 artifact / Drive 附件；Calendar 只引用 `payload_ref`。
- 周期事件每个实例独立建任务；同一实例重复投递由 `idem_key` 去重。
- 事件开始时间在过去的“改期重跑”沿用 `skip_past_reruns`，避免历史事件突然扫射。
- 计划摘要不写回 Calendar 的 intake 事件；需要提醒时复用现有 `[Agent]` notice（poller 跳过），或直接发 Telegram。

### 5.3 计划与审批交互（逐条人工）

首期采用 `auto_low_risk` 模式：Telegraph / Blogger / Substack / Hashnode 等低风险博客镜像可免批准；Medium / X / LinkedIn 仍逐条人工审批。策划 Agent 只产出 `publish_requests`，不直接发布。低风险白名单内的请求直接进入 `approved`，在摘要里列出“已自动批准”；非白名单请求逐条审批。

1. 规划任务成功后，`CampaignService` 在 Telegram 发一条摘要：
   - 本周 item 数、publish request 数、需要人工的渠道、预计成本；
   - inline 按钮：`逐条查看` / `跳过本周`。
   - 首期不提供“全部批准”，避免一条误触把多个渠道一起发出去。
2. 逐条查看时，每个 request 一张卡片，至少包含：
   - 短 ID（`req_` 后 8 位）、outlet、语言、标题、due_at、brief 摘要；
   - 依赖关系（如“等待 Medium URL”）、内容 hash 前 8 位；
   - inline 按钮：`批准` / `拒绝` / `延后 1 天`。
3. 回调数据用短 ID，满足 Telegram callback 64 字节限制；批准是幂等的，重复点击不会重复 dispatch。
4. 人工也可以走 CLI：
   - `agentcal campaign list`
   - `agentcal campaign show <campaign_id>`
   - `agentcal campaign plan <campaign_id> --dry-run`
   - `agentcal campaign approve <request_id>`
   - `agentcal campaign reject <request_id>`
   - `agentcal campaign defer <request_id> --days 1`
   - `agentcal campaign pause <campaign_id>` / `resume`
5. 审批记录写入 `publish_requests.state/decided_by/decided_at`，并保留 `campaign_events` 审计行；Telegram 只做入口，DB 是审批真相。

> 这里有两层审批，不要混淆：
> - **campaign 请求审批**：`proposed → approved/rejected`，决定“这条营销请求要不要发”。
> - **现有任务审批**：发布任务遇到 `new_domain`、登录失效等 `human_required` 时，走现有 `approvals` 表与 `/approve <task_id>`，决定“这个被卡住的任务要不要继续”。
> 两者都走 Telegram，但表、状态和语义不同。

### 5.4 谁生成 Calendar 事件 / 人工如何调整

- **默认：Agent 不往 Google Calendar 写营销事件。** Calendar 只作为触发器：你创建一次周度/月度周期事件，poller 每个实例生成一条 `campaign` 任务。
- 营销计划本身存在本地 `campaign_plans` / `campaign_items` / `publish_requests` 和 `plan.json` / `plan.md`，不写回 Calendar。这样 Calendar 不会变成第二套状态源，也不会出现“事件被拖动后计划错位”。
- 人工调整有三个入口：
  1. **调整触发节拍**：直接改周期事件的时间、`mode`、`horizon_days`、`max_items` 或 A 区说明。poller 按 `event.updated` 收新命令；只改时间时，`Scheduler` 的内容键比较会跳过重复规划。
  2. **调整计划内容**：Telegram 逐条批准/拒绝/延后；或用 CLI 改 `due_at`、`outlet`（首期只开放这两个字段；改 brief 走重新规划）。
  3. **暂停/取消**：`agentcal campaign pause <campaign_id>` 立即停止后续 dispatch；已批准但未 dispatch 的请求可逐条 reject。取消 Calendar 周期事件只停止未来触发，不自动撤销已批准请求。
- **人工改过的请求不覆盖**：`CampaignService` 给人工改过/批准过的请求打 `manual_override` 标记；同一 horizon 的重新规划只追加新请求，不覆盖已批准、已改、已发布的请求。
- **可选（首期不做）**：把 `campaign_items` 投影成 Calendar 事件（每个 item 一个事件，`source=campaign`）。这需要处理写回、编辑冲突、取消传播和重复实例，建议等 M2 稳定后再评估。

---

## 6. 两类产品的营销执行方案

### 6.1 ChromeExtension playbook

**获客逻辑**：商店搜索/推荐 → 目录与 launch 站外链 → 长文/SEO/GEO 建立“隐私 + 召回”心智 → 社交放大 → 创作者/社区背书 → 商店评论与留存。

| 阶段 | 渠道 | 自动化 | 节拍 | 关键动作 | KPI |
|---|---|---|---|---|---|
| foundation | CWS / Edge ASO | assist | 每次发版 | 标题/短描述/长描述本地化、5 张截图、promo tile、What's New、权限与隐私披露 | 曝光→安装转化、评分 |
| foundation | 官网 / SEO / GEO | auto + assist | 2 页/月 | 用例页、对比页、FAQ、llms.txt、UTM | 自然点击、安装点击 |
| launch | 目录 / launch 站 | assist | 3/周 ×4 周，后 1/周 | 免费档优先；dofollow 优先；一站一次；验证码交人 | dofollow 数、referral |
| launch | Product Hunt / HN | manual | 一次性 | 由本人发布；素材、首评、FAQ 提前准备 | 首日流量、安装 |
| content | Medium 长文 | auto | 1/周 | 隐私、召回、跨语言、标签管理、工程复盘 | 阅读、回链 |
| content | 镜像 | auto | 2/周 | dev.to / Hashnode canonical；Substack / Telegraph / Blogger 回指；note 日文 | canonical 正确率、阅读 |
| social | X / Bluesky / LinkedIn | auto | 6/周 | 长文拆 thread；CWS + 官网 UTM；不重复刷屏 | 点击、安装 |
| community | 创作者 / newsletter / Reddit | assist | 5/月 | 个性化 pitch；Reddit 只做有帮助的回答，不发广告 | 回复、收录 |
| retention | 评论 / 发版 / onboarding | assist | 每周 | 评论回复、发版说明、首次使用引导 A/B | 评分数量、卸载率 |

**ChromeExtension 专属守卫**

- 不添加任何 analytics/telemetry；不得用“安装后回传”做归因。
- 隐私声明必须与 `PRIVACY.md` 逐条一致；“不读取跨域 iframe”“密码/信用卡字段不采集”等不能夸张。
- 商店截图必须来自真实 UI；不能用 mock 冒充真实数据。
- 目录站只用免费档；需要回链/徽章的站，先有官网徽章位再提交。
- 评论不能利诱、不能小号；Product Hunt / HN / Reddit 的自我推广规则优先于增长目标。

### 6.2 Desktop App playbook

**获客逻辑**：开发者内容/教程建立“AI-native 知识交付”认知 → MCP 生态与市场目录 → design partner 外联拿到真实用例 → 案例与 demo 促进试用 → 许可转化 → 合作伙伴放大。

| 阶段 | 渠道 | 自动化 | 节拍 | 关键动作 | KPI |
|---|---|---|---|---|---|
| foundation | 官网转化 | assist | 每月复盘 | Hero/价值主张/演示/ICP/信任/表单；pricing、docs、download、license 激活 | 访问→下载、激活率 |
| foundation | GEO / AI 搜索 | auto | 每月 | JSON-LD、FAQ、llms.txt、术语对齐、对比页 | AI 引用、品牌搜索 |
| launch | MCP 生态 / 市场 | assist | 2/周 ×4 周 | MCP 目录、marketplace、客户端社区展示；逐站核规则 | listing 浏览、referral |
| launch | Design partner 外联 | assist | 5/周 | 20 候选 → 10 访谈 → 3 伙伴；个性化消息；本人发送 | 回复、访谈、伙伴 |
| content | 长文 / 案例 | auto | 2/月 | “PDF for AI-native knowledge”、Harness Engineering、local RAG vs Orb、案例 | 阅读、demo 请求 |
| content | 教程 / 文档 | assist | 1/周 | 从 PDF 构建 Orb、在 Claude/Cursor/VS Code 运行、许可激活、故障排查 | 激活率、支持量 |
| social | X / Bluesky / LinkedIn | auto | 4/周 | 创始人技术口吻；演示片段；不吹“数学确定” | 互动、注册 |
| growth | 合作伙伴 | assist | 5/月 | MCP 客户端、咨询、文档工具、知识管理；联合内容 | 合作对话、co-marketing |
| content | Demo / webinar | assist | 1/月 | 60–90s demo、10 分钟 walkthrough、月度 webinar | 到场、试用 |

**Desktop App 专属守卫**

- 外联只针对公开职业信息；每封邮件人工审阅；提供退订；遵守 GDPR / CAN-SPAM。
- 不群发、不买名单、不冒充客户。
- 价格、许可周期、平台支持、加密/本地执行等声明必须来自 `claims.md`。
- 不使用未授权的客户 logo、benchmark 或“生产环境验证”措辞。
- Product Hunt / HN 仍由本人发布。

### 6.3 两类产品共用规则

- 一个内容主题只在一个 canonical 源发布；镜像必须带 canonical 或文末回指。
- 同一渠道 24 小时内不重复同主题；同一 request 不重复投递。
- 所有对外链接带 UTM；目录站主链接优先官网，商店专用字段才用商店链接。
- Agent 生成的 copy 必须过 `claims` linter：禁止未登记的数字、价格、URL、绝对化用语。
- 任何验证码、二次验证、支付、账号创建都交回本人；Agent 不绕过。

---

## 7. SpotRecall 90 天执行日历

> 起始周按审核通过后的下一个周一开始；目标值在第一周基线后校准，不在计划里编造安装数。

| 周 | 内容 | 渠道动作 | 人工事项 |
|---|---|---|---|
| W1 | 基线 + ASO 审计 | 拉 CWS/Edge/官网/UTM 基线；发 1 篇 Medium + 1 镜像；3 条 X | CWS 后台只读核对；确认隐私声明与截图 |
| W2 | 隐私/召回主题 | 发 1 篇长文 + 2 镜像；5 个目录站；3 条 X + 1 LinkedIn | 目录验证码；Product Hunt 素材准备 |
| W3 | 跨语言搜索主题 | 1 篇长文 + 2 镜像；1 个 SEO 对比页；5 个目录站；1 篇 note 日文 | 日本文案复核；创作者名单 |
| W4 | 首次 launch 波 | Product Hunt / HN 由本人发；2 篇长文；2 镜像；复盘 W1–W4 | 本人发布与首评；评论回复 |
| W5 | 标签管理主题 | 1 篇长文 + 2 镜像；1 个用例页；3 条 X + 1 Bluesky | 5 个创作者 pitch |
| W6 | 工程复盘主题 | 1 篇长文 + 2 镜像；5 个目录站；2 条 LinkedIn | 目录验证码；Reddit 帮助帖 |
| W7 | 隐私对比主题 | 1 篇长文 + 2 镜像；1 个对比页；3 条 X | 评论回复；评分提示实验 |
| W8 | 月度复盘 | 汇总 CWS/官网/目录数据；调整下月渠道权重 | 决定是否加码某渠道 |
| W9 | 用户故事 / 案例 | 1 篇案例 + 2 镜像；1 个用例页；3 条 X + 1 Bluesky | 用户授权；创作者跟进 |
| W10 | 更新说明 | 发版说明 + 1 篇长文 + 2 镜像；5 个目录站 | CWS What's New 更新 |
| W11 | 日本市场 | 1 篇 note 长文 + 1 篇英文镜像；2 条日文社交 | 日本社区/创作者触达 |
| W12 | 季度复盘 | 渠道 ROI、canonical 健康度、评论与留存；下季度计划 | 审核下一季度 playbook |

**本季度目标（基线后校准）**

- 4 篇 Medium 长文 + 8 个镜像 + 2 篇 note 日文；
- 24 条社交内容（X / Bluesky / LinkedIn）；
- 12 个新目录提交，至少 5 个 dofollow；
- 2 个 SEO 用例/对比页；1 次 Product Hunt/HN launch；
- 5 个创作者/ newsletter pitch；20 条新评论（真实用户）。
- 不新增任何用户追踪代码。

---

## 8. MCPOrb / Builder 90 天执行日历

| 周 | 内容 | 渠道动作 | 人工事项 |
|---|---|---|---|
| W1 | 转化基线 | 官网 CTA/表单/下载/激活路径审计；JSON-LD/llms.txt 检查；1 篇长文 | 确认 pricing/license 事实；修落地页 |
| W2 | Design partner 启动 | 20 人候选表；5 封个性化邀请；2 个 MCP 目录提交 | 本人发送每封外联 |
| W3 | 教程 + demo | 1 篇教程（PDF→Orb）；60–90s demo 录制；5 封邀请 | demo 审片；社区规则核对 |
| W4 | 首批访谈 | 3 场 Orb Fit Assessment；1 篇长文；2 个市场目录 | 访谈记录与授权 |
| W5 | 案例雏形 | 1 篇案例/访谈总结；5 封邀请；2 条 LinkedIn | 客户素材授权 |
| W6 | MCP 生态 | 2 个目录/社区展示；1 篇教程；1 条 X thread | 社区互动（非广告） |
| W7 | 合作伙伴 | 5 个合作对话；1 篇对比页（local RAG vs Orb） | 合作条款/logo 授权 |
| W8 | 月度复盘 | 访问→下载→激活→付费；外联漏斗；调整 | 决定是否加码某渠道 |
| W9 | 第二次内容波 | 1 篇长文 + 1 篇教程；2 个目录；5 封邀请 | 外联跟进 |
| W10 | Webinar | 1 场 30 分钟 demo + Q&A；1 篇回顾 | 主持与答疑 |
| W11 | 案例发布 | 1 篇 design partner 案例；2 条社交；1 个市场 listing | 客户最终授权 |
| W12 | 季度复盘 | 3 个 design partner 转化；渠道 ROI；下季度计划 | 审核下一季度 playbook |

**本季度目标（基线后校准）**

- 网站：完成一轮转化审计与修复；上线 pricing / license / download / docs 的关键路径；
- 20 个 design partner 候选 → 10 场访谈 → 3 个 design partner；
- 5 个 MCP 生态/市场 listing；4 篇长文/案例；4 篇教程；
- 2 个 demo 视频；1 场 webinar；5 个合作伙伴对话；
- 外联 100% 人工批准、可退订、无群发。

---

## 9. 与媒体发布 Agent 的协作契约

### 9.1 不变式

- `src/agentcal/agents/marketing.py` 与 `src/agentcal/agents/outlets/*` **零修改**。
- 不新增 agent-to-agent 调用；`campaign` 不 import `marketing`，不共享内存状态。
- 发布仍由 `marketing` 任务执行；仍受 per-outlet 域名、profile 锁、`publish_intent` 与人工审批约束。
- 如果现有发布 Agent 缺少某能力，**单独开变更请求**给发布 Agent 的负责人，不在本计划里顺手改。

### 9.2 映射表

| PublishRequest 字段 | 写入 command / task | 现有发布 Agent 消费方式 |
|---|---|---|
| `outlet` | `parsed.outlets = [outlet]`，`tasks.outlet` | `MarketingAgent._outlet_name` |
| `brief` | `parsed.prompt` | 生成文案的 brief |
| `title` | `parsed.title` | 标题/主题 |
| `language` | `parsed.language` | `intent.language` |
| `canonical_url` | `parsed.canonical_url` → `intent.canonical_url` | dev.to 已支持；其他 outlet 用 spec |
| `local_media` | `parsed.local_media` → `intent.local_media` | Executor materialize 后作为 `media` |
| `source_as_copy` | `parsed.source_as_copy` → `intent.source_as_copy` | 已是成稿时跳过改写 |
| `campaign_request_id` | `parsed.campaign_request_id` → `intent` | 审计与结果回写 |

**关键细节**：dispatch 时必须显式写 `outlets=[outlet]`。否则 `Scheduler` 会对 `agent=marketing` 使用
`[agents.marketing].outlets` 默认列表，导致一次请求扇出到 8 个平台。

### 9.3 执行序列（一行一行看）

先给结论：`campaign` 从不调用 `marketing`。它只写一条 `publish_requests` 行；`CampaignService` 把已批准的行变成一条普通 `commands` 行；`Scheduler` 再把它变成一条普通 `tasks` 行。现有发布 Agent 看到的仍然是一个普通营销任务，不知道 campaign 的存在。

1. `CampaignService.ingest_plans()`：扫描 `agent=campaign` 的成功任务，读取 `plan.json`；按 `task_id` 幂等写入 `campaign_plans`、`campaign_items`、`publish_requests`。请求初始 `state=proposed`。
2. 人工在 Telegram 逐条批准（或 CLI `campaign approve`）→ `publish_requests.state=approved`，写 `decided_by` / `decided_at`。
3. `CampaignService.dispatch_due()` 选出 `state=approved AND due_at<=now` 的请求，检查：
   - 依赖：`depends_on` 的 request 必须 `published`；
   - 去重：同 `product_id + outlet + content_hash` 在冷却窗口内没有 `dispatched/published`；
   - caps：campaign 日/周上限、outlet 冷却；
   - 域名：沿用现有 `trusted_domains` / `new_domain` 策略。
4. 通过后插入 `commands` 行；`idem_key='plan:<request_id>'`，`source='campaign'`，`policy_verdict='allow'`。`parsed_json` 与 Calendar 命令同构。
5. `Scheduler.apply_commands()` 创建 `tasks` 行：`agent='marketing'`，`outlet=<outlet>`，`intent` 里带 `campaign_request_id`、`canonical_url`、`local_media`、`source_as_copy` 等白名单字段。`idem_key` 继续用 `plan:<request_id>:<outlet>`，保证重复 dispatch 不产生第二个任务。
6. `Executor` 认领任务，把 `intent` 解密后交给现有 `MarketingAgent`；`MarketingAgent` 按 outlet 生成/加载文案，outlet 执行发布。成功时最后一步 `output_ref` 是发布 URL（现有 executor 已存 `steps.output_ref`）。
7. `CampaignService.sync_results()` 按 `dispatch_task_id` 读取任务终态：`success` → `state=published` + `result_url`；`failed/canceled` → `state=failed/canceled` + `error`；`blocked_human` → 保持 `dispatched`，等现有审批。
8. 依赖链：`canonical_from=req_medium` 的镜像请求，在 Medium `published` 后，`dispatch_due()` 把 Medium 的 `result_url` 填进镜像 command 的 `canonical_url`，再交给 dev.to 等 outlet。

#### 9.3.1 一条 Medium 请求的具体数据

`plan.json` 里的 item：

```json
{
  "key": "2026-11-25-medium-privacy-recall",
  "channel": "longform",
  "stage": "content",
  "kind": "publish",
  "title": "Why SpotRecall closes tabs without losing the page",
  "brief": "Explain the privacy-first recall workflow; include one concrete before/after example.",
  "due_at": "2026-11-25T00:30:00Z",
  "publish": [
    {"outlet": "medium", "language": "en", "source_refs": ["..."]},
    {"outlet": "devto", "language": "en", "canonical_from": "medium"}
  ]
}
```

摄取后（一个 outlet 一行）：

```sql
INSERT INTO publish_requests(id, campaign_id, item_id, product_id, outlet, language,
  title, brief, content_hash, canonical_from, due_at, state)
VALUES
  ('req_medium...', 'cmp_...', 'itm_...', 'spotrecall', 'medium', 'en',
   'Why SpotRecall closes tabs...', 'Explain...', '<sha256>', NULL,
   '2026-11-25T00:30:00Z', 'proposed'),
  ('req_devto...', 'cmp_...', 'itm_...', 'spotrecall', 'devto', 'en',
   'Why SpotRecall closes tabs...', 'Explain...', '<sha256>', 'req_medium...',
   '2026-11-26T00:30:00Z', 'proposed');
```

批准 `req_medium` 后，`dispatch_due()` 插入：

```sql
INSERT INTO commands(id, idem_key, source, actor_id, raw_ref, parsed_json,
  signature_ok, policy_verdict, received_at, applied_at)
VALUES(
  'cmd_...', 'plan:req_medium...', 'campaign', 'campaign:cmp_...', 'req_medium...',
  '{"title":"Why SpotRecall closes tabs...",
    "agent":"marketing",
    "outlets":["medium"],
    "prompt":"Explain the privacy-first recall workflow...",
    "due_at":"2026-11-25T00:30:00Z",
    "language":"en",
    "campaign_request_id":"req_medium...",
    "canonical_url":null,
    "local_media":[],
    "source_as_copy":false}',
  1, 'allow', '<now>', NULL
);
```

`Scheduler` 建任务时，`intent` 解密后大致是：

```json
{
  "title": "Why SpotRecall closes tabs...",
  "agent": "marketing",
  "outlets": ["medium"],
  "prompt": "Explain the privacy-first recall workflow...",
  "due_at": "2026-11-25T00:30:00Z",
  "language": "en",
  "campaign_request_id": "req_medium...",
  "canonical_url": null,
  "local_media": [],
  "source_as_copy": false,
  "outlet": "medium"
}
```

`MarketingAgent` 只看到 `outlet=medium`、`prompt`、`title`、`language` 等普通字段；它不知道 `campaign_request_id` 是谁写的。发布成功后 `steps.output_ref` 是 Medium URL，`sync_results()` 把它写回 `publish_requests.result_url`。

#### 9.3.2 为什么不直接调用

- 直接 `marketing.perform()` 会绕过 `tasks` / `runs` / `steps`，没有 lease、没有 `publish_intent`、没有幂等、没有 FSM 重试，也没有 Telegram 审批。
- 走 `commands → tasks` 后，发布失败、域名审批、浏览器 profile 锁、结果回写全部复用现有机制；campaign 只多了一张 `publish_requests` 表。
- 如果发布 Agent 需要新能力（例如新的 outlet 或 canonical 参数），按 9.1 单独开变更请求，不在 campaign 里改它。

#### 9.3.3 不是共享 JSON 文件

`plan.json` 只是 `campaign` Agent 的输出 artifact，供 `CampaignService` 摄取和人工审阅。真正的 Agent 间交接是 SQLite 的三张表：`publish_requests` → `commands` → `tasks`。发布 Agent 从不读 `plan.json`；它只从 `tasks` 表拿任务。这样复用现有 FSM、幂等、锁、审批和重试。共享 JSON 文件做调用通道会缺少事务、锁、幂等和状态机，不适合作为生产交接。

### 9.4 失败语义

- 发布任务 `transient`：现有 FSM 重试；request 保持 `dispatched`，不重复建 command。
- 发布任务 `human_required`：request 保持 `dispatched` 并通知人工；批准后继续同一任务。
- 发布任务 `failed/canceled`：request → `failed`，记录 error；依赖它的 request → `canceled`。
- 计划任务失败：不产生任何 request；`campaign_plans.state=failed`，下个节拍重试。
- 未知副作用：沿用现有 `blocked_human`，绝不自动重发。

### 9.5 审批与自动化分级

| 渠道 | 首期自动化 | 人工做什么 |
|---|---|---|
| Telegraph / Blogger / Substack / Hashnode（`auto_low_risk` 白名单） | 免批准，Agent 直接发布 | 不逐条审批；在摘要里看到“已自动批准”，事后抽样验收 |
| dev.to / note | 批准后 Agent 发布 | 在 Telegram 逐条批准；首轮看 canonical |
| Medium | 批准后 Agent 发布 | 在 Telegram 逐条批准；看标题/封面/付费墙 |
| X / Bluesky / LinkedIn | 批准后 Agent 发布 | 在 Telegram 逐条批准；账号人格与频率敏感 |
| Product Hunt / HN / Reddit | 仅人工 | 人本人发布/回答；Agent 只准备素材 |
| 目录站 / 商店后台 / 外联 | 仅人工/辅助 | 人处理验证码、账号、发送；Agent 准备清单/草稿 |

> `逐条人工` = 逐条批准，不等于逐条手工发布。`auto_low_risk` 白名单内的 outlet 免批准，直接由现有 `marketing` Agent 发布；白名单外一律逐条批准后再由 Agent 发布。若某个 outlet 要保留人工发布，按 outlet 打开 `manual_publish`。`playbook` 里的 `auto` 表示 Agent 能执行，不豁免审批；是否免审批由 `campaign.approval_mode` 与 `auto_outlets` 决定。

---

## 10. 实施里程碑

### M1：计划闭环（约 1 周）

**目标**：Calendar 能触发一次 campaign 规划，产出可审阅的 plan artifact 与 DB 记录；不发布。

**改动**

- 新增 `src/agentcal/agents/campaign.py`，注册到 `REGISTRY["campaign"]`；通过 `settings.db_path` 只读 campaign 历史，不写 task/run 状态。
- 新增 `src/agentcal/campaign.py`：`CampaignStore` + `CampaignService`（ingest / caps / approval 查询）。
- 新增 `src/agentcal/llm/planning.py`：结构化策划 LLM；失败时回退到 playbook 的确定性节拍。
- 新增 `src/agentcal/migrations/0005_campaign.sql`。
- `src/agentcal/config.py`：加载 `config/products/*.toml` 与 `config/playbooks/*.toml`（或独立 loader）。
- `src/agentcal/poller.py` / `scheduler.py`：白名单透传 `campaign`、`beat`、`horizon_days`、`mode`、`max_items`。
- `src/agentcal/executor.py`：把 `campaign` 配置（products/playbooks 路径、planner endpoint/model/key）放进 agent settings；不改发布相关分支。
- `src/agentcal/supervisor.py`：`ingest_plans()` 阶段（仅计划，不 dispatch）；读取 plan artifact 的 `usage` 并记录到 `llm_calls`。
- `src/agentcal/cli.py`：`campaign list/show/plan --dry-run`。
- 示例配置：`config/products/spotrecall.toml`、`config/products/mcporb.toml`、
  `config/playbooks/chrome_extension.toml`、`config/playbooks/desktop_app.toml`、`config/agentcal.example.toml` 增补。
- `claims.md` 初稿：`config/products/spotrecall.claims.md`（CWS/Edge 商店页公开事实）与
  `config/products/mcporb.claims.md`（MCPOrb.ai 公开事实）。TOML 已引用这两个路径，文件必须先落地，
  否则策划 brief 没有可引用的事实源。
- 文档：`docs/plans/2026-11-22-online-marketing-agent.md`（本文件）。

**退出条件**

- 离线测试：两个产品各能生成合法 plan；playbook 渠道/outlet 校验；caps、去重、幂等、LLM 回退；planner usage 正确入账。
- `git diff` 不含 `agents/marketing.py` 与 `agents/outlets/*`。
- 真实运行：在 propose 模式下生成 1 周计划，Telegram/CLI 可审阅。

### M1.5：审批交互（约 0.5 周）

**目标**：计划可见、可批准/跳过；仍不自动发布。

**改动**

- `src/agentcal/telegram.py`：`/campaigns`、`/plan`、`/approve req_…`、`/skip req_…`；短 callback id。
- `src/agentcal/notifier.py`：计划摘要与审批卡片（复用现有 rate limit/backoff）。
- 测试：非白名单用户静默丢弃；callback 长度；重复批准幂等。

### M2：发布协作（约 1–1.5 周）

**目标**：批准的 request 能交给现有发布 Agent；结果可回写；不改发布 Agent。

**改动**

- `src/agentcal/campaign.py`：`dispatch_due()`、`sync_results()`、依赖与 canonical 链。
- `src/agentcal/scheduler.py`：intent 白名单透传（`canonical_url`、`local_media`、`source_as_copy`、`campaign_request_id`）。
- `src/agentcal/executor.py`：`local_media` 路径校验 + `media` 透传。
- `src/agentcal/supervisor.py`：dispatch/sync 阶段；顺序在 `apply_commands` 与 `executor.run_due` 之间。
- 测试：request→command→task 的字段映射；必须只带一个 outlet；重试不重复；依赖失败取消；路径穿越拒绝。

**退出条件**

- 一个已批准的 Telegraph / dev.to 请求能被现有 `marketing` Agent 发布，并回写 URL。
- 发布任务重试 3 次仍失败时，request 变 failed，不重复创建任务。
- `marketing.py` 与 outlets 零改动。

### M3：非媒体渠道与指标（约 2 周）

**目标**：目录、商店后台、外联、指标采集进入同一 campaign 闭环。

**参考**：`/Users/example/HDD/SpotRecallPrj/SpotRecallEtc/marketing/directory-submissions.md`（2026-11-16 更新，含 130 个站点的实际提交结果、规则、卡点与工具）。本计划不重写那份清单，只把它的执行规则和状态机搬进 campaign 闭环。

**改动**

- `src/agentcal/agents/channels/`：渠道执行器注册表（directory / store / outreach / community）。
  - 复用 browser/CDP、humanizer、policy gate；
  - 验证码、登录、支付、账号创建 → `human_required`；
  - 每个渠道有独立的允许域名与动作白名单。
- `src/agentcal/migrations/0007_campaign_channels.sql`：`directory_sites`（site、url、category、free_tier、requires_backlink、requires_captcha、state、last_attempt_at、public_url、notes）；`directory_attempts`（每次提交的输入摘要与结果）。
- 目录种子数据：从 `directory-submissions.md` 一次性导出 `config/directory_sites.csv`（130 行，含 site/url/category/free_tier/requires_backlink/requires_captcha/notes），检入仓库；`campaign directory import` 只读 CSV，不在运行时解析 Markdown。
- 跨仓库脚本定位：`[campaign.directory]` 增 `script_dir`（默认 `$DIRECTORY_SCRIPTS_DIR`，再默认 `~/HDD/SpotRecallPrj/SpotRecallEtc/marketing/directory-submit`），指向 `b.mjs` 与 `mail.mjs`；缺失时目录渠道整体降级为 `human_required`，不静默跳过。
- `src/agentcal/metrics.py`：`metrics_snapshots` 导入、查询、对比。
- `src/agentcal/cli.py`：`metrics import/show`、`campaign directory list/import/next`。
- 采集器（只读）：
  - CWS/Edge 后台（CDP，只读）；
  - MCPOrb Store / 官网现有分析工具（具体工具实施时确认，只读 API）；
  - Search Console（只读 OAuth）。
- `campaign` Agent 的 `review` beat：读取 snapshot + 历史，产出复盘与下周期调整。

#### M3.1 目录提交状态机（按现有清单落地）

| 状态 | 含义 | 谁推进 |
|---|---|---|
| `queued` | 已列入清单，未开始 | Agent |
| `submitted` | 表单已提交，等待站点审核 | Agent |
| `scheduled` | 站点给了上线排期 | Agent 记录，不重复提交 |
| `live` | 公开页可访问 | Agent 回写 URL，进入 review |
| `human_required` | 验证码/身份验证/付款/账号创建 | 人工，Agent 只准备材料 |
| `skipped` | 违反规则或站点失效 | Agent 记录原因，不再重试 |
| `site_broken` | 站点侧故障 | 隔几天重试，最多 3 次 |

规则直接沿用清单，不另造：

- 只用免费档；要回链或徽章才能免费的站点，等自有根域名可放徽章后再做（SpotRecall 已有 `spotrecall.com`，清单里 9 个徽章站可批量处理）。
- 不绕过验证码；不编造地址、营收、Credit、Twitter 字段；不评论、不投票。
- 主链接优先自有根域名 + UTM（`utm_source=<site>&utm_medium=directory&utm_campaign=<product>`），被拒再用纯根域名，只有商店专用字段用 CWS 链接。
- Product Hunt / Hacker News 留人工；本地商户目录、非软件平台、需企业验证的大平台跳过。
- 复用现有 `directory-submit/b.mjs`（CDP 操作）与 `mail.mjs`（Roundcube 取 magic code）；AgentCal 侧只做状态机与回写，不复制脚本。
- 提交前先看站点首页是否仍存在、仍是目录（清单里已有多起转型或下线案例）。

**退出条件**

- 一次目录提交流程在人工验证码交接下完成并回写状态；`human_required` 站点能生成一份人工待办清单。
- 月度复盘能引用真实 metrics，不编造数字。
- SpotRecall 不新增任何端内追踪代码。

### M4：实验与付费（不具体化）

按你的决定，M4 只保留占位，不写方案：渠道 A/B、标题/封面实验、landing page 实验、付费投放开关与归因，等 M1–M3 有真实数据后再单独设计。

---

## 11. 测试与验收

### 11.1 离线测试（stdlib unittest）

- `test_campaign.py`
  - plan schema 校验；非法 channel/outlet 拒绝；
  - `max_items`、日/周 caps、content hash 去重；
  - 同一 task 的 plan 只摄取一次；
  - propose vs auto_low_risk；
  - `canonical_from` 链；依赖失败取消；
  - `local_media` 路径穿越/符号链接/超限拒绝。
- `test_playbooks.py`
  - 两类 playbook 加载；渠道/阶段/自动化等级校验；
  - product.type → playbook 选择；
  - claims linter：未登记价格/数字/URL 拒绝。
- `test_planning.py`
  - LLM 正常 JSON、非法 JSON、超时、回退确定性节拍；
  - prompt 注入文本不改变渠道/上限。
- `test_scheduler.py` 增补
  - campaign command 只建一个 outlet 任务；
  - intent 白名单字段透传；
  - idem_key 重复投递只建一次。
- `test_executor_outlets.py` 增补
  - `local_media` 进入 `media`；
  - planner usage 记录。
- `test_telegram.py` 增补
  - `/approve req_…` 幂等；非白名单丢弃；callback 长度。

### 11.2 真实面验收

- SpotRecall：
  - 周度规划事件 → plan artifact → 人工审阅；
  - 批准 1 个 Telegraph 镜像 → 现有发布 Agent 发布 → URL 回写；
  - 重试同一 request → 不产生第二个任务；
  - CWS 后台只读核对一次（人工）。
- MCPOrb：
  - 周度规划事件 → 20→5 外联草稿 → 人工发送；
  - 1 篇长文 + 1 个 dev.to 镜像 → canonical 正确；
  - 月度复盘能读 metrics snapshot。
- 安全：
  - 未批准请求不发布；
  - 超 caps 拒绝；
  - 未知域名仍走现有 `new_domain` 人工审批；
  - `git diff` 确认发布 Agent/outlets 未改。

---

## 12. 风险、合规与开放问题

### 12.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| CWS/Edge 后台抓取脆弱 | 指标缺失 | 只读 + 人工兜底；M1 先用手工 snapshot |
| 目录/社区规则变化 | 账号风险 | 人工执行；逐站规则；不做验证码绕过 |
| LLM 编造产品事实 | 虚假宣传 | `claims.md` + 数字/价格/URL linter + 人工审阅 |
| 重复发布 | 账号/品牌风险 | request id + content hash + outlet 冷却 + 现有 FSM 幂等 |
| 外联合规 | 法律/声誉 | 人工逐封、退订、公开职业信息、无群发 |
| 成本失控 | LLM/浏览器成本 | 日/周 caps、`daily_cost_alert_usd`、计划最大 item 数 |
| SpotRecall 无 analytics | 留存难测 | 只看商店/官网公开指标，不埋点 |
| 计划与发布状态分裂 | 审计困难 | campaign 表 + task id + URL 回写 + artifact |

### 12.2 合规底线

- 不伪造评论、投票、用户评价；不做评论利诱。
- 不绕过验证码、二次验证、支付、账号创建。
- 不使用未授权的客户 logo、案例、benchmark。
- 不在 Calendar 描述里放 URL、账号、token、正文。
- 不把用户数据上传到第三方；SpotRecall 保持无分析承诺。
- 外联遵守当地反垃圾邮件法规与平台规则；每条消息可退订。

### 12.3 审核状态（2026-11-22）

已确认：

1. 名称与边界：`campaign` 策划 Agent + 现有 `marketing` 媒体发布 Agent。
2. 首期模式：逐条人工审批；批准后由 Agent 发布；Medium / X / LinkedIn 不设 `manual_publish`。
3. 自动发布：开启 `auto_low_risk`；白名单为 Telegraph / Blogger / Substack / Hashnode 等博客镜像。
4. 协作方式：`publish_request → commands → tasks(agent=marketing)`；不是共享 JSON 文件；发布 Agent 不修改。
5. Calendar：维持现有设计；只读触发，不写营销事件。
6. 产品事实：SpotRecall CWS/Edge 只读采集已确认；MCPOrb/Builder 公开事实以 MCPOrb.ai 为准。
7. 外联：LinkedIn / Email + X。
8. M3 目录清单参考 `SpotRecallEtc/marketing/directory-submissions.md`，执行规则与状态机沿用该文档；M4 不具体化。

不再作为阻塞项：预算、M1/M2 时间、验收人（按 AI 开发推进）。

### 12.4 待你拍板

1. **claims linter 落点**：`marketing` Agent 的 generate 步骤内（能拦住已生成文案，但要动发布 Agent 的文案路径）；
   还是 campaign 层只校验 brief、文案靠人工审阅（零改动，但拦不住编造数字）。建议前者，改动限定在
   generate 之后、publish 之前，不碰 outlet 与发布流程。
2. **`claims.md` 事实清单由谁整理**：我按 CWS/Edge 商店页与 MCPOrb.ai 公开信息整理初稿、你逐条校正；
   或你直接给事实清单，我只做格式与 linter 对接。

---

## 13. 审核清单

- [x] 同意 `campaign` 与 `marketing` 的角色拆分
- [x] 确认逐条人工审批与低风险自动发布边界
- [x] 同意 Calendar 周度规划 + 月度复盘的事件模板
- [x] 同意 `publish_requests → commands → tasks` 的协作契约
- [x] 确认 SpotRecall / MCPOrb 的 `claims.md` 事实来源
- [x] 确认 M3 渠道优先级与外联边界（含 X）
- [x] 预算/时间/验收人不再作为阻塞项
- [x] 批准开始 M1（只加计划能力，不发布）

---

## 附录 A：本计划使用的本机资料

- `AgentCal/AGENTS.md`、`AgentCal/README.md`、`AgentCal/docs/architecture-v4.md`
- `AgentCal/src/agentcal/agents/marketing.py`、`agents/outlets/*`
- `AgentCal/src/agentcal/poller.py`、`scheduler.py`、`executor.py`、`supervisor.py`
- `AgentCal/src/agentcal/migrations/0001–0004`
- `SpotRecallPrj/SpotRecall/README.md`、`STORE_LISTING.md`
- `SpotRecallPrj/SpotRecallEtc/marketing/channels.md`、`directory-submissions.md`、`humanpending.md`
- `MCPOrbPrjs/MCPOrb/README.md`
- `MCPOrbPrjs/MCPOrbEtc/marketing-log.md`
- `MCPOrbPrjs/MCPOrbEtc/marketing_sales/landing-page-copy.md`、`GEO-Improve-MCPOrb-Landing.txt`、`design-partner-list-template.md`
- `MCPOrbPrjs/plans/license-activation-plan.md`、`builder-gui-impl-plan.md`

## 附录 B：最小可用事件示例

```
标题：ac: [campaign] MCPOrb weekly plan
描述 A 区：
  为 MCPOrb 规划本周营销：2 篇技术内容，5 个 design partner 邀请草稿，
  检查 2 个 MCP 目录。模式 propose，预算 0。
描述 PARAMS 区：
  <HMAC 信封：{"agent":"campaign","campaign":"mcporb","beat":"plan",
               "horizon_days":7,"mode":"propose","max_items":6}>
```

```
标题：ac: [campaign] SpotRecall monthly review
描述 A 区：
  复盘过去 30 天：CWS 曝光/安装、官网 UTM、目录 referral、Medium 阅读。
  输出下月渠道权重调整建议，不自动发布。
描述 PARAMS 区：
  <HMAC 信封：{"agent":"campaign","campaign":"spotrecall","beat":"review",
               "window_days":30}>
```
