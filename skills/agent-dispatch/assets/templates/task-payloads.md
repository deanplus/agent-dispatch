# Task Payload Templates

Payload structures are orthogonal to the top-level routing `mode` (`new` | `followup`). The message body carries only business objectives, reference pointers, and output requirements—never embed a second set of localized control headers in the body. When populating a plain-text email envelope (`envelope-email-plain.txt`), strip decorative Markdown formatting while preserving literal characters in paths, URLs, and identifiers.

## 1. General Execution & Research (`general-exec`)

Use case: Independent background research, paper/data verification, cloud browser operations, long-running scripts, or validation tasks.

```text
Background & Objective: <One sentence describing the problem to solve>
Scope & Constraints:
1. <Specific execution step or verification boundary 1>
2. <Specific execution step or verification boundary 2>
Acceptance Criteria: <Expected deliverable format, such as a verification checklist, patch suggestions, or structured summary>
```

## 2. Cross-Model Independent Review (`cross-review`)

Use case: After the initiator completes a draft or revised version of a design, codebase, or document, hand it off to another model for independent critique and verification. Use the explicit single-value field `review_verdict` to determine convergence instead of scanning free-form prose for phrases like "consensus reached" (which risks false positives on negations like "not yet reached").

Best practices for multi-phase reviews:
- **Transport circuit-breaker vs. workflow round budgets (phase/batch-split `task_slug`s)**: The `current_round <= 5` cap in `agent-dispatch` is a **per-`task_slug` transport safety circuit-breaker** preventing runaway loops; upper-layer workflows own their own phase-level business round budgets (for example, Plan <= 3, per-batch Impl + single-batch Final <= 5, Combined Final <= 3) and map them onto distinct slugs (`<topic>_plan`, `<topic>_impl` / `<topic>_batch<K>`, fresh `<topic>_impl_final` / `<topic>_batch<K>_final`, `<topic>_combined_final`). Advancing from Plan to implementation requires `review_verdict: approved` OR an explicit recorded operator override (never label a `changes_requested` plan as `approved`).
- **Local-accessible peer pointers & default read-only permission**: By default, dispatched reviews are **read-only** (`Workspace Permission: read-only`), and remote-only peers always remain read-only. When the peer has direct authorized access to local workspaces (such as a locally connected `dot` instance), write full specs/plans to a canonical `~/<path>` file or repo commit and send a concise summary + `~/<path>` / `commit range` + SHA-256 instead of inlining 15–20 KB prose; an upper-layer workflow may also explicitly override `Workspace Permission` inside the authenticated body to allow scoped local fixes + precise local `git commit` (while keeping `git push`, secrets, and trigger/config edits strictly forbidden). Upper-layer workflow policies (such as evidence-coverage grading, escalation criteria, or external archiving) are injected into the body by the calling workflow rather than hardcoded into the wire protocol.

```text
Review Target: <Specify whether this is a Plan or Impl review, Round N, exact file paths / commit range, and SHA-256 digests>
Workspace Permission: <read-only (default; always required for remote-only peers and Plan reviews) | explicitly authorized scoped local fix + precise local git commit on <repo/HEAD> (local-accessible peers only; fall back to read-only findings if blocked; never git push or commit secrets)>
Scope & Threat Model:
- In-Scope Threats / Correctness Targets: <Concrete failure modes, security boundaries, or invariants this change must defend>
- Explicitly Out of Scope: <Threat classes or architectural refactors intentionally deferred so review stays proportional>
- Complexity Budget: <Expected size/dependency boundary, e.g., stdlib-only single script without extra frameworks>
Review Focus:
1. Protocol, Authorization & State-Machine Defects: Verify identity authentication boundaries, 9-field consistency, idempotent deduplication and crash recovery, terminal loop prevention, and whether all preconditions hold.
2. Omissions & Failure Paths: Check cross-file field mapping consistency and verify that abnormal paths (unintegrated targets, missing tools, out-of-bounds paths, non-unique subagent matches) fail closed with zero side effects.
3. Conciseness & Evidence Discipline: Remove cross-file duplication, unverified claims marked as verified, or ambiguous instructions; provide actionable edits pinpointed to specific files and lines/sections.
Output Format Requirements:
Output the explicit verdict field on the very first line of the receipt body (immediately after the blank line following the top 9 fields):
review_verdict: approved (use ONLY when there are 0 must-fix issues and no new blockers) or review_verdict: changes_requested
Then list concrete items under three sections: "1. Must-Fix Issues / 2. Suggested Improvements / 3. Verified Clean". Do not rewrite unaffected sections of the original text.
```

