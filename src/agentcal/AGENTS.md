# src/agentcal

## OVERVIEW
Runtime package (score 15): intake -> commands -> scheduler -> FSM -> executor -> agents. Read the root file first; this file holds the package-wide state, error, and policy contracts.

## WHERE TO LOOK
| Concern | Modules |
|---|---|
| Foundation (config, DB, time, crypto) | config.py, db.py, clock.py, vault.py, secrets.py |
| Signed intake | envelope.py (HMAC, 3-region description), calendar_client.py, poller.py |
| Authorization | policy.py (owner/signature, per-agent domains, RateGate), auth.py (OAuth PKCE + Keychain) |
| State and scheduling | fsm.py, scheduler.py, supervisor.py |
| Execution | executor.py (journal, steps, artifacts), runner/ |
| Calendar attachments | attachments.py (Drive download -> run artifacts) |
| Projection out | projector.py (colorId + run log), notifier.py, telegram.py |
| Agents | agents/__init__.py REGISTRY (roles), agents/outlets/ (publishing targets) |
| Intent routing and voice | llm/router.py, llm/schemas.py, voice.py |
| Commands/entry | cli.py, __main__.py |

## STATE CONTRACT
Task states: `pending | claimed | running | blocked_human | success | failed | canceled`.
Run states: `leased | running | blocked | succeeded | failed | orphaned`.
- At most one active run per task: partial unique index `ux_tasks_active_run`.
- `claim` is a CAS on `state='pending' AND not_before<=now`; attempt increments at claim time.
- `transient` failure retries with backoff 30/120/480 s while `attempt < max_attempts`; otherwise the task fails.
- `human_required` / `unknown_side_effect` -> `blocked_human` + approval (TTL 86400 s).
- A time-based refusal is the exception: any agent may raise `AgentError("human_required", "defer:retry_after_s=N:<reason>")` (`publish_blocked:retry_after_s=N` is the pre-rename alias). The executor calls `Fsm.defer`, which requeues the same task at `not_before=now+N`, keeps its attempt, and enqueues a `retry_notice` projection. The projector inserts an `[Agent]`-labelled event on `core.notice_calendar_id` (empty -> the intake `calendar_id`, so everything the agent schedules sits on the AgentCal calendar) whose description carries `[agentcal:retry-notice]`; the poller skips that marker, so a notice is never ingested as a new task.
- Approve resumes the blocked run when it still exists, else requeues; deny -> `canceled`; `retry` resets attempt to 0 for failed/canceled/blocked.
- Reconcile on every tick: expire approvals, turn expired leases into `orphaned`, and block as `unknown_side_effect` only when a `publish` step already started/finished; otherwise retry or fail.
- Missed tasks (`pending`, `attempt=0`, past `due_at + grace_s`) follow `missed_policy`: `run_late` requeues, `ask` blocks. A deferred task keeps `attempt>=1`, so a long quota wait is never treated as a miss.
- A deferred retry reuses the sealed copy and the saved draft: the draft already holds the body and its image, so typing and media upload are skipped until publish.
- A changed calendar event whose **content** changed and whose start is in the past never re-runs once ingested: the poller skips it (`skipped_past`, `core.skip_past_reruns`, default true). A **time-only** revision is still ingested so the scheduler can move a still-pending task to the new time (even if that time has just passed); first-time ingestion of a past event follows `missed_policy`.

## CONVENTIONS
- Error classes are a closed vocabulary: `transient | policy | human_required | unknown_side_effect`. Agents raise `AgentError(error_class, message)`; the worker converts anything else to `transient`.
- All task writes go through `Fsm` inside `db.tx`; enqueue projection and notification rows in the same transaction.
- Calendar input is untrusted: verify HMAC when PARAMS exist, require the owner/calendar organizer, and reject cancelled events before creating a task.
- Domains bind to the executor unit: a role agent uses `[agents.<name>].domains`, a marketing task uses only its own `[outlets.<name>].domains` (never the union); DB `trusted_domains` are permanent approvals written on `approve` for `new_domain:<host>`.
- Marketing fans out at task creation: one command with N outlets materialises N tasks (`idem_key` suffixed `:<outlet>`), so a retry cannot republish a succeeded platform.
- Calendar revisions are compared on content (title, prompt, attachments, outlets, language), never on `updated`: an identical re-edit skips outlets whose prior task is pending/claimed/running/success/blocked_human.
- Generated copy is sealed once under `artifacts/copy/<task>-<outlet>.json` and reused by retries; publish steps are marked `publish` so the unknown-side-effect guard stays armed.
- Attachments are downloaded by the parent into `artifacts/<run_id>/attachments` before the worker starts; the worker only sees `source_text` and image paths, never Drive ids or tokens.
- Calendar titles are canonicalised to `ac: <title>`: the poller strips any accepted marker variant, the projector rewrites the summary, and `settings`/task rows never carry the marker.
- The LLM router is optional: the calendar path falls back to `core.default_agent` when the model is unreachable; a Telegram classification error drops only that update.
- Notifications and projections are best-effort outboxes with exponential backoff; they never propagate failure into the FSM.

## ANTI-PATTERNS
- NEVER update `tasks`/`runs` directly from a channel, projector, notifier, or agent.
- NEVER decide state from Telegram replies or any external echo; use local rows only.
- NEVER bypass the policy gate for Telegram commands, voice input, or calendar events.
- NEVER seal plaintext payloads into `intent_enc`; use `Vault.seal`.
- NEVER let an optional integration (LLM, Telegram, calendar, whisper) make the supervisor tick fatal.
