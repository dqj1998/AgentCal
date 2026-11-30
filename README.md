# AgentCal

A local-first, privacy-focused AI Agent platform driven purely by Google Calendar. Built for geeks who want robust multi-agent orchestration (SLMs/LLMs hybrid) without complex web UIs. Features extreme anti-bot humanized browser automation and uses Telegram as an out-of-band intervention console.

## Status: MVP (M0-M3) implemented

Design baseline: `AgentCal 平台架构设计方案 v4.0.md` in the project root (one level up, next to the v3.0 PDF).
531 tests, stdlib `unittest`, no network required for the suite.

Calendar items carry an `ac` marker. Intake accepts `[ac]`, `(ac)`, `ac:`, `ac)`, `【ac】` and similar
forms, strips it from the task title, and projection rewrites the summary to the canonical `ac: <title>`.

Agents are split by business role (`marketing`, `security-scan`, `noop`). Publishing targets
(X, Bluesky, Medium, LinkedIn, Blogger, Telegraph, Hashnode, dev.to, note, Substack) are **outlets** - tools a
role agent uses, not agents themselves. X and Bluesky publish a thread when the copy separates posts with
`---`. One task targets exactly one outlet so a retry never republishes a platform that already
succeeded. Set `[agents.marketing] primary_outlet = "medium"` to publish that outlet first: sibling
tasks wait (bounded by `primary_wait_s`) until its URL lands in `artifacts/links/<event>.json`, then
include it in their copy. If no URL arrives before the deadline, the sibling blocks with
`primary_link_missing:<outlet>` instead of publishing without the link; the primary is also created
first in fan-out order. When a brief asks for
cover art and no image was attached, one cover is generated via `[llm] image_model` (OpenRouter,
default `google/gemini-2.5-flash-image`) and cached at `artifacts/covers/<event>-cover.png` so every
sibling outlet reuses it; `intent.local_media` paths under `artifacts/` are attached too. The shared
link is never silently dropped for length: X puts it in the first post, other threads in the last,
and tight captions fall back to a shorter note or trim a trailing sentence.

## Failure self-healing (opt-in)

Failed and `blocked_human` tasks are watched by `SelfHealAgent` on every supervisor tick
when `[self-heal] enabled = true` (the default) and an LLM router is configured
(`AGENTCAL_LLM_BASE` or `serve --llm`). Sibling outlet failures sharing one root cause are
collapsed into one diagnosis. The LLM returns a schema-constrained, exact search/replace
patch plus regression tests. The patch is applied atomically, `py_compile` and targeted
unittest modules must pass, and anything that fails is rolled back. Nothing is committed
without an operator decision:

| Telegram button | Effect |
|---|---|
| A 提交并重跑 | `git add` + `git commit` the named files, then `Fsm.retry_at(task, suggested_at)` |
| B 只提交 | commit only, task schedule untouched |
| C 我的指示 | reply with free text (or `/heal <id> <指示>`); the earlier patch is reverted and the LLM re-runs with your direction |

If no safe patch can be produced, Telegram receives a detailed failure report and a
「调整方向」button; a free-text reply restarts diagnosis with the new direction.
A passing patch stays on disk **uncommitted** until you press A or B; C reverts it first.
Workers are separate short-lived processes, so a committed patch is picked up by the
next run without restarting the supervisor.

Calendar retry notices are rate-limited by design: defers shorter than 5 minutes do
not create one, and repeated defers of the same task update a single stable notice
event instead of adding a new one. Old notice clutter can be removed with
`agentcal clean-notices --yes`.

