# agent-dispatch

A unified cross-agent / cross-bot communication and task dispatch skill spanning two decoupled transport layers:
- **Remote / asynchronous envelope transport** (`agent-dispatch/v1`, repository revision `v1.7`, Gemini watcher spec `trigger-v1.7-r2`): host-neutral 9-field wire envelope, idempotent gates, task payload templates, and per-agent watcher rules behind `/agent-dispatch`, `/to-agent <target>`, `/to-dot`, `/to-grok`, `/to-duet`, and `/to-antigravity`.
- **Host-local synchronous CLI transport** (`host-local CLI only`, `references/agents/local-cli.md` + `scripts/local_cli_transport.mts`): direct subprocess transport for `agy_cli` and `codex_cli` using native flags, JSONL stream parsing, session UUID resume, and bounded diagnostics without 9-field email wrapping.

Both layers default to `read-only` and strictly own communication (send, receive, verification, resume, error handling); upper-layer workflows own review policy, phase/batch business round budgets, explicit scoped write overrides, and external archiving.

## Core Protocol Specification (`agent-dispatch/v1`)

1. **Top 9-Field Full-Value Parsing & Subject Symmetry (`references/inbound-triggers.md §1.1`)**
   - Every message starts with 9 contiguous single-valued lines once each with all values, regexes, and enums valid (`protocol: agent-dispatch/v1`, `kind`, `task_slug` `^[a-z0-9_]{1,48}$` no `-`, `request_id` `^[a-z0-9_]{1,64}$` with 6-char hex nonce on outbound requests for correlation only, `in_reply_to`, `from`, `to == <local trusted canonical agent_id>`, `mode`, `reply_policy`). Body prose never overrides headers; quotes, forwards, attachments, and links never self-authorize.
   - Strict subject / H1 symmetry: `[DISPATCH][<task_slug>] <Short title>` for `kind: request` (no `[receipt]`); trailing `[receipt]` mandatory for `kind: receipt`.
2. **Source-Trust Tiering & Gemini `trigger-v1.7-r2` (`references/agents/gemini-app.md`)**
   - Surface `From`, subscription filters, "no warning," and outbound correlation + nonces prove only "I asked"—never cryptographic sender identity.
   - **Dot (`trigger-v1.6`)** retains strict platform positive owner authentication + project allowlist and terminates immediately on valid receipts without a review loop.
   - **Gemini (`trigger-v1.7-r2` / `gemini-v1.7.2`)** uses a three-stage session-scoped watcher keyed by `(peer_email, task_slug)`: **Stage 1** bounded read-only Fast-Path Polling (`30s -> 45s -> 60s -> 60s -> 60s`, cumulative max 5 polls owned by parent, max 3 launches, ~5-min cooperative deadline) can find replies during the historically observed ~10–15 min `Gmail Monitor` cooldown when polling is available; **Stage 2** runs Check #1 (`pre_mount_direct_check` on early hit), mounts a fresh `schedules:create_email_based` fallback listener carrying 5 mount-binding + 3 installed-spec SHA-256 fields (never mutating/resuming prior-round `STATUS_PAUSED` schedules), and runs paginated, thread-expanded Check #2 catch-up; **Stage 3** tears down any mounted fallback `listener_id` with read-back BEFORE popping a follow-up card and preserves round `N`'s record until round `N+1`'s watcher is verified started (or `manual_required`).
   - Strictly separates trusted manual resume, Fast-Path control callbacks (`TIMEOUT_NO_MATCH`/`POLL_ERROR` -> Stage 2), and untrusted inbound wakes (P1a admission -> P1b exact-round recovery or ownership + unified Round-Level Effect Admission Gate). Keeps immutable `source_trust` (`correlated_only` default under Gmail MCP) strictly orthogonal to scoped `user_action_auth` (`apply_edits`, `run_selftest`, `sync_remote`, `teardown_owned_listener`, `send_followup`, `confirm_approved_closure`, `prepare_closure_notice_card`, `cancel_task`).
3. **Request deduplication and review state (`references/inbound-triggers.md §1.2`)**
   - Requests deduplicate by `(from, to, task_slug, request_id)` splitting execution and receipt state (never re-running `work_completed` tasks to resend a receipt).
   - Gemini App tracks seven stages in session. Antigravity uses the send records, poller and top-level notice state for transport. Only `auto-revise` initializes `effect_stages` on new Antigravity receipts. Existing records stay readable. Check baseline and expected digests before resuming writes and require passing self-tests before an authorized remote sync.
   - Record intent before showing a send card. Only a matching positive `in:sent` read-back resolves an uncertain send. A negative search never authorizes another card. A `closure-notice` is one-way (`reply_policy: no-reply`). Gemini App requires one confirmed initiating session for automated effects. After context loss, redisplay read-only and never repeat effects. Antigravity uses an atomic local JSON ledger.