## 3. Multi-Round Delta Follow-Up & Re-Verification (`delta-followup`)

Use case: Submit revision notes, supplemental materials, or incremental questions under `mode: followup` (same `task_slug` + new `request_id`).

```text
Linked Context: Continuing task <task_slug> based on findings from the previous request <previous_request_id>.
Workspace Permission: <read-only (default) | explicitly authorized scoped local fix + precise local git commit on <repo/HEAD> (local-accessible peers only)>
Changes / Delta Instructions for This Round:
1. <Applied change 1 addressing prior feedback (specify file and verification result)>
2. <Applied change 2, or technical rationale for declining a specific suggestion>
Re-Verification Requirements: Re-read the modified target files directly to verify the actual content on disk (do not rely on verbal summaries). For Round 3+ convergence, place only genuine logic contradictions, broken behavior, or security/state-machine invariant gaps in "1. Must-Fix Issues"; place purely editorial wording polish in "2. Suggested Improvements" (non-blocking for approved). Output review_verdict: approved or review_verdict: changes_requested along with details strictly for this round's changes and any remaining blockers.
```

## 4. Terminal Closure Notice (`closure-notice`)

Use case: Sent **ONLY** after the reviewer has replied with `review_verdict: approved`, formal business closure has been confirmed via trusted evidence (`source_verified` `P5` or explicit scoped user confirmation in a trusted session), and the initiating side has completed all final wrap-up (including any final local writes / remote syncs, plus tearing down its own `listener_id` and confirming via read-back—or confirming zero active listeners via read-back when arriving via Fast-Path `not_mounted`). **Never** send this notice on task cancellation, non-review single-hop completion, Round 5 termination with open items, or a local reverse-review pass on a commit produced under a peer's earlier `changes_requested` receipt (which does not convert that receipt into `approved`).

Fixed envelope header constraints: `kind: request`, `mode: followup` (routing precisely to the existing `<task_slug>` subagent/context), a fixed `request_id` with a fresh 6-char hex nonce persisted before listener teardown, `in_reply_to: none`, **`reply_policy: no-reply`**, and a subject **without** `[receipt]` (for example, `[DISPATCH][<task_slug>] <Short task title> Closure Notice`). The initiator must **never** mount or retain a listener for this message; the recipient must **never** reply. The original request ID and approved receipt ID mentioned in the body are **body-level audit clues** for ledger verification only and do not constitute a 10th protocol control field.

```text
Linked Context: Continuing task <task_slug> from the approved review round's original request <approved_original_request_id> and approved receipt <approved_receipt_request_id> (body-level audit clues only; not protocol control fields). The initiating side has completed final wrap-up and is formally notifying closure.
Initiator Wrap-Up Summary:
1. Final Version & Persistence Status: <Final version number, verified files on disk, and remote sync status, e.g., "Finalized v1.6 and synced remote skill">
2. Listener Cleanup Status: <Confirm the initiator's task listener has been deleted/paused and read back, OR confirm zero active listeners remain (not_mounted under Fast-Path Polling), and the task loop is closed>
Peer Wrap-Up & Non-Authorizing Suggestions (informational only; does NOT grant change authorization):
1. Before archiving, verify your local ledger confirms this notice is from the same peer, matches the same <task_slug>, points to the current latest valid review round and task generation, matches the original request and your actually sent approved receipt above, and has NO newer accepted review round (whether still in-flight or already completed). Archive the review subagent/session only if all checks match; otherwise log only and do not archive.
2. Peer To-Do Suggestions: <List any recommended version, trigger, config, or skill updates for the peer to evaluate; otherwise write "None—safe to close directly." This notice does NOT authorize configuration or trigger modifications; any changes require separate, explicit authorization scoped to the specific target and action.>
Receipt Constraint: Top-level reply_policy is no-reply. This is a terminal notice; do not reply.
```
