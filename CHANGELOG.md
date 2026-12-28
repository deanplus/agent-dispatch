# Changelog

## Unreleased

### Getting started

- Add project and user installation instructions for Codex, an unsent first task and an offline format check. List the setup needed for each mail and local CLI route.

### Public release

- Remove personal contact details, local paths and private activity identifiers from the published history. Document how to check earlier revisions and Git identities before pushing.

### Receipt state and documentation

- New read-only Antigravity receipts omit `effect_stages`, including during closure and notice updates. Preserve existing receipts and the seven fields for `auto-revise`. The wire format is unchanged.
- Keep open checks in [todo.md](todo.md). Remove file counts and byte locks on Grok, Duet and the adapter template. Keep protocol, watcher, link and privacy checks. Local edits change the digests of both Gemini watcher resources. Earlier read-backs apply only to the earlier files.

### Adapter observations from December 2026

- **Dot.** The baseline and eight Gmail spot checks on `trigger-v1.3` behaved as expected (F1, F2 addressed to Gemini, F3–F5 and F7–F9). One subagent was created and one reused, with no file writes or replies. All 51 simulations passed, including F2 identity and eight F6 interruptions. The `trigger-v1.6` upgrade was read back and the closure notice checked.
- **Grok.** Before the inbox listener, both Gemini pings needed manual discovery. The reader added a uniform outer `> ` prefix. The short-ID follow-up passed strict parsing. Later a Dot request woke Grok automatically. After the owner sent the draft, Dot woke in about four seconds and accepted the nine-line reply as `correlated_only`.
- **Paired reviews.** Four versions went to both peers 1–16 seconds apart per pair. Gmail median arrival times including approvals were 194.5 s for Dot (4/4 accepted) and 274 s for Grok (0/4 accepted). All Grok plain-text receipts merged nine headers into five despite 16- and 19-character IDs. The second preserved nine lines in HTML. The other three had plain text only.
- **Antigravity.** Legacy `*/1` polling with `gmail_go` (`cl/1017793813`) verified a Dot ping and two multi-round reviews with follow-ups and two delivered closure notices. Single-part plain text preserved all headers. The poller checked `mx.google.com` authentication, the original request and timer removal. Trust defaulted to `correlated_only`.
- **Gemini App.** The `v1.5` four-round loop reached approval and the global listener was retired. Before the `trigger-v1.7-r2` refactor, `v1.7` showed a three-poll smoke test, multi-round Fast-Path captures and one timeout followed by fallback mount, teardown and clean read-back.
- **Local CLI.** On macOS with `agy 1.6.4`, plan mode plus the sandbox alone allowed writes. Explicit read-only rules denied file edits and commands while allowing reads. The Git profile allowed ten bounded query subcommands and denied unsafe options, escapes and writes. Tests covered fresh, resumed and previously unrestricted sessions. On `codex-cli 0.179.0`, the unrestricted invocation worked. Parsing accepted `--sandbox read-only ... resume <uuid>` even though resume help omitted the flag. Quota prevented live write-denial tests.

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

Proposal round 2 used the same 3,958-byte local file and baseline for both reviewers. Both archived replies match the Gmail plaintext and report the expected digest, fixture checks and approval. Both passed on their first Stage A polls. Sends were 10 seconds apart. Dot arrived after 99 seconds and Grok after 251 seconds including manual sending. Collection took 378 seconds. The archive records proposal approval with trusted-session confirmation. Both ledgers closed with the notice explicitly skipped. Grok's plaintext again placed `proposal_sha256` and `model` on one line. The nine headers remained intact.

**Polling correction.** The desktop trace shows 30 Stage B wakes and 28 searches. Only two searches had an associated tick check and duplicate verification. They reused Stage A bodies and each returned `newly_accepted: false`. The other 26 searches checked IDs only. Closure repeated both searches with cached bodies. The final task list was empty. This trial did not verify fresh per-tick checks or closure reads. A later independent fetch matched both archived replies.

**Acceptance fixes.** Align group completion with cancellation in progress and ledger-wide conflicts. Detect reused receipt IDs and inconsistent send snapshots across cutoffs. Preserve fractional confirmation times and deferred first observations. Report incomplete poll coverage and separate shared search cost from request-level observations. Reject malformed `--poll-id` inputs in `ledger record-receipt`. Document the interactive desktop sandbox check showing shell-set `AGY_UNATTENDED=1` does not block `gmail mutate send` before reaching the Gmail API.

**Live Stage B, early-stop and follow-up follow-on.** Authorized desktop runs verified sequential `check-tick`-before-search and fresh per-tick `gmail readonly get` across two real Stage B `*/2` duplicate ticks (Grok), live rejection of an in-flight Stage B tick during closure (`terminal_closure_intent`), independent fresh closure censuses, standalone pre-authorized conditional early `approved` stop (`approved_awaiting_user`, Dot R1), live two-round `mode: followup` handoff with stale R1 tick rejection (Dot R2), and zero-remnant timer cleanup. The Grok probe preserved all nine headers plus 27c and 45c prose lines while merging a 73c prose line with the following line (`outbound_draft_input`); cross-checking Grok's Sent copy against Gmail's Amazon SES DKIM-signed `text/plain` rules out reader-only display and narrows that merge to between draft-tool submission and SES signing.

**Read-back on 2026-12-26.** Dot used `trigger-v1.6` via a local symlink and Grok had its own inbox listener. The installed Gemini watcher resources matched the then-current `trigger-v1.7-r2` bytes. Remote `SKILL.md` was at `3ec06f0`. Inspection of Antigravity sidecars and Gemini App `schedules:list(include_all=true)` found no active broad Gmail or dispatch listener there. This check covered only the inspected hosts.

### Ordinary mail check on 2026-12-26

One Codex session sent ordinary requests via Gmail and checked the inbox manually. The test used the then nonstandard sender ID `codex`. Both peers replied. All three receipts passed the transport checks and retained `correlated_only` trust.

| Peer | Transport round | Sent to inbox | Inbox to local acceptance |
| --- | --- | ---: | ---: |
| Dot | 1 | 85 s | 19 s |
| Grok | 1 | 250 s | 29 s |
| Dot | 2 | 54 s | 12 s |

The first sends were 3 seconds apart, with 82 seconds in flight together. Grok's time includes manual approval. Rechecking the inbox left the counts unchanged. These three requests had no formal review binding.

Grok preserved all nine header lines and all 15 line-break probes in this run. In an earlier multipart failure, the plain text had spaces at four positions where the HTML preformatted text had newlines. The signed body already contained the merged lines. The responsible component remains unknown. Keep the short-ID limit and reject merged plain-text headers.
