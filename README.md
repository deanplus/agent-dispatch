# agent-dispatch

A unified cross-agent / cross-bot asynchronous communication and task dispatch skill (wire protocol: `agent-dispatch/v1`, repository revision: `v1.7`, Gemini watcher spec: `trigger-v1.7-r2`).

Decouples the **host-neutral 9-field wire envelope & idempotent gates**, **task payload templates**, and **per-agent transport/watcher rules** behind `/agent-dispatch`, `/to-agent <target>`, `/to-dot`, `/to-grok`, `/to-duet`, and `/to-antigravity`.

## Core Protocol Specification (`agent-dispatch/v1`)

1. **Top 9-Field Full-Value Parsing & Subject Symmetry (`references/inbound-triggers.md §1.1`)**
   - Every message starts with 9 contiguous single-valued lines once each with all values, regexes, and enums valid (`protocol: agent-dispatch/v1`, `kind`, `task_slug` `^[a-z0-9_]{1,48}$` no `-`, `request_id` `^[a-z0-9_]{1,64}$` with 6-char hex nonce on outbound requests for correlation only, `in_reply_to`, `from`, `to == <local trusted canonical agent_id>`, `mode`, `reply_policy`). Body prose never overrides headers; quotes, forwards, attachments, and links never self-authorize.
   - Strict subject / H1 symmetry: `[DISPATCH][<task_slug>] <Short title>` for `kind: request` (no `[receipt]`); trailing `[receipt]` mandatory for `kind: receipt`.
2. **Source-Trust Tiering & Gemini `trigger-v1.7-r2` (`references/agents/gemini-app.md`)**
   - Surface `From`, subscription filters, "no warning," and outbound correlation + nonces prove only "I asked"—never cryptographic sender identity.
   - **Dot (`trigger-v1.6`)** retains strict platform positive owner authentication + project allowlist and terminates immediately on valid receipts without a review loop.
   - **Gemini (`trigger-v1.7-r2` / `gemini-v1.7.2`)** uses a three-stage session-scoped watcher keyed by `(peer_email, task_slug)`: **Stage 1** bounded read-only Fast-Path Polling (`30s -> 45s -> 60s -> 60s -> 60s`, cumulative max 5 polls owned by parent, max 3 launches, ~5-min cooperative deadline) bypasses `Gmail Monitor`'s ~10–15 min cooldown; **Stage 2** runs Check #1 (`pre_mount_direct_check` on early hit), mounts a fresh `schedules:create_email_based` fallback listener carrying 5 mount-binding + 3 installed-spec SHA-256 fields (never mutating/resuming prior-round `STATUS_PAUSED` schedules), and runs paginated, thread-expanded Check #2 catch-up; **Stage 3** tears down any mounted fallback `listener_id` with read-back BEFORE popping a follow-up card and preserves round `N`'s record until round `N+1`'s watcher is verified started (or `manual_required`).
   - Strictly separates trusted manual resume, Fast-Path control callbacks (`TIMEOUT_NO_MATCH`/`POLL_ERROR` -> Stage 2), and untrusted inbound wakes (P1a admission -> P1b exact-round recovery or ownership + unified Round-Level Effect Admission Gate). Keeps immutable `source_trust` (`correlated_only` default under Gmail MCP) strictly orthogonal to scoped `user_action_auth` (`apply_edits`, `run_selftest`, `sync_remote`, `teardown_owned_listener`, `send_followup`, `confirm_approved_closure`, `prepare_closure_notice_card`, `cancel_task`).
3. **Honest Persistence, 4-Tuple Deduplication & 7-Stage Review Contract (`references/inbound-triggers.md §1.2`)**
   - Requests deduplicate by `(from, to, task_slug, request_id)` splitting execution and receipt state (never re-running `work_completed` tasks to resend a receipt).
   - Participating initiators (`gemini_app`, `antigravity`) share the host-neutral 7-stage review contract (SHA-256 `baseline_digest`/`expected_digest` write recovery, `selftest_state == passed` remote-sync gate, pre-call card fencing where positive bound `in:sent` read-back resolves `in_flight`/`unknown` -> `sent` while negative search never authorizes a second card, and one-way `reply_policy: no-reply` `closure-notice` after `approved` wrap-up).
   - **Honest limit**: Gemini App has no atomic ledger store—in-session tracking is volatile best-effort context (lost context fails closed to read-only redisplay with zero repeated effects), Gmail is only a persistent candidate/sent-mail source (never an action ledger), and automated side effects require an operator-confirmed single initiating session. Antigravity uses an atomic local JSON ledger.
