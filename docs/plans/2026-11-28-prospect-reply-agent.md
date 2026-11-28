# 外部提问/评论触达 Agent 实施计划（审核稿）

- 日期：2026-11-28
- 状态：**审核已通过；M1 已实施**（2026-11-28）。M1 只做发现 + 判定 + 草稿 + 人工门，不回帖；M2 另行审核。
- 提案：新增角色 Agent `prospect-reply`（备选名 `social-reply`），发现外部媒体上潜在用户的提问/评论，以回答问题为主，适度带入产品介绍
- 边界：`src/agentcal/agents/marketing.py` 与 `src/agentcal/agents/outlets/*` **零修改**；`comment-reply` 行为不变（只允许抽取共用 helper）

> 本计划依据本机代码事实：现有 `marketing` / `campaign` / `form-outreach` / `comment-reply`
> 四个角色 Agent、`candidates.py` + `0009_form_candidates.sql` 的候选池模式、
> `docs/plans/2026-11-22-online-marketing-agent.md` 已审核边界。没有抓取线上页面。

---

## 0. 结论先行

1. **新建角色 Agent `prospect-reply`，不给 `marketing` 加功能，也不把发现逻辑塞进 `comment-reply`。**
   - 原因见第 1 节：目标来源、语气契约、风险等级都不同；`marketing` 是"生成文案 + 发布"，`comment-reply` 是"在自己文章下回读者"，都不是"去别人帖子下回答问题"。
2. **核心新增能力是"发现"**：两阶段候选池（先收集 URL，再限定批量判定相关性/意图），复用 `form-outreach` 已验证的 `CandidateStore` + `source_runs` 预算/幂等模式。
3. **回复生成复用 `ReplyWriter`，但换 system prompt**：回答优先；只在问题命中 `claims.md` 中已核实能力时才提及产品一次，并在草稿里记录 `claim_refs` 供人工核对。
4. **默认强制人工审批 + 严格反垃圾护栏**：`auto_approve=false` 不允许随意打开；每条线程终身只回一次；限定帖子年龄窗口、每域每日上限、明确披露"我做这个产品"。
5. **与媒体发布 Agent 的协作仍走控制面**：本 Agent 只回帖不发文。若回答需要引用一篇已发布文章，先走 `campaign → publish_requests → commands → tasks(agent=marketing)` 拿到 URL，绝不直接调用 `marketing.perform()`（延续计划 §9 不变式）。
6. **共用浏览器回复原语抽到 `agents/reply_common.py`**：`comment-reply` 只做等价替换式重构，其行为与 374 行测试保持不变，避免两套 CDP/JS 逻辑漂移。

---

## 1. 为什么不是加功能 / 不是改 `comment-reply`

| 维度 | `comment-reply`（现状） | 本提案 `prospect-reply` | 结论 |
|---|---|---|---|
| 目标来源 | 自己已发布文章的链接（`artifacts/links/*.json`、`intent.article_urls`） | 外部媒体上陌生人的帖子/评论（搜索发现） | 发现层是全新的，不能靠配置开关解决 |
| 身份与语气 | "作者回复读者"，明确 `non-promotional`，禁止编造链接/事实 | "回答问题的人"，允许在命中真实痛点时**一次**提及产品并披露身份 | 现有 `_REPLY_SYSTEM` 与"适当带入产品介绍"直接冲突，硬加会破坏现有契约 |
| 风险 | 低：自己的评论区 | 高：第三方社区对自我推广极敏感（Reddit/HN/X 规则） | 必须独立域名白名单、独立每日上限、独立审批话术 |
| 幂等键 | `platform:comment_id` | `domain:thread_id`，跨运行终身唯一 | 不同存储与抑制规则 |
| 失败语义 | 找不到评论 → `human_required` 让人查选择器 | 找不到候选 → 正常空结果；误判相关性 → 跳过 | 不能共用 `_gate` 的错误语义 |

`marketing` 是"一次任务一个 outlet 的生成 + 发布"，加"去外面找人回帖"会污染其职责与 outlet 扇出语义，违反 v4 角色分工。

---

## 2. 目标与非目标

### 2.1 目标

- 给一个产品 ID + 关键词/痛点清单，Agent 能持续：
  - 从配置的媒体/搜索源发现**真实提问或求推荐**的帖子；
  - 判定与产品的相关度，给出可审计的理由；
  - 生成"先解决问题、后（可选）提一次产品"的回复草稿；
  - 人工批准后，在浏览器里回帖，并防止重复回帖；
  - 把结果回写到候选池，供复盘与抑制。
- 支持 SpotRecall（ChromeExtension）与 MCPOrb（Desktop App）两套关键词/披露口径，沿用 `config/products/<id>.toml` + `claims.md`。