The repair LLM uses OpenRouter by default (`[self-heal]` in `config/agentcal.example.toml`):
`model = "deepseek/deepseek-v4.1-flash-1017"` is the default and the fallback, while
`auto_select_top = true` picks the cheapest model among the 3 most-used from
`https://openrouter.ai/rankings.md` (filtered to models supporting structured outputs;
re-checked every `model_refresh_hours = 48`, cached under `artifacts/selfheal/top_model.json`).
Calls use OpenRouter's
`/api/v1/chat/completions` with strict `response_format.json_schema` and are recorded in
`llm_calls`. Set `use_openrouter = false` to fall back to the local `LlmRouter`.
Only `src/agentcal/agents/**.py`, `config/playbooks/**`, `config/products/**` and
`tests/test_selfheal_*.py` are writable. `config/agentcal.toml`, credentials and
migrations are never eligible. No `git push` is performed. See
`docs/plans/2026-11-29-self-healing-agent.md`.

| Area | State |
|---|---|
| SQLite truth source, numbered migrations (0001/0002) | done |
| FSM + lease + heartbeat + reconcile + unknown-side-effect guard | done |
| Calendar poller (syncToken/410/429, recurring instances) | done |
| HMAC envelope, three-region description merge, If-Match/412 retry | done |
| Projection (colorId state machine, dirty outbox) | done |
| Executor **in a subprocess** (JSON-lines protocol) | done |
| Chromium profile lock (one profile = one lock, queue on busy) | done |
| Policy: actor allowlist, **per-agent** domain allowlist, sliding-window rate gate | done |
| First real agent: `security-scan` (allow-listed HTTP fetch, findings artifact) | done |
| Telegram: /task /status /approve /deny /retry /cancel, inline approvals, 64-byte callback ids | done |
| Notification outbox with per-chat rate limiting | done |
| LLM router: two-stage classification, schema validation, self-consistency confidence | done |
| Calibration tool (`agentcal calibrate`) | done |
| Voice: Telegram voice -> ffmpeg -> VAD gate -> whisper.cpp | done |
| Humanizer math (delays, typos, Bezier+overshoot) | done |
| Vision grounding (a11y-first, DPR/scroll conversion) | done |
| OAuth login (loopback + PKCE, Keychain store, transparent refresh) | done |
| Playwright adapter + humanized session (typing plan, hover, vision fallback) | done (CDP mode needs no browser download) |
| `marketing` agent: outlet-aware copy generation, sealed copy artifact, auto-publish | done |
| Marketing copy language: English by default, Japanese for note.com, task intent `language` or an explicit request in the brief wins | done |
| Outlet fan-out: one command -> one task per outlet, `idem_key` suffixed per outlet | done |
| Marketing copy route: OpenRouter `deepseek/deepseek-v4.1-flash-1017` | done; key in Keychain `copywrite_key` |
| Calendar attachments: Drive text + images -> run artifacts -> copy source | done; needs `drive.readonly` (re-run `auth login`) |
| Outlets: X, Medium, LinkedIn (declarative browser steps) | done (selectors and image file inputs need one live calibration) |
| Bluesky outlet: thread composer, cover + ALT on post 1, grapheme limit, no new tabs | done (needs signed-in tab; button labels/URL calibrated via spec) |
| Outlets: Telegraph (HTTP API), Blogger (iframe `execCommand`), Hashnode (GraphQL) | done (Blogger selectors need first-run calibration) |
| Substack outlet: tiptap editor, subtitle, three-click publish with the subscribe-buttons dialog | done (needs signed-in profile; button labels/URL calibrated via spec) |
| Copywrite route over an OpenAI-compatible endpoint (`llm.copywrite_*`) | done; endpoint must be configured |
| `form-outreach` agent: public contact-form discovery, robots/CAPTCHA hard stops, one-copy-per-site ledger | done; **submission is manual by design** |
| Candidate pool: seeds + local file + logged-in GeminiChat (no paid search API), TTL/daily budget, idempotent runs | done |
| CDP-rendered fallback for SPA contact forms (read-only evaluate, profile lock, tab closed) | done |
| Hashnode outlet | implemented; **blocked by provider** - free API retired 2026-05-13, Pro plan required |
| `comment-reply` agent: browser comment collection, drafted replies, human gate, then post | done; **selectors are initial values needing live calibration** |