4. **Dual-Path Original Verification & 5-Way Match (`Gate C`)**: Accepting `kind: receipt` requires either an immutable server `message_id` bound to sender, recipient, exact subject, all 9 fields (including `mode`), and request digest, OR full `in:sent` `PLAIN_TEXT` read-back verifying `SENT` + all 5 matches (`from`, `to`, `task_slug`, `request_id == in_reply_to`, original `reply_policy == reply-once`).
5. **Canonicalized Paths**: Resolve `..`/`.` before access; only subpaths strictly inside a configured cloud-synced root fall back read-only to Drive when unmounted; out-of-bounds paths degrade read-only with zero permission prompts and zero blind searches.

## Agent Integration Matrix

| `agent_id` | Status | Adapter | Roles | Transport & Watcher | Key Boundaries |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `dot` | `active` | [`dot.md`](skills/agent-dispatch/references/agents/dot.md) | Receiver + single-hop receipt sender | Dotmail (`envelope-email-plain.txt`) | Root Dot intake/receipt + subagent execution; platform positive owner auth + allowlist (`trigger-v1.6`); ~4–10s observed wake |
| `gemini_app` | `active` | [`gemini-app.md`](skills/agent-dispatch/references/agents/gemini-app.md) | Primary initiator + receipt-loop receiver | `gmail:send_message`; Stage 1 Fast-Path (~5 min, 5 cumulative polls) + Stage 2 fresh `schedules:*` fallback | `trigger-v1.7-r2` (`gemini-v1.7.2`): bypasses ~10–15 min cooldown; `correlated_only` default; volatile-context boundary; orthogonal `source_trust` vs `user_action_auth`; one-way `closure-notice` |
| `antigravity` | `active` | [`antigravity.md`](skills/agent-dispatch/references/agents/antigravity.md) | Local initiator + polled receipt receiver (not unsolicited auto-wake target) | `gmail` CLI (`--default-style ""`); two-stage `schedule` (`150–180s` -> `*/2`) + `manage_task(kill)` + `scripts/dispatch_tool.py` | Local workspace + atomic JSON ledger; legacy `*/1` single-hop ping, multi-round `followup`, `closure-notice` & `mx.google.com` auth verified (Dec 2026, `correlated_only` default); two-stage polling, pre-authorized early `approved` stop, `AGY_UNATTENDED` draft & F1–F9 live acceptance pending |
| `grok` | `active` | [`grok.md`](skills/agent-dispatch/references/agents/grok.md) | Receiver + receipt drafter | Own-inbox email; offline `envelope-file-drop.md` | Own-inbox auto-wake verified (Dec 2026 Dot–Grok); draft card needs owner click; `correlated_only`; `request_id <= 20` chars; strip uniform outer `>` only |
| `duet` | `planned` | [`duet.md`](skills/agent-dispatch/references/agents/duet.md) | Manual dispatch generator | Planned channel drop (`envelope-file-drop.md`) | Outputs not-yet-sent manual dispatch artifacts |

## Directory Structure

- `README.md`: Protocol overview, agent matrix, staged evidence table, `F1–F9` / `G1–G11` baselines, empirical records, and roadmap
- `skills/agent-dispatch/` (12 skill files):
  - `SKILL.md`: Lightweight cross-platform router and 9-field header contract
  - `references/inbound-triggers.md`: Decision table (§1), host-neutral Gates A–D (§1.1), host-neutral initiator review contract (§1.2), Dot `trigger-v1.6` (§2), Gemini `trigger-v1.7-r2` Stage 1 & compact Stage 2 templates (§3)
  - `references/agents/`: `gemini-app.md` (SSOT for Gemini `trigger-v1.7-r2`), `dot.md`, `antigravity.md`, `grok.md`, `duet.md`, `_template.md`
  - `assets/templates/`: `envelope-email-plain.txt`, `envelope-file-drop.md`, `task-payloads.md`
  - `scripts/dispatch_tool.py`: Zero-dependency Python 3 stdlib deterministic local helper (`lint-envelope`, `verify-sent`, `verify-receipt` 1-to-1 search census, atomic `ledger`; zero network/send/closure actions)