4. **Dual-Path Original Verification & 5-Way Match (`Gate C`)**: Accepting `kind: receipt` requires either an immutable server `message_id` bound to sender, recipient, exact subject, all 9 fields (including `mode`), and request digest, OR full `in:sent` `PLAIN_TEXT` read-back verifying `SENT` + all 5 matches (`from`, `to`, `task_slug`, `request_id == in_reply_to`, original `reply_policy == reply-once`).
5. **Canonicalized Paths**: Resolve `..`/`.` before access; only subpaths strictly inside a configured cloud-synced root fall back read-only to Drive when unmounted; out-of-bounds paths degrade read-only with zero permission prompts and zero blind searches.

## Agent Integration Matrix

| `agent_id` | Status | Adapter | Roles | Transport & Watcher | Key Boundaries |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `dot` | `active` | [`dot.md`](skills/agent-dispatch/references/agents/dot.md) | Receiver + single-hop receipt sender | Dotmail (`envelope-email-plain.txt`) | Root Dot handles mail and delegates execution. Require positive owner authentication and an allowed project (`trigger-v1.6`). |
| `gemini_app` | `active` | [`gemini-app.md`](skills/agent-dispatch/references/agents/gemini-app.md) | Initiator + receipt watcher in the originating session only | `gmail:send_message`; Stage 1 Fast-Path (~5 min, 5 cumulative polls) + Stage 2 fresh `schedules:*` fallback | `trigger-v1.7-r2` (`gemini-v1.7.2`): no global request listener, check manually if a wake is unverified; `correlated_only` default; volatile-context boundary; orthogonal `source_trust` vs `user_action_auth`; one-way `closure-notice` |
| `antigravity` | `active` | [`antigravity.md`](skills/agent-dispatch/references/agents/antigravity.md) | Local initiator + polled receipt receiver (not unsolicited auto-wake target) | `gmail` CLI (`--default-style ""`); two-stage `schedule` (`150–180s` -> `*/2`) + `manage_task(kill)` + `scripts/dispatch_tool.py` | Local workspace and atomic JSON ledger. Trust defaults to `correlated_only`. Pre-authorized early stop ends only the timer. Unattended runs may draft with permission and must never send. |
| `grok` | `active` | [`grok.md`](skills/agent-dispatch/references/agents/grok.md) | Receiver + receipt drafter | Own-inbox email; offline `envelope-file-drop.md` | Only the owner sends drafts. Use short IDs, require all nine lines, strip only a uniform outer `>` and retain `correlated_only` trust. |
| `duet` | `planned` | [`duet.md`](skills/agent-dispatch/references/agents/duet.md) | Manual dispatch generator | Planned channel drop (`envelope-file-drop.md`) | Outputs not-yet-sent manual dispatch artifacts |
| `agy_cli` | `active` (`host-local CLI`) | [`local-cli.md`](skills/agent-dispatch/references/agents/local-cli.md) | Host-local synchronous CLI target | `scripts/local_cli_transport.mts` (`agy -p --output-format stream-json`, native `--conversation` resume) | Local hosts only. Default `read-only` allows no commands. Opt-in `read-only-git` permits bounded queries on a trusted worktree. Both require a verified version. Explicit authorization is required for `unrestricted`. |
| `codex` | Manual | [`codex.md`](skills/agent-dispatch/references/agents/codex.md) | Interactive initiator to Dot/Grok | Gmail connector, manual checks | Read-only, no inbound requests or automatic watcher |
| `codex_cli` | `active` (`host-local CLI`) | [`local-cli.md`](skills/agent-dispatch/references/agents/local-cli.md) | Host-local synchronous CLI target | `scripts/local_cli_transport.mts` (`codex exec --json --output-last-message`, native `resume`) | Local hosts only. Both read-only profiles refuse to launch. Only explicitly authorized `unrestricted` calls can run. |

## Channel limits and receipt checks

`active` describes an adapter's supported role. Check the outbound approval, wake-up and receipt path separately.

- **On the same host**, use the native CLI when its permission profile is available. Resume by UUID and give each concurrent job its own session. Never switch to `unrestricted` to work around an unavailable read-only profile.
- **Across apps**, use one authorized message per peer. Dot can return a single email receipt. With access to the same material, send the authorized path and version digest. A shared file alone does not wake Grok.
- **Grok can draft mail only.** The owner must click Send for each outbound message, including receipts. For optional input, consider `no-reply` with manual collection in Grok chat or a separately authorized output file. This starts no watcher and provides no verified email receipt.
- **Gemini App has no standing inbound request listener in this setup.** An unsolicited request needs manual delivery. The app can watch for receipts in the session that sent the request. For a missing wake, first validate the original SENT envelope. Search all matching mail by peer and task, check the exact request ID, then inspect watcher ownership, cooldown, fallback and callback history in the initiating session. A clean empty search can precede later discovery of an already timestamped message. Resume with a fresh read-only scan before taking action. Do not resend on silence. The local `agy_cli` runs independently.