### 2.2 非目标

- 不改 `marketing.py` / `outlets/*`；不新增 agent-to-agent 直连。
- 不做自动化发帖到 Reddit / HN 主帖、不做私信群发、不做评论刷票/伪造评价。
- 不绕过验证码、登录墙、ratelimit；不进入明确禁止自我推广的社区。
- 不编造产品能力、价格、benchmark；不冒充独立用户（发现即披露身份）。
- 不做 Web UI；交互仍是 Calendar + Telegram + CLI。

---

## 3. 架构与步骤

```
Calendar 周期事件（ac: [prospect-reply] spotrecall 提问发现）
        │  HMAC 信封：agent / product / sources / keywords / limit / language
        ▼
  poller → commands → Scheduler → tasks(agent=prospect-reply)
        ▼
  Step collect     限定批量读取 reply_candidates(state=pending)，判定相关性/意图
  Step draft       对合格项生成回复草稿 + claim_refs + review.md
  Step gate        human_required（默认）， Telegram /approve 后重跑
  Step publish     对已批准草稿逐条回帖，写回 posted + 候选池终态
```

`steps()` 形态与 `comment-reply` 一致（collect/draft/gate/publish），因此 lease、重放、审批续跑、`publish_intent`、未知副作用保护全部复用；区别是 collect 的对象来自候选池而不是自己的文章链接。

**候选池前置阶段**（不在 Agent 内，避免 lease 超时）：

- `agentcal prospects collect`：TTL（默认 7 天）+ 每日预算（默认 2 次）门控，来源为
  `seeds` / 本地文件 / 已登录 GeminiChat（复用 `GeminiBridge` 与 `scripts/gemini_collect.mjs` 的模式）/ 平台公开搜索端点；
  每条只落 URL + 摘要 + 来源证据，状态 `pending`，按 `URL 或 thread_id` 哈希幂等。
- `supervisor._prospects_tick()`：与 `_forms_tick()` 同构，仅在 `[prospects.collect].enabled=true` 时运行。

---

## 4. 发现与判定（关键新增逻辑）

### 4.1 来源配置草案

```toml
[agents.prospect-reply]
domains = ["reddit.com", "news.ycombinator.com", "medium.com", "dev.to",
           "x.com", "bsky.app", "linkedin.com", "note.com"]

[prospects]
max_per_run = 5            # 每任务最多回帖数（硬上限 10）
min_relevance = 0.7        # 相关度阈值
max_age_days = 14          # 不回陈旧帖
max_replies_per_domain_day = 2
disclosure = "I build {product} — happy to answer specifics."
auto_approve = false       # 强烈建议保持 false

[prospects.sources]
keywords = ["too many tabs", "chrome slow tabs", "offline mcp server", ...]
seeds = ["https://www.reddit.com/r/.../", "https://news.ycombinator.com/"]
# file_path = "config/prospect_candidates.json"

[prospects.collect]
enabled = false
sources = ["seeds", "file", "gemini"]
gemini_ttl_days = 7
gemini_daily_budget = 2
max_candidates = 20
qualify_per_run = 5        # 每个 Agent 任务限量的判定数，控制 lease 时长
```

### 4.2 合格条件（全部满足才进入草稿）

1. 目标域在 `[agents.prospect-reply].domains` 或 `trusted_domains` 中；robots.txt 禁止 / CAPTCHA / 登录墙 → 硬停并标记 skipped。
2. 内容意图属于 `question | recommendation_request | bug_report | howto`；纯新闻、招聘、竞赛、竞品宣传一律跳过。
3. 相关度 ≥ `min_relevance`，依据产品档案的 `positioning` / `icp` / `differentiators` 与关键词匹配，由 LLM 分类并写出 `reason` 进入 artifact。
4. 帖子年龄 ≤ `max_age_days`，非删除/锁定；同 `domain + thread_id` 从未回过。
5. 该域当日回帖数未超 `max_replies_per_domain_day`。

判定产物 `artifacts/prospect-reply/<task>/qualified.json` 逐条保存 URL、标题、意图、分数、理由、作者；不合格项写 `skipped.json`，便于人工抽查误判。

---

## 5. 回复与合规

### 5.1 草稿生成

- 复用 `ReplyWriter`，新增 `mode="prospect"` 的 system prompt：
  - 第一段必须直接回答问题，给出可独立成立的通用建议；
  - 仅当问题命中 `claims.md` 中已核实能力时，才追加**一次**产品提及 + URL，并用 `disclosure` 模板披露身份；
  - 任何价格、数字、性能声明必须来自 `claims_file`，否则不写；翻译/语气按 `language`。