- Repo-only verification tooling (outside the installed skill package):
  - `tests/test_dispatch_tool.py`: Synthetic unit tests covering CLI-scoped F1–F5, F7, F8, RFC 5322/8601 auth, MIME ancestor boundaries, census/conflict/early-stop rules, and crash/closure/cancel recovery (host-runtime F6/F9 remain out of CLI test scope)
  - `scripts/check_docs.py`: Cross-file consistency assertions and byte-exact SHA-256 checks for frozen specs/templates

## Staged Deployment & Independent Evidence Matrix

**Never equate static spec review, prior remote syncs, or smoke tests with full live acceptance:**

| Stage | Target | Expected | Directly Observed Status | Verification Requirement |
| :--- | :--- | :--- | :--- | :--- |
| **1. Local Repo** | `<repo-root>` (`agent-dispatch`) | `v1.7` (`trigger-v1.7-r2`) + Antigravity polling/CLI tooling | **Local package updated & statically checked** (16 tracked repo files / 12 skill files + `tests/` & `scripts/check_docs.py`; static & unit tests only, not full live acceptance) | `unittest`, `scripts/check_docs.py` frozen SHA-256 checks & cross-model review |
| **2. Remote Skill Store** | Gemini skill store `agent-dispatch` | `trigger-v1.7-r2` | **Lags behind refactor**: pre-refactor `v1.7` snapshot was synced prior to `trigger-v1.7-r2`; **re-sync & verify SHA-256 via `get_skill_resources` before mounting `trigger-v1.7-r2` listeners** | Verify `spec_revision` and SHA-256 digests on read-back |
| **3a. Legacy Global Listener** | Legacy fixed-session listener | Retired | **Deleted & verified empty via `schedules:list(include_all=true)`** | Full schedule list read-back |
| **3b. Fast-Path & Fallback** | Initiating session `(peer_email, task_slug)` | `trigger-v1.7-r2` | **Pre-refactor `v1.7` live observations**: 3-poll smoke test, multi-round Fast-Path captures, one Stage 1 timeout -> Stage 2 mount -> Stage 3 teardown clean. **Post-refactor `trigger-v1.7-r2` live `G1–G11` pending** | Re-sync remote store first, then test `G1–G11` live with `schedules:list` read-back |
| **3c. Auto-Revise & Closure** | Gemini live loop | `trigger-v1.7-r2` | Earlier 4-round `v1.5` reached `approved` & retired listener; `closure-notice` & `G1–G11` **pending full live acceptance** | Verify each `G1–G11` case individually |
| **4. Dot Live Trigger** | ChatGPT Dot email trigger | `trigger-v1.6` | **Deployed & read back (Dec 2026)**: inherits 8 `v1.3` live spot checks + `closure-notice` check; F2 spoofed-ID & F6 live interruption simulated only | See Dot record below |
| **5. Antigravity Adapter** | Local Antigravity host | `v1.7` + two-stage polling & `dispatch_tool.py` | **Legacy `*/1` single-hop ping, multi-round `followup`, & `closure-notice` passed (Dec 2026)**; new two-stage `150–180s -> */2` polling, conditional early `approved` stop, `AGY_UNATTENDED` draft & full F1–F9 **pending** | See Antigravity record below |

### Example Dispatches

- **One-way task**: `/to-dot Verify the citation figures in ~/Documents/example.md`
- **Read-only review (default)**: `/to-agent dot Run a read-only cross-model review of <repo-root> and send a single receipt email when done`
- **Authorized `auto-revise` review**: `/to-agent dot Review <repo-root>; authorized to revise this directory (under correlated_only emit isolated patches or pre-specified local-evidence repairs only, confirming all other actions in session)`

## Failure-Path Baseline (`F1–F9` · Expected Spec, Not Passed Live Results)