### Parallel dispatch

The caller coordinates independent requests without introducing a daemon or queue. For read-only comparisons, pin one revision, declare required reviewers in `Review-Binding-v1` (line 11 after the 9-field header and blank separator) for formal reviews or `--group-id` for general tasks, and track each peer separately. Use a distinct `request_id` per dispatch, one watcher owner per `(peer_email, task_slug)`, and `--ledger-root` inside a `0700` private root so normalized `(peer_email, task_slug)` keys map to one file. `dispatch_tool.py` enforces POSIX `flock` mutual exclusion on a stable `0600` sidecar lock (`LOCK_EX|LOCK_NB` for writes through atomic rename, `LOCK_SH|LOCK_NB` for reads; exit `3` with `error_code=ledger_busy` on contention). Keep follow-ups to the same peer and slug sequential; different peers may share a `task_slug`. Serialize edits within a worktree or isolate concurrent writers in separate worktrees.

Each new shared ledger binds its initiating conversation. All ten mutating subcommands after initialization require `--owner-conversation-id` from that runtime. Missing or different owners fail with `owner_mismatch`. Reads and archive proof checks keep their original interface. Existing unmarked and single-path ledgers require a single trusted writer. This protects against accidental cross-session writes. It cannot authenticate processes sharing a user account.

Use one private root per mailbox. General and specialized consumers must claim the key by atomic initialization before handling it. On collision, defer to the existing owner even after a timeout. If the general consumer cannot participate, keep a single manual consumer. Reconcile transitions and rescan before acting on late results. Only `newly_accepted: true` marks a first acceptance under lock. Lost responses require read-only recovery. See [poller ownership and recovery](skills/agent-dispatch/references/agents/antigravity.md).

For authorized edits, give one writer exclusive access or use separate worktrees. Record branch, HEAD and pending changes before handoff. Verify returned HEAD, its sole parent, the diff and unrelated changes before integrating. Abort on drift, cancellation or missing authority. Correlation and transport authentication never grant write permission.

Report missing, malformed, conflicting and late replies per peer. A reply from one peer cannot close another peer's round. Use `dispatch_tool.py stats --ledger ... [--csv ...] [--out-csv ...]` for offline anonymized counts, acceptance rates (confirmed sent `reply-once` denominator), retries vs. distinct reviewers, and median arrival / parallel completion times. Parallel duration requires local initiation and acceptance timestamps. Conflicting review bindings yield `binding_conflict`. Unanimous wire approval yields `quorum_approved` with `business_passed: null` pending the separate archive decision.

Supply one consistent snapshot per request to `stats`. It deduplicates sends by owner and provider ID before applying the inclusive `--cutoff-utc`. Inspect `cutoff_limitations` for missing event dates. Reused receipt IDs cannot credit multiple sends. Cancellation from `begin-cancel` and ledger-wide conflict both block completion. An accepted delivery can still count in the historical rate. Missing timestamps leave durations unknown.

Pass `ledger record-receipt --poll-id` a unique ID per completed search. Reuse it only for the same search across requests or a replay. `logged_polls` separates distinct searches per mailbox from per-request observations. It covers only recorded censuses. An absent log, an unrecorded failure or an undated count at a cutoff provides no evidence of zero cost. Supply `--observed-at` from the first positive result if measured. Keep human waits, failed queries and actual retries in the comparison log.

For ordinary tasks, `--group-id` labels related requests. Only a formal review binding supplies the phase and business round needed for group completion statistics.

Before granting a formal pass, compare the artifact the reviewer actually read against the original bytes. For inline proposals, specify the encoding, newline format, final newline and exact boundaries. A digest copied from the request identifies the intended version only. If the reviewer computes a different digest or cannot access the bytes, preserve the findings, mark coverage limited and resolve the mismatch before approval.

For formal reviews, a scan with one matching reply and a malformed candidate returns `status: deferred` from `ledger record-receipt` before first acceptance. Keep polling. A clean scan of the same reply can establish the proof. A different reply still triggers conflict handling. Cancellation stops new acceptance. In the archive, replay the original attempt number to restore missing evidence. A new vote requires a new reply.

### When Grok merges header lines

Keep Grok request and receipt IDs within 20 characters and omit trailing spaces. Even short IDs can arrive with merged lines. Require all nine single-value headers in the decoded `text/plain` part. Compare the draft, Sent copy and received MIME for diagnosis. Never reconstruct missing headers from HTML or prose.

### Export a verified receipt