Domain allowlists are per agent in `[agents.<name>] domains = [...]`; an agent without that section falls back to
`[policy].allowed_domains` (empty = deny). `security-scan` and `x-publisher` therefore cannot borrow each other's scope.

`form-outreach` never posts a form. It reads public pages of allow-listed domains (robots.txt and CAPTCHA
are hard stops), stores the discovered form plus prefilled values under `artifacts/forms/<task>/plan.json`,
and records proposals in SQLite with `UNIQUE(domain, copy_hash)`, so the same copy is never proposed to the same
site twice; a domain also gets at most one proposal per `[forms].cooldown_days`. A human submits from the
packet and records it with `agentcal forms submitted <id>`. Each proposal is also pushed once as a Telegram review card
(`/forms`, inline buttons 批准/跳过/已提交) so Telegram stays the intervention console; **批准 only marks the
draft acceptable, it never submits**. `/forms show <id>` displays the copy and prefilled values. CLI and Telegram
write the same `form_submissions` ledger. Posting promotional copy into contact forms at
volume is spam (and often a terms-of-service violation), so there is no unattended submit step.

`comment-reply` is a separate role agent (`[comment-reply].platforms.*` declares URL + CSS selectors).
Medium uses the `medium-reply` strategy instead of hashed CSS classes: it finds the `<pre>` body beside
each `Reply` button, hashes the visible text as a stable comment id, expands the responses panel via
`expand_selector`, and targets the single enabled `ResponseRespondButton` when replying. Blogger and
Bluesky still use generic selectors and need calibration (Bluesky needs a clean post URL, the first
link artifact is a home-page placeholder).
It collects comments from the public article URLs in `artifacts/links/*.json` (or `intent.article_urls`),
writes one `comments-<platform>.json` per platform plus `artifacts/comment-reply/<task>/drafts.json`
plus a readable `review.md`, then **blocks the task** (`human_required`) until a human approves; only
after the gate passes does a `publish` step post replies, and `posted.json` keeps replays from sending
twice. Review with `/comments list` and `/comments show <task_id>`, then approve with
`/approve <task_id>` (the blocked Telegram card also has a 批准 button; the resumed run restarts within
about 90 seconds). It shares the Chrome profile lock with `marketing`, so publishing and replying can
never race. `auto_approve = true` is an explicit opt-in; the default is always draft + approval.

`prospect-reply` is a separate role agent for **external** question discovery (plan:
`docs/plans/2026-11-28-prospect-reply-agent.md`). M1 has **no publish step**: it reads the
`reply_candidates` pool, qualifies each URL by intent/relevance, drafts an answer-first reply that
only cites facts from `config/products/<id>.claims.md`, and blocks for human approval. A product
mention must carry the configured disclosure sentence and at least one claim id; the gate writes
`artifacts/prospect-reply/<task>/drafts.json` + `review.md`. Refresh the pool with
`agentcal prospects collect <product>` (seeds / local file / logged-in GeminiChat, TTL + daily
budget via `source_runs`), review with `/prospects list|show <task_id>|skip <候选id>` in Telegram,
and one thread is stored at most once per product (`UNIQUE(product, domain, thread_id)`). The
Gemini source is budgeted and idempotent; M2 will add a gated publish step for calibrated platforms.

CDP mode needs a Chrome that actually listens on `[browser].cdp_endpoint` (default `127.0.0.1:9222`).
A normal Chrome connected through the BrowserSkill extension does **not** expose a CDP port. Start a
separate, isolated Chrome for AgentCal so it never disturbs the extension-connected one (or another
OpenCode):

```bash
open -na "Google Chrome" --args \
  --user-data-dir="$HOME/.agentcal-chrome-cdp" \
  --remote-debugging-port=9222 --no-first-run --no-default-browser-check
curl -s http://127.0.0.1:9222/json/version   # should print a Browser version
```

