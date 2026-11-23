# AgentCal

A local-first, privacy-focused AI Agent platform driven purely by Google Calendar. Built for geeks who want robust multi-agent orchestration (SLMs/LLMs hybrid) without complex web UIs. Features extreme anti-bot humanized browser automation and uses Telegram as an out-of-band intervention console.

## Status: MVP (M0-M3) implemented

Design baseline: `AgentCal 平台架构设计方案 v4.0.md` in the project root (one level up, next to the v3.0 PDF).
365 tests, stdlib `unittest`, no network required for the suite.

Calendar items carry an `ac` marker. Intake accepts `[ac]`, `(ac)`, `ac:`, `ac)`, `【ac】` and similar
forms, strips it from the task title, and projection rewrites the summary to the canonical `ac: <title>`.

Agents are split by business role (`marketing`, `security-scan`, `noop`). Publishing targets
(X, Bluesky, Medium, LinkedIn, Blogger, Telegraph, Hashnode, dev.to, note, Substack) are **outlets** - tools a
role agent uses, not agents themselves. X and Bluesky publish a thread when the copy separates posts with
`---`. One task targets exactly one outlet so a retry never republishes a platform that already
succeeded.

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
| Hashnode outlet | implemented; **blocked by provider** - free API retired 2026-05-13, Pro plan required |

Domain allowlists are per agent in `[agents.<name>] domains = [...]`; an agent without that section falls back to
`[policy].allowed_domains` (empty = deny). `security-scan` and `x-publisher` therefore cannot borrow each other's scope.

A browser agent hitting a host it is not allowed to use asks a human once (`blocked_human`, reason
`new_domain:<host>`); approving writes it to `trusted_domains` **permanently**. Audit and revoke with
`agentcal domains` / `agentcal revoke-domain <host>`, or `/domains` / `/revoke <host>` in Telegram.
Config-declared domains are seeds: revoking those requires editing the config.

Browser note: mode A attaches to the existing Chrome debug instance on `127.0.0.1:9222` (shared, by decision).
A run reuses a tab already on the target host or opens its own; it never takes `pages[0]`, which on a shared
instance can belong to another tool. `playwright install chromium` is only needed for `mode = "persistent"`.

Not implemented / not verified:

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
| `approve/deny/retry TASK_ID` | human decisions |
| `calibrate labels.jsonl --llm` | accuracy per confidence bucket + suggested thresholds |
| `auth login/status` | Google OAuth (loopback + PKCE); token stored in Keychain |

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
  runner/     protocol.py worker.py rpc.py     # subprocess isolation
  agents/     noop.py security_scan.py marketing.py   # role registry
  agents/outlets/  declarative.py bluesky.py blogger.py telegraph.py hashnode.py devto.py note.py substack.py
  llm/        router.py copywrite.py schemas.py calibrate.py
  browser/    profile.py humanizer.py grounding.py vision.py
  voice.py cli.py
tests/                                          # 365 tests
docs/adr/                                       # 0001 truth source, 0002 envelope, 0003 CDP
```

## Tests

```bash
PYTHONPATH=src:. python3 -m unittest discover -s tests -t .
```

Acceptance mapping: T1 `test_poller`, T2 `test_fsm`, T3 `test_projection`, T4 `test_poller`,
T5/T7/T9 `test_acceptance_m1`, T6 `test_missed`, T8 `test_llm_router`, T10 `test_telegram`.