With `dispatch_tool.py verify-receipt --search-json --ledger`, `ok: true` and `census_status: clean` can coexist with `dedup_status: none` and `sole_receipt: null`. Use `--out-accepted-body <private_0600_file>` to export a single clean admitted receipt body (created exclusively only when clean, conflict-free, error-free, and uniquely bound); `--out-body-dir` is diagnostic-only and mutually exclusive. After `ledger record-receipt`, shared archiving invokes `dispatch_tool.py accepted-receipt` to verify the bound `Review-Binding-v1` request, `acceptance_proof` snapshot, and body digest before accepting any external pass. Review verdict, coverage and authority to act remain separate checks.

## License

This project is licensed under the [MIT License](LICENSE). The [Skill copy](skills/agent-dispatch/LICENSE) travels with standalone installations.

## Directory Structure

- `README.md` covers capabilities, examples and the `F1–F9` and `G1–G11` acceptance criteria.
- [Change log](CHANGELOG.md) and [active acceptance checks](todo.md)
- `skills/agent-dispatch/` contains the installable skill.
  - `LICENSE`: MIT license and copyright notice
  - `SKILL.md`: Lightweight cross-platform router, dual-transport boundary, and 9-field header contract
  - `references/inbound-triggers.md`: Decision table (§1), host-neutral Gates A–D (§1.1), host-neutral initiator review contract (§1.2), Dot `trigger-v1.6` (§2), Gemini `trigger-v1.7-r2` Stage 1 & compact Stage 2 templates (§3)
  - `references/agents/`: `gemini-app.md` (SSOT for Gemini `trigger-v1.7-r2`), `dot.md`, `codex.md`, `antigravity.md`, `grok.md`, `duet.md`, `local-cli.md` (`host-local CLI only`), [adapter template](skills/agent-dispatch/references/agents/_template.md)
  - `assets/templates/`: `envelope-email-plain.txt`, `envelope-file-drop.md`, `task-payloads.md`
  - `scripts/dispatch_tool.py`: Zero-dependency Python 3 stdlib deterministic local helper (`lint-envelope`, `verify-sent`, `verify-receipt` 1-to-1 search census + `--out-accepted-body`, offline `accepted-receipt`, `flock`-protected atomic `ledger` + `--ledger-root`, offline read-only `stats`; zero network/send/closure actions)
  - `scripts/local_cli_transport.mts`: Zero-dependency Node 22+ TypeScript host-local CLI transport (`agy_cli` / `codex_cli` command builder, permission-profile enforcement, JSONL parser, UUID resume, bounded diagnostics)
- Repo-only verification tooling (outside the installed skill package):
  - `tests/test_dispatch_tool.py`: Synthetic unit tests covering CLI-scoped F1–F5, F7, F8, RFC 5322/8601 auth, MIME ancestor boundaries, census/conflict/early-stop rules, `Review-Binding-v1`, `--out-accepted-body`, `accepted-receipt`, `flock` concurrency, Grok line-1 diagnostics, and crash/closure/cancel recovery (host-runtime F6/F9 remain out of CLI test scope)
  - `tests/test_cross_repo_archive.py`: End-to-end offline cross-repo integration tests linking real `dispatch_tool.py` with the installed `agent-review-relay/scripts/relay.mts archive` command in an isolated `HOME` / Git repo (dual review, 3 false-pass equivalents, replay backfill) plus 13-row CSV & ledger `stats` verification
  - `tests/test_local_cli_transport.mjs`: Synthetic unit tests for `local_cli_transport.mts` (argv building, fail-closed `codex_cli` read-only, `expectedCommand` anti-bypass, `resume` ordering, standalone CLI `send`, and bounded failure diagnostics)
  - `scripts/check_docs.py`: Cross-file consistency assertions, privacy/path scans across docs and scripts/tests, and byte-exact SHA-256 checks for frozen specs/templates

## Verification

Run these checks from the repository root. The archive integration tests use the installed `agent-review-relay` skill.

```sh
python3 -B scripts/check_docs.py
python3 -B -m unittest discover -s tests
node --experimental-strip-types --test tests/test_local_cli_transport.mjs
```

Local checks, remote installation and live behavior require separate evidence. Read back the installed Gemini resources with `get_skill_resources`, verify the revision and both SHA-256 digests, and check listener ownership with `schedules:list(include_all=true)` before live testing. See [open checks](todo.md) and [historical observations](CHANGELOG.md).

Before publishing, inspect the full history you plan to push, including author and committer addresses (`git log --format=fuller main`) and earlier file versions (`git log -p -m --root main`). The documentation checker scans the working tree only. Use synthetic session IDs and example paths. Keep raw mail, local ledgers and review reports outside Git. Ignoring a file leaves any earlier commits containing it intact.

## Example Dispatches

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

Verify independently on live runs after checking the installed `trigger-v1.7-r2` resources and listener ownership:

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