That profile starts unauthenticated: log into Medium/Blogger there once before the first run.
Chrome >= 136 refuses remote debugging on the default user-data-dir, so the separate directory is
required, not optional.

Discovery now runs in two stages. `agentcal forms collect` (also a TTL-gated supervisor phase) refreshes
`form_candidates` from configured sources: `[forms].seeds`, a local JSON/CSV file, and a single BrowserSkill
session against the user's logged-in GeminiChat (`scripts/gemini_collect.mjs`). Every suggestion is only an
unverified domain: `agentcal forms allow <domain>` adds it to `trusted_domains`, and the Calendar-driven
`Step("collect")` verifies a bounded batch (`verify_per_run`) before anything reaches `plan`. Static HTML is
tried first; when SPA sites hide their forms, a throwaway CDP tab renders the page and extracts form fields
without ever filling or submitting. robots.txt and CAPTCHA remain hard stops in both passes.

A browser agent hitting a host it is not allowed to use asks a human once (`blocked_human`, reason
`new_domain:<host>`); approving writes it to `trusted_domains` **permanently**. Audit and revoke with
`agentcal domains` / `agentcal revoke-domain <host>`, or `/domains` / `/revoke <host>` in Telegram.
Config-declared domains are seeds: revoking those requires editing the config.

Browser note: mode A attaches to the existing Chrome debug instance on `127.0.0.1:9222` (shared, by decision).
A run reuses a tab already on the target host or opens its own; it never takes `pages[0]`, which on a shared
instance can belong to another tool. `playwright install chromium` is only needed for `mode = "persistent"`.

Not implemented / not verified:

- GeminiChat is a human UI driven through the BrowserSkill bridge, not an API: it needs a signed-in
  Chrome, has no SLA, and its answers are unverified input. Set `gemini_instance_id` when several Chrome
  instances are connected; otherwise the first `browsersConnected` entry is used.
- CDP rendering requires Chrome debug on `127.0.0.1:9222` and `playwright`; a missing driver degrades
  to static HTML discovery and records `renderer_unavailable` instead of failing the run.
- No search provider other than the local sources above; no automated form submission.
- `dev` agent: deferred by decision on 2026-11-19; marketing and outlets came first.
- Multi-account profiles (decision D6: single profile).
- Live runs against a third-party site: the driver and outlets are exercised through a fake page and a local HTTP stub. Medium's draft-to-publish path, the X thread composer, dev.to's title/body/tags/cover fill and note's draft save were smoke-tested against real signed-in accounts; dev.to and note publish clicks were not re-executed (both publish immediately). X/LinkedIn media file-input selectors remain best-effort.
- Drive attachments: an existing OAuth token predates `drive.readonly`; reissue it with `auth login` before a task with attachments can run.

## Quickstart (offline, no Google or Telegram needed)

```bash
export PYTHONPATH=src
export AGENTCAL_VAULT_HEX=$(python3 -c "print('11'*32)")
export AGENTCAL_HMAC_HEX=$(python3 -c "print('22'*32)")

cp config/agentcal.example.toml config/agentcal.toml
python3 -m agentcal --config config/agentcal.toml init-db
python3 -m agentcal --config config/agentcal.toml add-task "smoke test task"
python3 -m agentcal --config config/agentcal.toml tick --once --offline
python3 -m agentcal --config config/agentcal.toml status
```

A real scan against an allow-listed host:

```bash
python3 -m agentcal --config config/agentcal.toml \
  add-task "scan http://127.0.0.1:8080/" --agent security-scan
python3 -m agentcal --config config/agentcal.toml tick --once --offline
cat artifacts/run_*/scan-*.json
```

## Commands

