# Agent Adapter: Google Gemini App (`gemini_app`)

- **Canonical ID & Aliases**: `gemini_app` (`gemini`, `gemini-app`) | **Adapter**: `references/agents/gemini-app.md`
- **Spec Revision & State Schema**: `trigger-v1.7-r2` | `gemini-v1.7.2` (wire protocol `agent-dispatch/v1` unchanged)
- **Status & Roles**: `active` — primary initiator (`from: gemini_app`) + initiating-session receipt-loop receiver (`to: gemini_app`); legacy global fixed listener retired.
- **Verification Basis**: Official Google docs (`18745518`, `17094710`) and empirical macOS desktop tests (non-US personal account). Pre-refactor `v1.7` observations (3-poll Fast-Path smoke test, multi-round Fast-Path captures, one Stage 1 timeout -> Stage 2 mount -> Stage 3 teardown & read-back clean) are kept separate from `trigger-v1.7-r2` static review and pending full live `G1–G11` acceptance.

## 1. Outbound Dispatch, Capability Matrix & Watcher Lifecycle (`trigger-v1.7-r2`)

### 1.1 Outbound Send, Send Evidence & Orthogonal Authorization

- **Send Gate & Verified Send Evidence**: Call `gmail:send_message` (1 email per call; `body` only for plain-text peers). The client's send confirmation card requires manual user click (cannot be bypassed). Mark a round verified `sent` **only** via `inbound-triggers.md §1.1` Gate C: (1) **Immutable-ID Fast Path** (returned server `message_id`, excluding `SAVED_AS_DRAFT`/`sent: false`, bound in session state to sender, recipient, exact subject without `[receipt]`, all 9 fields including `mode`, and request digest—bare `sent=true` or bare ID is insufficient), OR (2) **Unique Full-Text `in:sent` Read-Back** (`gmail:get_message(messageFormat="PLAIN_TEXT")` verifying `SENT` label, addresses, subject, all 9 fields, and ledger consistency).
- **Nonce & Retry**: Append a 6-char lowercase hex nonce to outbound `request_id` (`^[a-z0-9_]{1,64}$`; correlation only, never cryptographic proof). On uncertain outcome, read `in:sent` in full before retrying; reuse `request_id` only on a true retry of an unsent request, and mint a fresh one per `mode: followup` round.
- **Review Mode**: Default `read-only` (findings/suggestions only; zero formal writes, remote sync, cards, or auto-teardown). `auto-revise` requires explicit dispatch-time whitelist locking (1) local files/directories, (2) trusted local self-tests (plus any pre-specified repair rules independently decidable from trusted local evidence), and (3) optional exact remote skill name.
- **Orthogonal `source_trust` vs. Scoped `user_action_auth`**:
  - **`source_trust`** (`correlated_only` | `source_verified`) is immutable per receipt. Current Gmail MCP lacks DKIM/SPF, so receipts default to **`correlated_only`**. Trusted user confirmation **never** upgrades `correlated_only` to `source_verified`.
  - **`user_action_auth`** records explicit operator authorization in the trusted session bound to exact `(task_generation, round, expected_request_id, message_id, digest)` and enumerated action(s): `apply_edits | run_selftest | sync_remote | teardown_owned_listener | send_followup | confirm_approved_closure | prepare_closure_notice_card | cancel_task`.
  - **Zero implicit side-effect authority**: Confirming `apply_edits` never grants `sync_remote`, `send_followup`, or `teardown_owned_listener`. `confirm_approved_closure` alone records approved closure intent; listener cleanup requires explicit `teardown_owned_listener` and popping `closure-notice` requires explicit `prepare_closure_notice_card` (or an explicit informed composite grant naming approved closure + owned listener cleanup + notice-card preparation; card pop never equals actual send). `cancel_task` records cancellation and includes `teardown_owned_listener` **only** for this session's verified owned `listener_id` (halting at manual cleanup if ownership is unverified or `unverified_no_schedules_tool`/`list_failed`). Missing required scope or ownership halts at manual resolution with zero cleanup and zero cards.
