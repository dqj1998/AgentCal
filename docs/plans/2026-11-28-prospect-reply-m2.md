# `prospect-reply` M2 实施稿（审核稿）

- 日期：2026-11-28
- 状态：**仅计划，未改运行代码**
- 目标：在 M1 的 `collect → draft → gate` 之后加 `Step publish`，只允许 dev.to / Medium 两个已校准平台回帖
- 不变式：`auto_approve=false` 默认；`marketing.py` / `outlets/*` 零修改；回帖不是发文，不产生 `publish_requests`

## 1. 为什么单独审

M1 没有任何外部副作用；M2 会在陌生人的帖子下公开发言。这是本项目目前风险最高的动作，
`form-outreach` 明确不做提交、`comment-reply` 也只在自己文章下回复，所以必须先校准再开。

## 2. 实施步骤

1. **只读校准选择器**：用 BrowserSkill 连已登录 Chrome，打开草稿里已有的 dev.to / Medium 帖子，
   用 `evaluate` 只读 DOM，确认：回复入口选择器、输入框、提交按钮、“回复给谁”的锚点。
   校准结果写回 `[prospects.platforms.<name>]`，与 `[comment-reply.platforms.*]` 分开，
   不修改现有 `comment-reply` 配置。
2. **抽公共原语**：把 `comment_reply.py` 的 `_EXTRACT_JS` / `_HASH_JS` / `_CLICK_MEDIUM_JS` /
   `_FOCUS_LAST_EDITABLE_JS` / `_open` / `_close` / `_authorize` 抽到 `agents/reply_common.py`，
   `comment_reply.py` 等价替换（其测试必须全绿）。M1 没做这一步，现在做才有收益。
3. **加 `Step publish`**：`steps()` 变成 `collect → draft → gate → publish`。
   - 只读 `drafts.json` 中 `status=proposed` 且 `key` 未出现在 `posted.json` 的条目；
   - 只处理 `domain` 在 `[prospects].publish_platforms` 白名单内的条目，其余保持 `proposed` 不发送；
   - 每条：`reply_posts.already_replied(domain, thread_id)` 为 false 且
     `reply_posts.recent_post_count(domain, 今日) < max_replies_per_domain_day` 才发；
   - 浏览器动作：打开 URL → 点回复 → 输入已批准草稿 → 提交 → 立刻写 `posted.json` 和 `reply_posts`；
   - 任一步失败抛 `transient`，机器重放靠 `posted.json` + DB 唯一键防重复。
4. **披露再校验**：发布前重新检查草稿 `reply` 含 `disclosure`，且 `claim_refs` 仍全部存在于
   `claims.md`；不满足则转 `human_required`，不发送。
5. **Telegram / CLI**：`/prospects show` 增加“已发送”标记；`agentcal prospects posted <product>` 查看账本。
6. **测试**：离线 fake 浏览器覆盖：只发批准条目、同线程不重发、每域每日上限、披露缺失拦截、
   `comment-reply` 既有测试全绿。

## 3. 护栏（不可协商）

- 默认 `auto_approve=false`；M2 不打开任何免批准白名单。
- 平台页面出现 “no self-promotion / no advertising” 或遇到登录墙、CAPTCHA、选择器缺失 → 转
  `human_required`，不猜测、不绕过。
- 回复正文出现产品名必须带披露句；`claim_refs` 越界直接拒绝。
- 首批只开 dev.to / Medium；Reddit / HN / StackExchange 继续只发现与草稿，不自动回帖。

## 4. 验收

- 离线测试全绿；`comment-reply` 零行为变化。
- 真实面：在 dev.to 或 Medium 上用 1 条草稿人工目视确认选择器与措辞后，才由 `/approve` 触发发布。
- 发布后检查 `reply_posts` 恰好一行、`posted.json` 记录该 key；重跑不产生第二条回复。

## 5. 待确认

- [ ] 同意开始 M2（只读校准 → 抽公共原语 → 加 publish 步骤）
- [ ] 首批平台仅 dev.to / Medium
- [ ] 保持 `auto_approve=false`，不做免批准