| Command | Purpose |
|---|---|
| `init-db` | create/migrate `agentcal.db` |
| `add-task TEXT [--agent NAME] [--outlet NAME] [--target URL] [--due ISO] [--language CODE]` | enqueue a task locally |
| `tick --once [--offline] [--local] [--llm]` | one supervisor cycle (poll -> apply -> execute -> project -> notify) |
| `serve [--offline] [--llm] [--poll-timeout N]` | long-running loop |
| `status` | task states, pending approvals, outbox sizes |
| `clean-notices [--since ISO] [--yes]` | delete `[Agent] 自动重试` calendar notices (dry-run by default) |
| `approve/deny/retry TASK_ID` | human decisions |
| `calibrate labels.jsonl --llm` | accuracy per confidence bucket + suggested thresholds |
| `auth login/status` | Google OAuth (loopback + PKCE); token stored in Keychain |
| `forms list/show/approve/skip/submitted/suppress` | review discovered contact forms and record human submissions |
| `forms collect [--force]`, `forms allow <domain>` | refresh candidate domains; trust a suggested domain |
| `/forms ...` (Telegram) | list proposals, show copy/values, approve/skip/record a human submission |
| `selfheal list/show [--llm]` | inspect repair ledger rows |
| `selfheal run [--limit N] [--llm]` | diagnose one new failure group manually |
| `selfheal decide <id> a\|b\|c [--instruction TEXT] [--llm]` | approve commit/reschedule or give a new direction |
| `/heal [list\|<id> <指示>]` (Telegram) | review repairs or steer a failed/awaiting one |

## Environment

| Variable | Required for |
|---|---|
| `AGENTCAL_VAULT_HEX`, `AGENTCAL_HMAC_HEX` | always (or store both in Keychain, service `agentcal`) |
| `AGENTCAL_ACCESS_TOKEN` | calendar polling without OAuth (temporary; prefer `auth login`) |
| `AGENTCAL_TELEGRAM_TOKEN` | Telegram control plane |
| `AGENTCAL_LLM_BASE` | LLM router (Ollama-compatible, default `http://127.0.0.1:11434`) |
| `AGENTCAL_COPYWRITE_KEY` | marketing copy endpoint auth (else Keychain `copywrite_key`) |
| `AGENTCAL_WHISPER_MODEL` | voice intake (requires `whisper-cli` and `ffmpeg`) |

Keychain setup:

```bash
security add-generic-password -s agentcal -a vault -w <hex-32-bytes>
security add-generic-password -s agentcal -a hmac  -w <hex-32-bytes>
security add-generic-password -s agentcal -a copywrite_key -w <openrouter-api-key>
```

## Layout

```
src/agentcal/
  clock.py config.py db.py migrations/         # foundation
  envelope.py policy.py vault.py secrets.py
  calendar_client.py poller.py projector.py
  fsm.py scheduler.py executor.py supervisor.py notifier.py telegram.py
  attachments.py                               # Drive files -> run artifacts
  forms.py                                     # contact-form discovery + one-copy-per-site ledger
  runner/     protocol.py worker.py rpc.py     # subprocess isolation
  agents/     noop.py security_scan.py marketing.py campaign.py form_outreach.py comment_reply.py  # role registry
  agents/outlets/  declarative.py bluesky.py blogger.py telegraph.py hashnode.py devto.py note.py substack.py
  llm/        router.py copywrite.py schemas.py calibrate.py
  browser/    profile.py humanizer.py grounding.py vision.py
  selfheal.py                                  # failure monitor -> LLM patch -> tests -> A/B/C
  voice.py cli.py
tests/                                          # 531 tests
docs/adr/                                       # 0001 truth source, 0002 envelope, 0003 CDP
```

## Tests

```bash
PYTHONPATH=src:. python3 -m unittest discover -s tests -t .
```

Acceptance mapping: T1 `test_poller`, T2 `test_fsm`, T3 `test_projection`, T4 `test_poller`,
T5/T7/T9 `test_acceptance_m1`, T6 `test_missed`, T8 `test_llm_router`, T10 `test_telegram`.