- 草稿条目结构：`{domain, thread_id, url, author, question, reply, claim_refs[], model, status}`。
- `review.md` 中文可读版列出"原问题 → 拟回复 → 引用的事实"，供 `/approve` 前核对。

### 5.2 发布护栏（不可协商）

- `auto_approve=false` 为默认；`true` 需显式配置且给出书面风险提示后才允许。
- 每条线程终身只回一次：`reply_posts(domain, thread_id)` 加 `UNIQUE(domain, thread_id)`。
- 回复正文中出现产品名时，必须同时出现披露语；缺披露语则草稿阶段报错，不进入 gate。
- 平台页面若检测到 "no self-promotion" / "no advertising" 等规则标识，或回复按钮/输入框选择器未校准 → 转 `human_required`，不猜测。
- 发布步骤仍是唯一的外部副作用，沿用 `publish` 类型 Step；重跑靠 `posted.json` + DB 唯一键双重防重。

---

## 6. 数据与配置契约

### 6.1 新迁移 `0010_prospect_reply.sql`（追加，不改已应用迁移）

```sql
CREATE TABLE IF NOT EXISTS reply_candidates (
  id TEXT PRIMARY KEY,
  product_id TEXT NOT NULL,
  domain TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  url TEXT NOT NULL,
  title TEXT,
  snippet TEXT,
  source TEXT NOT NULL,
  state TEXT NOT NULL,          -- pending|qualified|drafted|posted|skipped
  relevance REAL,
  intent TEXT,
  reason TEXT,
  created_at TEXT NOT NULL,
  qualified_at TEXT,
  UNIQUE(product_id, domain, thread_id)
);
CREATE INDEX IF NOT EXISTS ix_reply_candidates_state ON reply_candidates(state, created_at);

CREATE TABLE IF NOT EXISTS reply_posts (
  id TEXT PRIMARY KEY,
  domain TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  product_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  draft_sha256 TEXT NOT NULL,
  disclosure_ok INTEGER NOT NULL,
  posted_at TEXT NOT NULL,
  UNIQUE(domain, thread_id)
);
```

`source_runs`（0009 已存在）继续承担收集预算与 TTL 记账，`source='prospects:<product>'`。

### 6.2 Calendar 事件示例

```
标题：ac: [prospect-reply] SpotRecall 提问发现
A 区：本周从已配置来源找 5 条关于“标签页太多 / 本地搜索”的提问，
      先回答问题，命中核实能力时才提一次 SpotRecall；默认人工批准。
PARAMS 区（HMAC 信封）：
  {"agent":"prospect-reply","product":"spotrecall","limit":5,
   "language":"en","max_age_days":14}
```

`intent` 透传白名单字段：`product_id`、`limit`、`language`、`max_age_days`、`sources`、`keywords`；不把 URL/密钥写进 Calendar 描述。

### 6.3 代码落点

| 变更 | 文件 | 说明 |
|---|---|---|
| 新增角色 | `src/agentcal/agents/prospect_reply.py` | steps: collect/draft/gate/publish |
| 抽公共原语 | `src/agentcal/agents/reply_common.py` | 从 `comment_reply.py` 抽 JS/浏览器/授权/artifact helper，原文件等价替换 |
| 注册 | `src/agentcal/agents/__init__.py` | `REGISTRY["prospect-reply"]` |
| 候选池 | `src/agentcal/prospects.py` | `ProspectStore`，仿 `CandidateStore` |
| 收集 | `src/agentcal/prospect_collect.py` | 来源适配 + 预算/TTL，CLI + supervisor 共用 |
| 迁移 | `src/agentcal/migrations/0010_prospect_reply.sql` | 见 6.1 |
| 交互 | `src/agentcal/telegram.py`、`src/agentcal/cli.py` | `/prospects [list|show|skip|suppress]`，`prospects collect/allow/suppress` |
| 配置 | `config/agentcal.example.toml` | `[agents.prospect-reply]` / `[prospects]` / `[prospects.collect]` |
| 测试 | `tests/test_prospect_reply.py` 等 | 离线 fake 浏览器/LLM，复用 `tests/helpers.py` |

---

## 7. 审批与协作边界

- Telegram：`/prospects list` 看候选与状态，`/prospects show <id>` 看原问题 + 拟回复 + `claim_refs`；`/approve <task_id>` 批准整批（与 `/comments` 一致），`/prospects skip <id>` 永久抑制某线程。
- CLI 与 Telegram 写同一张 `reply_candidates` / `reply_posts` 表，保持"SQLite 是唯一真相源"。
- 与 `marketing` 的关系：
  - 回帖**不需要**发布文章 → 不产生 `publish_requests`；
  - 若回复要引用已发布文章 → 先由 `campaign` 生成请求、人批准、`marketing` 发布拿到 URL，再把 URL 作为事实参照写入草稿；不得直接调用发布 Agent；
  - 若发现 `marketing` 缺能力（例如新的 outlet 参数），单独开变更请求，不在本计划里顺手改。