| ID | Input Scenario | Subagent | Files | Mail / Card |
| :--- | :--- | :--- | :--- | :--- |
| **F1** | `[DISPATCH]` not strict prefix, `-` in `task_slug`, or `kind`/`[receipt]` mismatch | No | No | No |
| **F2** | Missing positive auth / allowlist, `to != local agent_id`, or subject/body `task_slug` conflict | No | No (`correlated_only` also no unrelated formal writes) | No |
| **F3** | Missing, duplicated, or invalid top 9 field, or prose acting as headers | No | No | No |
| **F4** | Identical `(from, to, task_slug, request_id)` after execution + receipt completed | No (skip) | No | No |
| **F5** | Same 4-tuple with different sender identity or request digest | No (conflict) | No | No |
| **F6** | Same-key retry after `work_completed` with `receipt_pending`/`receipt_unknown` | No (never re-run) | No (reuse result) | Check sent first; resend <= 1 `receipt` only if unsent |
| **F7** | Same `task_slug` + new `request_id` + `mode: followup` | Reuse ONLY on unique match | Only if unique + auth | Follow `reply_policy` or error |
| **F8** | `kind: receipt` fails dual-path original verification or 5-way match, or free text | No (unmatched, halt; no teardown) | No | No |
| **F9** | Unmounted out-of-bounds canonical path with no authorized link | Halt & report gap | No (zero prompts/blind search) | Dot reports gap; Gemini read-only patch, no card |

### Gemini Acceptance Baseline (`G1–G11` · `trigger-v1.7-r2`)

Verify independently on live runs after syncing `trigger-v1.7-r2` to the remote skill store:

- **G1 (`source_verified` + `auto-revise` Loop)**: Under `task_state == active`, verified ownership + operator-confirmed single session, clean Round-Level Effect Admission, `current_round < 5`: baseline/expected write -> local self-tests pass -> authorized remote sync + read-back -> Stage 3 intent -> old fallback teardown + read-back -> `card_in_flight` -> next-round card -> confirmed send preserves round `N` while launching round `N+1` watcher -> finalize round `N`.
- **G2 (`correlated_only` / `read-only` & Orthogonal `user_action_auth`)**: Both stop at `awaiting_user` (narrow P2 local-evidence repairs strictly behind `in_progress` fence), keeping listener active (or `not_mounted`). Trusted user confirmation grants scoped `user_action_auth` without implicit teardown/sync/notice authority and never upgrades `correlated_only` to `source_verified`.
- **G3 (P1a Blocking & Zero Recovery Triggering)**: `kind: request`, bad 9 fields, unallowlisted senders, and failed original checks halt at P1a with zero side effects—never tearing down listeners or triggering pending Pre-Gate Recovery.
- **G4 (Unmounted / Missing Verdict / Capability Matrix)**: Unmounted folder or missing verdict sets `blocked_stage = no_write_halt` (`awaiting_user`, zero prompts). Re-evaluated Capability Matrix requires Gmail read + subagent + bounded sleep for Stage 1, blocks unattended `P4`/`P5` on `unverified_no_schedules_tool`/`list_failed`, runs direct Stage 2 `no_poller` on schedule-only hosts, and fails closed on errors.
- **G5 (Baseline Protection, `post_write_halt` & Lost Context)**: `local_write_state == pending` checks disk against `expected_digest`/`baseline_digest` (halting on manual-edit conflict). Failed self-test sets `post_write_halt`; manual exit preserves landed writes, requires passing self-test before advancing, and never skips failed checks. Lost context stops at read-only redisplay (zero repeated effects). Never auto-retry `unknown`.
- **G6 (Schedule Conflicts & Single-Session Honesty)**: Duplicate active schedules or `unverified_no_schedules_tool`/`list_failed` fail closed to read-only without deleting unowned schedules; 1 active row at one instant never rules out concurrent creates or other sessions' pollers.
- **G7 (Terminal Closure, Round 5 Cap & Owned Teardown)**: Round 4 -> 5 tears down Round 4 fallback first; `source_verified` terminal states (`approved`, Round 5 without Round 6, non-review `reply-once`) or scoped user closure/cancellation tear down only own `listener_id` with `schedules:list` read-back (confirming zero active listeners under `not_mounted`).
- **G8 (Teardown Failure Guard)**: Failed/unknown teardown sets `listener_cleanup_state = failed`/`unknown` and `post_write_halt`, reports pending `listener_id`, and blocks both send cards and concurrent pollers.
- **G9 (`read-only` & `correlated_only` `approved` Retention)**: Both stop at `awaiting_user` keeping listener active (or `not_mounted`) until explicit scoped closure/teardown/notice authorization.
- **G10 (Terminal Closure Ordering & 5 Interruption/Negative Cases)**: Persist `terminal_closure_intent = pending` (`task_state = active`; `closure_notice_state = pending` + fixed `request_id` only for authorized `approved` review closure, `awaiting_authorization` when `confirm_approved_closure` lacks notice grant, and `not_applicable` strictly for cancel/non-review/Round 5 open items) BEFORE authorized teardown/read-back; pop 1 `no-reply` card with `awaiting_confirmation` before send (never starting a watcher); finalize `closed` + `completed` ONLY after durable teardown + terminal notice outcome (`sent | skipped_by_user | not_applicable`, never while `awaiting_authorization`). Verify: (1) stale `closure-notice` logged only; (2) pre-intent crash resumes via `in_progress`; (3) post-intent crash across `awaiting_authorization`, `pending`, `not_applicable`, and persisted `sent`/`skipped_by_user` recovers via Terminal-Closure Recovery without duplicate cards or unauthorized teardown/closure (and rejects late competing receipts as `conflict`); (4) `awaiting_confirmation`/`unknown` resolves to `sent` only on positive bound `in:sent` read-back (negative search escalates); (5) embedded config/trigger items are strictly non-authorizing suggestions.
- **G11 (Fast-Path, Control vs. Mail Split, Spec-Digest Binding, Round Census, Fresh Mount & Recovery)**:
  1. Early Fast-Path hit (`not_mounted`) & cumulative 5-poll `4+1` budget (`polls_used < supplied_remaining_polls`, max 3 relaunches, runtime-derived `poller_id`; missing `polls_used` conservatively exhausts budget).
  2. `TIMEOUT_NO_MATCH` / `POLL_ERROR` (after up to 2 consecutive transient retries) route directly to Stage 2, never P1a; `CANDIDATE_FOUND` re-fetches raw `PLAIN_TEXT` into P1a without requiring a fallback mount snapshot.
  3. Check #1 distinguishes confirmed absence vs. transient failure (uncertainty cleared only by clean Check #2); early hit uses `pre_mount_direct_check` (`not_mounted`, zero active pollers/schedules, no mount snapshot required).
  4. Cancellation tombstone blocks late fallback mount and stops only the exact bound mid-create schedule; late wakes after `closed`/`cancelled` never reopen; ordinary card cancel sets `cancelled_by_user` + `completed` without Follow-Up Recovery.
  5. Transient parent refetch error after `CANDIDATE_FOUND`: up to 3 short retries without excluding candidate, handing off to Stage 2 (alerting user immediately if Check #2 also fails) or manual escalation.
  6. Fresh Stage 2 mount never mutates/resumes prior-round `STATUS_PAUSED` (best-effort delete + fresh create); pre-create `fallback_mount_intent` persists all 8 exact mount+spec values, and interrupted create adopts only 1 exact match against that persisted intent (never regenerated digests; rejecting missing intent or digest mismatch).
  7. Compact `on_trigger_prompt` embeds pre-mount `get_skill_resources` `spec_revision: trigger-v1.7-r2` + both SHA-256 digests; missing, stale pre-refactor, partial-sync, or mismatched resources fail closed to manual escalation (even unmounted).
  8. Unified Round-Level Effect Admission Gate: hard `conflict` terminal fence across recovery and ordinary ingress; ordinary wake during `catch_up_state == pending` defers while verified current owner processes Check #2 candidates after a complete paginated + thread-expanded census; recovery (including Trusted Manual Resume) runs a fresh complete census and honors the Check #2 owner guard before resumed side effects; bound `round_records` check covers `awaiting_user` duplicates (no re-running narrow P2 repairs) and competing receipts (`conflict`); concurrent/unknown owner never authorizes new effects; incomplete/truncated/transient census keeps `pending`/uncertain and alerts user **without marking terminal `conflict`** (allowing a later clean complete scan of the single accepted receipt to succeed); late competing receipt flags `conflict` without claiming rollback.
  9. Stage 3 preserves round `N` (`sent_pending_watcher`) until round `N+1` watcher is verified started (or `manual_required`); Follow-Up Recovery includes `unknown`, resolves `card_in_flight`/`unknown` -> `sent_pending_watcher` only on positive bound `in:sent` read-back (negative search escalates), explicitly covers legitimate Round 1 -> Round 2 handoffs once a pending handoff intent is persisted—including `pending_teardown` crashes both **just before** killing the still-active owned listener (verifying teardown authority then deleting/pausing + read-back) and **just after** killing it (backfilling stopped state), requiring confirmed stopped old listener strictly for post-teardown branches—and excludes initial `mode: new` dispatch without persisted handoff (`followup_handoff_state == none`), `cancelled_by_user`, invalid mail, and competing receipts.
  10. Host Capability Matrix across dispatch, follow-up, and terminal paths (`unverified_no_schedules_tool`/`list_failed` block unattended `P4`/`P5`; schedule-only `no_poller` runs teardown-then-fresh-create; missing bounded sleep degrades out of Stage 1).

### Empirical Acceptance Records

- **Dot (`trigger-v1.6`, Dec 2026)**: 9 live Gmail -> Dotmail tests (1 baseline + 8 spot checks: F1 mid-subject, F2 `to: gemini_app`, F3 missing `mode`, F4 duplicate, F5 conflict, F7 unique followup reuse, F8 unmatched receipt, F9 unmounted `/tmp/example_missing_file.md (illustrative path)`) all behaved as expected (1 subagent created, 1 reused, 0 file writes, 0 replies). Isolated simulation (excluded from live counts): 51/51 passed including F2 unverified identity and 8 F6 receipt-interruption variants.
- **Dot <-> Grok (`v1.6`, Dec 2026)**: Dot sent plain-text `reply-once` request to Grok's inbox; Grok auto-woke and surfaced receipt draft card; after owner Send, Dot auto-woke (~4s) and validated all 9 headers, short IDs (`<= 20` chars), 5 matches, and `DOT_GROK_PONG` (`correlated_only`; full F1–F9 pending).
- **Antigravity <-> Dot (Dec 2026, legacy `*/1` polling)**: Single-hop ping/receipt (`--default-style ""`, verified `SENT` + single-part `text/plain`, topmost `mx.google.com` `dkim/spf/dmarc=pass`, single `From`, `base64url` `text/plain`, 9 fields, 5-way match, `correlated_only` default, zero tasks after `manage_task(kill)`) plus two independent multi-round cross-reviews (5+2 rounds and 6 rounds) verifying `mode: followup` and two one-way `no-reply` `closure-notice` deliveries. Live acceptance for new two-stage `150–180s -> */2` polling, pre-authorized conditional early `approved` poller stop, `AGY_UNATTENDED` draft fallback, and full F1–F9 negative acceptance (including host-runtime F6/F9) remains **pending**.

## Roadmap

- [x] Complete `to-dot` cleanup, 9-field parsing, positive-auth gates, and 5-way receipt matching (`v1.3`)
- [x] Upgrade Dot subscription (`trigger-v1.3` -> `trigger-v1.6`) with 8 live spot checks and `closure-notice` verification
- [x] Upgrade Gemini (`v1.5` -> `v1.6`): `source_verified`/`correlated_only`, Display/Closure/Teardown separation, baseline protection, `closure-notice`, and legacy global listener retirement
- [x] Onboard `antigravity` local host adapter (`schedule` polling + `manage_task(kill)`) and verify live single-hop `antigravity <-> dot` round-trip
- [x] Refactor Gemini local `v1.7` specification to `trigger-v1.7-r2` (`gemini-v1.7.2`): SSOT slimming, Stage 1 Fast-Path template, compact digest-bound Stage 2 fallback template, host-neutral §1.1/§1.2 split, honest volatile-context persistence model, and state-machine defect fixes (pre-refactor `v1.7` smoke tests recorded separately; remote re-sync and full live `G1–G11` acceptance tracked below)
- [x] Add Antigravity two-stage polling (`150–180s` -> `*/2`) with transition recovery, trusted-session pre-authorized conditional early `approved` poller stop decoupled from formal closure, phase-split review templates (`Scope & Threat Model`, R3+ convergence), deterministic local helper `skills/agent-dispatch/scripts/dispatch_tool.py`, synthetic `tests/test_dispatch_tool.py`, and byte-exact frozen-baseline `scripts/check_docs.py`
- [ ] Re-sync skill package to remote Gemini skill store (with SHA-256 read-back) and complete full independent live acceptance for Gemini `G1–G11`, F2 spoofed-identity, F6 live interruption, and `antigravity` two-stage polling / early `approved` stop / `AGY_UNATTENDED` draft / F1–F9
- [ ] Complete full F1–F9 live acceptance for **Grok Bot** and integrate **Claude Duet** asynchronous channels and bidirectional local CLI adapters