- **Google Drive Markdown**: Preserve raw UTF-8 bytes, `text/markdown` MIME, and existing `fileId` (never convert to Google Docs or duplicate; output a chat patch if lossless in-place update fails).

### 1.2 Host Capability Matrix (Re-Evaluated at Dispatch, Follow-Up & Recovery)

Load `references/inbound-triggers.md` before starting **any** watcher. Deduplicate and verify ownership on **`(peer_email, task_slug)`**. Never run Stage 1 Fast-Path concurrently with an active Stage 2 fallback listener. Re-evaluate verified capabilities at every dispatch, follow-up, and recovery (a missing subagent tool on a later round does **not** prove an earlier round's poller stopped—fail closed if unverified):

| Verified Capabilities | Watcher Strategy | Unattended `P4`/`P5` Allowed? |
| :--- | :--- | :--- |
| **Gmail read/send + Subagent + bounded sleep + `schedules:*`** | Stage 1 Fast-Path -> Stage 2 Fallback on timeout/error -> Stage 3 Teardown + capability re-entry | Only if `source_verified` + verified ownership + operator-confirmed single session |
| **Gmail + Subagent + bounded sleep, NO `schedules:*`** | Stage 1 Fast-Path (`listener_cleanup_state = unverified_no_schedules_tool`); on timeout require manual checking | **No** (schedule ownership unverifiable; read-only / trusted manual resolution; never claim zero schedules) |
| **Gmail + `schedules:*`, NO Subagent (or no Gmail read / bounded sleep)** | Skip Stage 1; enter Stage 2 under explicit `no_poller` precondition; follow-ups tear down old `listener_id` then create fresh Stage 2 listener | Only if `source_verified` + verified zero prior pollers + sole active schedule + operator-confirmed single session |
| **Gmail only** | Dispatch and notify user immediately that manual receipt checking is required (`unverified_no_schedules_tool`) | **No** |
| **Tool error / unknown (`list_failed` / `unknown`)** | Never assume zero schedules or blind-relaunch; escalate uncertainty to user | **No** (fail closed) |

*Isolation note*: If Stage 1 bounded sleep uses shell/code execution inside the subagent, tool-layer isolation is not strictly zero-exec unless host-enforced; restrict to Gmail read-only + bounded sleep by policy/tool scope, degrading to Stage 2 / manual if unavailable.

### 1.3 Stage 1 — Fast-Path Polling

1. **Pre-Start & Parent Budget Ownership**: Require `task_state == active` and confirmed send (`confirmed_send_utc`, `watch_deadline_utc = confirmed_send_utc + 300s`). When `schedules:*` exists, verify zero `STATUS_ACTIVE` listeners for `(peer_email, task_slug)` via `schedules:list(include_all=true)` (halt on conflict; record `list_failed` and fail closed on error). Parent owns cumulative **`remaining_polls = 5`** (including failed polls across relaunches), **`poller_attempt_generation <= 3`**, and `watch_deadline_utc`.
2. **Launch**: Record best-effort polling intent (`owner_conversation_id`, `task_generation`, `poller_attempt_generation`, `round`, `expected_request_id`, `poller_id=pending`, `remaining_polls`, `watch_deadline_utc`), set `receipt_watch_mode = fast_path`, `watcher_state = fast_path_pending`, `listener_cleanup_state = not_mounted` (or `unverified_no_schedules_tool`), spawn 1 subagent (`inbound-triggers.md §3.1`), and record `poller_id` (`fast_path_running`). If interrupted before recording `poller_id`, set `watcher_state = unknown` and inspect `conversations:list(only_return_subagents=true)` or escalate—never blind-relaunch.
3. **Accounting, Rejections & Transient Errors**: Deduct returned `polls_used` from `remaining_polls`; missing/unreliable accounting conservatively exhausts all remaining polls (forcing Stage 2 / manual) and never relaunches until prior `poller_id` is confirmed terminal.
   - *`CANDIDATE_FOUND` -> P1a rejection*: Add `message_id` to `rejected_message_ids`, confirm prior `poller_id` terminal, re-check `task_state == active`; if `remaining_polls > 0`, `poller_attempt_generation < 3`, and `now < watch_deadline_utc`, relaunch with incremented `poller_attempt_generation` (unchanged `task_generation`) and remaining `remaining_polls` (e.g., attempt 1 used 4 -> attempt 2 gets 1); else Stage 2 / manual.
   - *Transient parent refetch / original-check error*: Never bypass P1a and **never** add uncertain `message_id` to `rejected_message_ids`. Retry up to 3 short times in parent within `watch_deadline_utc` (re-checking `task_state == active`); if persistent, confirm poller terminal and hand off to Stage 2 Fallback (without excluding candidate) or manual escalation.
   - *Cancellation*: Set `task_state = cancelled`, record `cancellation_tombstone` covering `(task_generation, poller_attempt_generation, poller_id, mount_attempt_token)`, `closure_notice_state = not_applicable`, round `status = cancelled`. Late callbacks log and ignore—never mounting a fallback.

### 1.4 Stage 2 — Ephemeral Fallback Listener (Check #1, Fresh Create, Check #2)

1. **Precondition**: `task_state == active` AND (current `poller_id` confirmed terminal/cancelled OR `no_poller` capability with verified zero prior pollers).
2. **Check #1**: Run paginated, thread-expanded Gmail search (`from:<peer_email> subject:(DISPATCH "<task_slug>") after:<send_date_minus_1d>`), skipping `already_consumed_message_ids ∪ rejected_message_ids`:
   - *Valid receipt(s) found*: Set `receipt_watch_mode = pre_mount_direct_check`, confirm zero active pollers + `schedules:list` zero active listeners (`not_mounted`) + operator-confirmed single session, and route P1a -> P1b (§2.4 census catches competing receipts) -> P2–P5 without mounting (degrade read-only/manual if `schedules:*` absent/`list_failed`).
   - *Confirmed absence* (clean paginated/expanded scan returning 0): Mount fallback if `schedules:*` available (else manual follow-up).
   - *Transient failure / truncation*: Log uncertainty (never claim confirmed absence); mount Stage 2 if `schedules:*` available and require clean Check #2 to clear (or alert user immediately if `schedules:*` absent).
3. **Fresh Mount (Never Cross-Round `schedules:resume`)**:
   - Check `schedules:list(include_all=true)` (`task_state == active`): halt on another session's `STATUS_ACTIVE`; `list_failed` fails closed. If this session owns a prior-round `STATUS_PAUSED` schedule, **never attempt to mutate `on_trigger_prompt` and call `schedules:resume`** (no verified `schedules:update` tool)—best-effort `schedules:delete` it (noting any paused remnant honestly if delete fails) and always create fresh.
   - **Pre-Mount Spec Digest Read-Back**: Read back installed `references/agents/gemini-app.md` and `references/inbound-triggers.md` via `get_skill_resources`, verify both match `trigger-v1.7-r2` / `gemini-v1.7.2`, and compute `gemini_app_sha256` & `inbound_triggers_sha256` (abort & escalate if missing/stale/mismatched).
   - Generate unique `mount_attempt_token`, record `fallback_mount_intent` (5 mount-binding fields), set `watcher_state = fallback_mount_pending` and `catch_up_state = pending`, and call `schedules:create_email_based` with `inbound-triggers.md §3.2` (embedding 5 mount-binding + 3 spec-binding fields).
   - **Post-Create Read-Back & Mid-Create Cancellation**: Immediately call `schedules:list(include_all=true)` and re-check `task_state == active` + `(task_generation, mount_attempt_token)` BEFORE committing `fallback_active`. If tombstoned mid-create, stop **only** the schedule carrying all 5 exact mount-binding fields (`delete`, fallback `pause`, read-back, escalate `unknown`). Otherwise verify sole `STATUS_ACTIVE` match on all 8 fields and commit `listener_id`, `fallback_listener`, `fallback_active`, `listener_cleanup_state = active`.
   - **Interrupted Create**: Read back `schedules:list(include_all=true)`, honor any tombstone, and adopt **only one** schedule matching all 5 mount-binding fields (then run Check #2); halt & escalate on ambiguity/multiples—never blindly create another.
   - **Honest Concurrency Limit**: Seeing 1 active row at one instant cannot rule out another session's in-flight `create` or running Fast-Path poller; automated side effects require an operator-confirmed single initiating session.
4. **Check #2 (Gmail as Persistent Source, Not Action Ledger)**:
   - Run full paginated, thread-expanded search (`from:<peer_email> subject:(DISPATCH "<task_slug>") after:<send_date_minus_1d>`, **no upper `ownership_commit_utc` cutoff**), skipping `already_consumed_message_ids ∪ rejected_message_ids` and active-session `round_records` already in `{awaiting_user, completed}` (lost context stops safely at read-only redisplay, zero repeated effects).
   - Apply the Round-Level Effect Admission Gate (§2.4) across all collected valid receipts before any side effect.
   - **Never mark `catch_up_state = done`** on truncated pagination, transient refetch error, or temporary concurrent `in_progress` skip. On incomplete scan or transient error (especially after Stage 1 `CANDIDATE_FOUND`/`POLL_ERROR`), **retain `catch_up_state = pending` AND immediately alert the user** (`Gmail Monitor` never wakes for already-arrived mail). Mark `done` only when all collected candidates are settled (`rejected_message_ids`, `awaiting_user`, `completed`, `conflict`, or escalated).

### 1.5 Stage 3 — Follow-Up Handoff, Teardown & Watcher Re-Entry (`next_round <= 5`)

1. **`pending_teardown`**: Re-check `task_state == active`, re-evaluate Host Capability Matrix, record round `N`'s `followup_handoff_state = pending_teardown` with `next_round`, `next_task_generation`, and `fixed_next_request_id` (fresh 6-char nonce) BEFORE teardown. If fallback `listener_id` is mounted, delete (fallback pause) **only** this session's `listener_id` and read back via `schedules:list(include_all=true)` BEFORE popping the card (if failed/unknown: set `listener_cleanup_state = failed`/`unknown`, `blocked_stage = post_write_halt`, report pending `listener_id`, and **halt—block both send card and new poller**).
2. **`pending_card` -> `card_in_flight`**: Once old fallback is stopped (or `not_mounted`), set `pending_card`, then **BEFORE calling `gmail:send_message`** set `confirm_card_state = in_flight`, `next_round_sent_state = awaiting_confirmation`, `followup_handoff_state = card_in_flight`, and pop 1 `delta-followup` card (`reply-once`, `fixed_next_request_id`). Explicit user cancel -> set `cancelled_by_user` and round `N` `status = completed` (do NOT create round `N+1` or enter Follow-Up Recovery). Uncertain -> `unknown` and escalate (absent `SENT` never authorizes a second card).
3. **Confirmed Send -> Preserve Round `N` -> Start Round `N+1` Watcher -> Finalize Round `N`**: On verified send (§1.1), set round `N` `popped`/`sent`/`sent_pending_watcher` (**keeping round `N` `status = in_progress`**); initialize round `N+1` record in `round_records` (`status = none`, `poller_attempt_generation = 0`, `remaining_polls = 5`, `catch_up_state = not_applicable`, `rejected_message_ids = []`); launch capability-appropriate watcher for round `N+1`; **only after** round `N+1` watcher is verified started (`fast_path_running` / `fallback_active`) OR `manual_required`, finalize round `N` (`followup_handoff_state = completed`, `status = completed`).

### 1.6 Terminal Closure, Teardown & One-Way `closure-notice`

- **Keep Active Fallback Listener Active** on P1a/P1b halts, all `correlated_only` (P2), all `read-only` including `approved` (P3), and `unverified_no_schedules_tool`/`list_failed` (keep `not_mounted` unmounted).
- **Permitted Teardown (3 Cases)**: (1) Stage 3 follow-up advance; (2) `source_verified` terminal receipt passing P1b (`auto-revise` `approved`, Round 5 consumed without Round 6, or non-review single-hop `reply-once`); (3) explicit scoped user closure (`confirm_approved_closure` + `teardown_owned_listener`) or `cancel_task` in trusted session. Delete (fallback pause) **only** this session's recorded `listener_id` + read-back via `schedules:list(include_all=true)` (`not_mounted` with `schedules:*` confirms zero active listeners; `unverified_no_schedules_tool`/`list_failed` requires trusted manual resolution).
- **Ordering**: Record `terminal_closure_intent = pending` (keeping `task_state = active`) BEFORE teardown/zero-listener read-back. Set `closure_notice_state = pending` + fixed `request_id` **strictly** when formally confirmed `approved` review closure AND notice-card preparation is authorized (`source_verified` P5 or explicit `prepare_closure_notice_card`/informed composite grant; if `confirm_approved_closure` was granted without notice authorization, halt after authorized cleanup without popping a card; set `not_applicable` for cancellation, non-review receipts, and Round 5 open items). After teardown/read-back, set `awaiting_confirmation` before `gmail:send_message` and pop 1 `closure-notice` card (`assets/templates/task-payloads.md §4`, `reply_policy: no-reply`, never starting a watcher). Finalize `terminal_closure_intent = completed`, `task_state = closed`, and round `status = completed` **only after** durable teardown/read-back AND `closure_notice_state in {sent, skipped_by_user, not_applicable}`.

## 2. Entrypoints, State Schema, Pre-Gate Recovery & P1–P5 Execution

### 2.1 Honest Persistence Boundary & Compact State Schema (`gemini-v1.7.2`)

Gemini App has **no built-in atomic ledger store**—in-session state is volatile context, and **Gmail is a persistent receipt/sent-mail source, never an action ledger** (cannot prove prior display, user authorization, disk writes, remote syncs, or execution termination). If session context is lost or unreconstructible, **fail closed to read-only redisplay and manual escalation—never repeat side effects on an identical rediscovered receipt**. Always reconcile external truth (`in:sent`, `schedules:list(include_all=true)`, `conversations:list(only_return_subagents=true)`, mounted local file SHA-256 digests) before resuming side effects.

| Scope | Fields | Allowed Values |
| :--- | :--- | :--- |
| **Task** | `task_state`, `cancellation_tombstone`, `terminal_closure_intent` | `active \| cancelled \| closed`; tombstone covers `(task_generation, poller_attempt_generation, poller_id, mount_attempt_token)`; `not_applicable \| pending \| completed` |
| **Watcher** | `receipt_watch_mode`, `watcher_state`, `catch_up_state`, `listener_id`, `poller_id`, `poller_attempt_generation`, `remaining_polls`, `watch_deadline_utc`, `fallback_mount_intent`, `rejected_message_ids`, `already_consumed_message_ids` | `receipt_watch_mode`: `none \| fast_path \| pre_mount_direct_check \| fallback_listener`; `watcher_state`: `none \| fast_path_pending \| fast_path_running \| fallback_mount_pending \| fallback_active \| manual_required \| stopped \| unknown`; `catch_up_state`: `not_applicable \| pending \| done` |
| **Per-round** (`round_records` keyed by `(task_generation, round, expected_request_id)`) | `message_id`, `digest`, `status`, `execution_owner`, `source_trust`, `user_action_auth`, `blocked_stage`, `followup_handoff_state`, + 7 effect stages (`inbound-triggers.md §1.2`) | `status`: `none \| awaiting_user \| in_progress \| completed \| cancelled \| conflict`; `blocked_stage`: `none \| no_write_halt \| post_write_halt`; `followup_handoff_state`: `none \| pending_teardown \| pending_card \| card_in_flight \| sent_pending_watcher \| completed \| cancelled_by_user \| unknown` (plus `next_round`, `next_task_generation`, `fixed_next_request_id`) |

### 2.2 Three Strictly Separated Entrypoints

All entrypoints check `task_state == active` first; late wakes/callbacks after `cancelled`/`closed` log and ignore (never reopening):

1. **Trusted Manual Session Resume** (user prompts trusted session, no untrusted inbound trigger): Runs Pre-Gate Recovery (§2.3) on already-authorized persisted intents OR executes scoped trusted-manual exits from `awaiting_user` / `blocked_stage` (§2.5).
2. **Fast-Path Subagent Control Callbacks**: Verify active `(owner_conversation_id, task_generation, poller_attempt_generation, poller_id, round, expected_request_id)` + confirmed poller terminal state (ignore stale/cancelled). `TIMEOUT_NO_MATCH` / `POLL_ERROR` route **directly to Stage 2** (§1.4), never receipt P1a; `CANDIDATE_FOUND` re-fetches raw `PLAIN_TEXT` in parent (§1.3) and enters Entrypoint 3 (P1a).
3. **Inbound Mail / Candidate Admission (P1a → P1b)**:
   - **P1a**: Verify fallback spec integrity (`inbound-triggers.md §3.2`), allowlisted sender, no suspicious flags, Gate B top-9 full-value check, `kind: receipt`, Gate C original verification + 5-way match. Any failure or `kind: request` halts immediately with **zero side effects** (keeps listener active; **never** triggers Pre-Gate Recovery).
   - **P1b**: Run Pre-Gate Recovery (§2.3) ahead of normal ownership **only** when P1a matched the **exact previously authorized pending round** `(task_generation, round, expected_request_id)` AND external evidence (`schedules:list`, `in:sent`, `conversations:list`) is reconciled. Else verify mode-aware ownership (degrade read-only on `unverified_no_schedules_tool`/`list_failed`/conflict) and pass the Round-Level Effect Admission Gate (§2.4).

### 2.3 Exhaustive Pre-Gate Recovery (Strictly While `task_state == active`)

Re-evaluate Host Capability Matrix and reconcile `schedules:list(include_all=true)`, `in:sent`, and `conversations:list(only_return_subagents=true)`:

- **Terminal-Closure Recovery (`terminal_closure_intent == pending`)**:
  1. Confirm recorded `listener_id` stopped via `schedules:list` (or finish delete/pause + read-back), or confirm zero active listeners under `not_mounted` when `schedules:*` exists (require user confirmation under `unverified_no_schedules_tool`/`list_failed`).
  2. Branch exhaustively on `closure_notice_state`:
     - `pending` (only when notice preparation is authorized per §1.6) -> set `awaiting_confirmation`, pop 1 card with fixed `request_id`.
     - `awaiting_confirmation` | `unknown` -> positive unique bound `in:sent` `PLAIN_TEXT` + `SENT` read-back resolves to `sent` and finalizes below; absent `SENT` or uncertainty halts and escalates (never pop a second card).
     - `sent` | `skipped_by_user` | `not_applicable` -> immediately finalize `terminal_closure_intent = completed`, `task_state = closed`, round `status = completed` without popping any card.
- **Follow-Up Recovery (`followup_handoff_state in {pending_teardown, pending_card, card_in_flight, sent_pending_watcher}`; never Round 1 or `cancelled_by_user`)**:
  - Verify ownership, prior artifacts, and stopped old `listener_id` (if any):
    - `pending_teardown` -> finish teardown + read-back (halt on failure/unknown) -> `pending_card`.
    - `pending_card` -> check `in:sent` first; if confirmed unsent, set `card_in_flight` and pop 1 card with `fixed_next_request_id`.
    - `card_in_flight` | `unknown` -> positive unique bound `in:sent` `PLAIN_TEXT` + `SENT` read-back resolves to `sent_pending_watcher` (initializing round `N+1` record if not yet created) and continues below; absent `SENT` or uncertainty halts and escalates (never pop a second card).
    - `sent_pending_watcher` -> check `conversations:list` & `schedules:list` to avoid duplicates; ensure round `N+1` record exists, start capability-appropriate watcher (or `manual_required`), and finalize round `N` (`completed`).

### 2.4 Unified Round-Level Effect Admission Gate & Competing-Receipt Guard

Enforced **before any side effect** (`P4`, `P5`, or narrow `P2` local-evidence repairs) across ALL entrypoints:

1. **Catch-Up Precedence**: While `watcher_state == fallback_active` and `catch_up_state == pending`, ordinary fallback wakes MUST NOT run side effects—complete Check #2 first or display read-only.
2. **Paginated + Thread-Expanded Census**: Inspect all currently present unexcluded valid receipts for `(task_generation, round, expected_request_id)`: `> 1` distinct valid `(message_id, digest)` -> `status = conflict`, keep listener active, halt with zero effects; incomplete pagination or transient error -> fail closed, retain `catch_up_state = pending` (if in Check #2), alert user immediately.
3. **Late Competing Receipt Check**: Compare any newly admitted receipt's `(message_id, digest)` against the accepted `(message_id, digest)` in `round_records`: identical + `completed` skips idempotently; identical + `in_progress` skips active concurrent run or resumes confirmed same-owner interruption (including `local_write_state == pending` baseline check; escalate if owner `unknown`); different `(message_id, digest)` after execution started/completed -> set `conflict`, halt future effects, report honestly, and **never claim prior effects can be undone** (`closed`/`cancelled` tasks log anomaly only, never reopen).

### 2.5 P2–P5 Execution & Trusted-Manual Exits

- **P2 (`correlated_only`)**: Read-only display / isolated staging patch, `source_trust = correlated_only`, `status = awaiting_user`, keep listener active (`not_mounted` stays unmounted). Narrow `auto-revise` exception: pre-specified repairs independently decidable from trusted local evidence run under `in_progress` behind the full effect fence (`baseline_digest`/`expected_digest` + `selftest_state`), then return to `awaiting_user` (still zero unrelated writes, remote sync, closure, teardown, or cards).
- **P3 (`source_verified` + `read-only` or missing review verdict)**: Read-only display, `awaiting_user`, keep listener active.
- **P4 (`source_verified` + `auto-revise` + `changes_requested` + `current_round < 5`)**: Unmounted/unwritable/ambiguous -> `blocked_stage = no_write_halt`, `awaiting_user`, read-only patch, zero permission prompts, keep listener active. Else `in_progress` -> `inbound-triggers.md §1.2` stages -> Stage 3 (§1.5); failed self-test / remote sync / teardown records `blocked_stage = post_write_halt` and halts.
- **P5 (`source_verified` Terminal Closure)**: No local folder mount/write required; execute §1.6.
- **Trusted-Manual Exits (Entrypoint 1)**:
  - *From `awaiting_user`* (P2, P3, `no_write_halt`): Require explicit scoped `user_action_auth` (§1.1) for exact `(round, message_id, digest)` while keeping `source_trust` unchanged; execute strictly the explicitly authorized actions (halting with zero cleanup/cards on missing scope or unverified ownership).
  - *From `blocked_stage = post_write_halt`*: Reconcile disk SHA-256 against `expected_digest`, preserve landed `local_write_state = done` (no repeated writes), require passing `selftest_state` after fixing failure (**never skip failed self-tests**), and continue strictly from the first explicitly authorized incomplete step.

### 2.6 Official Platform Rules & Empirical Boundaries

- `Email with Gemini` (`gemini@google.com`): eligible US personal accounts only, owner-direct Gmail only, new standalone task per follow-up (`support.google.com/gemini/answer/18745518`).
- `Gmail Monitor`: conversation-bound, ~10–15 min coalescing cooldown, globally manageable in `Scheduled` sidebar (`support.google.com/gemini/answer/17094710`).
- **Fast-Path Subagent**: +4–6s per-poll overhead measured on 3-poll smoke test with automatic parent wakeup; capped at 5 cumulative polls and ~5-min cooperative deadline.

## 3. Shared Parsing, Subagent Naming & Canonicalized Paths

- Enforce `inbound-triggers.md §1.1` Gates A–D with `to == gemini_app`.
- Background analysis subagents: `mode: new` halts on `<task_slug>` collision; `mode: followup` inspects `conversations:list(only_return_subagents=true)` and reuses only on a unique `<task_slug>` match (halt on 0 or >1).
- Canonicalize paths (`..`, `.`) before access. Unmounted fallback to Google Drive is permitted read-only only for subpaths strictly inside a configured cloud-synced root; out-of-bounds paths (`~/projects/...`) degrade read-only with zero permission prompts and zero blind searches. Explicit Drive links are read-only within authorized scope after P1a passes.