---

## 8. 里程碑与测试

### M1：发现 + 判定 + 草稿（不做任何回帖）
- `prospects collect`、候选池与迁移、`Step collect/draft/gate` 的 gate 永远 `human_required`；
- 产出 `qualified.json` / `drafts.json` / `review.md`；人工只读审阅。
- 验收：离线测试覆盖幂等、预算、相关度阈值、披露缺失报错、claims 越界；真实面试跑 1 个产品，人工检查误判率。

### M2：单平台受控回帖
- 只开放 1 个已校准平台（建议 dev.to 或 Medium，选择器已有基础）；
- 打开 `Step publish`，保留默认审批与每日上限；观察一周无投诉/误判再扩平台。

### M3：扩平台 + 复盘
- 增补 Reddit / HN / LinkedIn 等逐站校准与规则检查；
- 用 `reply_posts` + 结果统计做"哪些关键词带来有效对话"的复盘，反哺 `prospects.sources.keywords`。

### 测试规模
- 新增离线测试约 30–40 项；完成后 README/AGENTS.md 的测试数同步更新（当前 AGENTS.md 写 343，README 写 448，实施时以实测 `python3 -m unittest discover -s tests -t .` 为准）。
- 严守：`comment_reply` 既有测试全绿；`marketing.py` / `outlets/*` 无 diff。

---

## 9. 风险与待你拍板

| # | 决策点 | 建议 |
|---|---|---|
| 1 | Agent 名称 | `prospect-reply`（备选 `social-reply`），确认后不再改 |
| 2 | 首批来源 | dev.to / Medium（选择器已验证基础）先做 M2；Reddit / HN 先只收集不回帖 |
| 3 | 发现入口 | 复用已登录 GeminiChat 做关键词搜索（零付费 API），辅以 seeds/文件；是否接受 Gemini 会话被占用 |
| 4 | `claims.md` 事实清单 | 由我按产品档案草稿整理、你逐条校正；这是"适当带入产品介绍"的唯一事实来源 |
| 5 | 披露口径 | 用 `[prospects].disclosure` 模板；是否要求**每条**提及产品都披露（建议是） |
| 6 | 是否允许任何 `auto_approve` | 建议首期彻底禁用；若你坚持要，限定白名单平台且每日 ≤ 2 |
| 7 | 是否接受 `reply_common.py` 重构 | 接受则零语义变更抽公共代码；不接受则先复制 helper，待后续再重构 |

---

## 10. 审核清单与实施结果

审核决定（2026-11-28）：Agent 名 `prospect-reply`；首批 dev.to / Medium；GeminiChat 作发现源；
`claims.md` 由我起草（初稿见 `config/products/*.claims.md`，待逐条校正）；每次提及产品都必须披露；
`reply_common.py` 重构推迟到 M2——M1 没有浏览器回帖步骤，提前重构没有收益且会给 `comment-reply`
带来无谓风险。

- [x] 同意新建 `prospect-reply` 角色 Agent，而不是给 `marketing` / `comment-reply` 加功能
- [x] 同意"两阶段候选池 + 默认人工审批 + 每线程只回一次 + 身份披露"四条护栏
- [x] 确认 Agent 名称、首批平台、发现来源
- [x] 确认 `claims.md` 由我起草与披露口径
- [x] `reply_common.py` 重构推迟到 M2（M1 无需浏览器原语）
- [x] 批准开始 M1（只发现与草稿，不回帖）

### M1 实施清单（已完成）

- [x] `0010_prospect_reply.sql`：`reply_candidates` + `reply_posts` 及唯一约束
- [x] `prospects.py` / `prospect_collect.py`：候选池、claims 解析、seeds/file/Gemini 来源、预算与 TTL
- [x] `agents/prospect_reply.py`：collect → draft → gate，无 publish 步骤
- [x] 注册 `REGISTRY["prospect-reply"]`、executor settings、CLI `prospects`、Telegram `/prospects`
- [x] `config/agentcal.example.toml` 与两份 `claims.md` 初稿
- [x] 离线测试 22 项；全套 470 项通过；`marketing.py` / `outlets/*` 零 diff

M2 待办：逐站校准回复选择器后，再加 `Step publish` 与 `reply_common.py` 抽取，默认仍强制人工审批。
