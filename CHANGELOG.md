# Changelog

## Unreleased

### Parallel dispatch and receipts

- Separate ledgers by peer and task. A stable file lock protects each ledger across atomic replacements.
- Bind formal review requests to a revision, phase, round and reviewer set. Export one verified receipt with `--out-accepted-body`. Defer first acceptance when the scan contains a malformed candidate alongside a match.
- Use `dispatch_tool.py stats` (`dispatch-stats-v2`) with optional inclusive `--cutoff-utc` to filter dated ledger events, deduplicate by owner mailbox and immutable provider message ID, mark duplicate `request_id` multi-sends ambiguous, separate per-send historical acceptance from required-lane latest acceptance, block completion on unreconciled pending replacements or cancelled/conflicting/ambiguous latest attempts, report unknown retries on multi-lane ambiguity, and emit four-segment timing without clamping reversed timestamps.
- Check `ledgers.cutoff_limitations` before interpreting historical results. Older ledgers may supply only provider SENT time. Undated cancellations, conflicts and pending intents conservatively block completion, and undated poll totals are withheld at a cutoff. Historical CSVs remain separate and unfiltered. Retain dated inputs for reproducible snapshots.

### Session ownership and formal review on 2026-12-26

- New shared ledgers require the initiating conversation ID for all ten post-initialization writes. Reject stale scans during watcher transitions, block acceptance during closure and preserve competing replies. Only the first acceptance returns `newly_accepted: true`.
- Check receipt trust against explicit opt-in and transport evidence. The interactive Codex Gmail adapter supports read-only requests to Dot and Grok with manual polling. It cannot mount a watcher or raise trust.
- Include this changelog and [active checks](todo.md) in link and privacy checks. In isolated tests one of two writers won a conditional Git update. Stale integration failed, cancellation left the original intact and recovery preserved unrelated edits.
- Two concurrent local `agy` timers reported separate callbacks and cleanup. The managed Gmail command reported an authentication error in the CLI review session. This does not establish the status of the desktop app. Automatic mailbox processing remains unverified in CLI mode; in the authenticated Antigravity desktop runtime, zero-outbound three-session tests verified concurrent Stage A to Stage B polling, real read-only Gmail searches, per-session task isolation, stale and mid-cancel tick rejection, case-normalized shared-root collision and `owner_mismatch` fences, and zero-remnant cleanup.
- A Gemini App history check found two malformed receipt subjects, a callback after cooldown coalescing and a separate malformed outbound follow-up with a corrected replacement. The original missed wake remains unidentified.

Two confirmed sends to Dot and Grok carried the same 1,760-byte proposal and `Review-Binding-v1`. The approval interruption before the Grok send added no transport retry. Dot replied in 94 seconds and requested changes. Its reported digest differed from both SENT copies. The archive cannot establish a common reviewed version. At the initial cutoff Grok had no receipt. The ledgers reported one business round, one transport round per peer, zero retries, one acceptance in two sends and no group duration. The review was archived with limited coverage and changes requested.

Grok arrived later with all nine header lines and three intact probes. Both original requests were subsequently accepted. The group took 1,226 seconds from first initiation, including human approval. Both reviewers requested changes. Wrapping each proposal line at 70 columns on word boundaries replaced 23 spaces with line feeds and reproduced both reported reader digests. The exact component remains unknown. This result does not explain earlier merged receipt headers.

Proposal round 2 ran from the authenticated Antigravity desktop runtime against one immutable local file (3,958 bytes, UTF-8 LF with one final LF) with `150 s` and `180 s` Stage A timers and `*/2` Stage B fallback. Both sends passed single-part plain-text and digest checks 10 seconds apart. Dot arrived in 99 seconds and Grok arrived in 251 seconds including manual send; both hit on their first Stage A poll with zero empty polls, and Stage B re-checks confirmed `duplicate_accepted` with `newly_accepted: false`. Both reviewers independently hashed the same 3,958-byte file, verified the clean baseline commit, recomputed the fixture and counterexamples, and returned `approved` with no blockers (group completion 378 seconds). After trusted-session confirmation and fresh closure censuses, the proposal archive published `pass` with `complete` coverage and both ledgers closed with `closure-notice` skipped by the user. Grok's prose metadata again merged `proposal_sha256` with `model` on one line while preserving all nine envelope headers.

### Ordinary mail check on 2026-12-26

One Codex session sent ordinary requests via Gmail and checked the inbox manually. The test used the then nonstandard sender ID `codex`. Both peers replied. All three receipts passed the transport checks and retained `correlated_only` trust.

| Peer | Transport round | Sent to inbox | Inbox to local acceptance |
| --- | --- | ---: | ---: |
| Dot | 1 | 85 s | 19 s |
| Grok | 1 | 250 s | 29 s |
| Dot | 2 | 54 s | 12 s |

The first sends were 3 seconds apart, with 82 seconds in flight together. Grok's time includes manual approval. Rechecking the inbox left the counts unchanged. These three requests had no formal review binding.

Grok preserved all nine header lines and all 15 line-break probes in this run. In an earlier multipart failure, the plain text had spaces at four positions where the HTML preformatted text had newlines. The signed body already contained the merged lines. The responsible component remains unknown. Keep the short-ID limit and reject merged plain-text headers.
