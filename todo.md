# Active acceptance checks

Start with P0 in the next integration session. Use the [manual mail baseline](CHANGELOG.md) for comparison. Keep mailbox identities, raw messages and private ledgers outside Git.

## P0

- [ ] **Multi-session polling.** Run independent tasks through the `agy` automatic watcher. Check ownership against any general inbox consumer, follow-up handoff, late replies and cleanup. Verify from callback and ledger records that every eligible message reaches its owner once and no unrelated task changes.
- [ ] **Formal review.** Send the same revision to multiple reviewers with `Review-Binding-v1`. Reconcile request IDs, transport rounds, business rounds, required reviewers and elapsed time against `stats` and the archive. Check that a second reviewer adds no retry and that transport acceptance alone cannot close the review.

## P1

- [ ] **Grok line breaks.** Compare controlled drafts with their sent and received MIME parts. Vary one input at a time and record manual approval separately. Evaluate a versioned single-line format only if needed. Preserve strict v1 parsing.
- [ ] **Gemini App wake-up.** Identify whether the reported event was an unsolicited request or an expected receipt. For a receipt, trace the originating session, sent copy, inbox, watcher, fallback and callback. Document the first missing step and manual recovery.
- [ ] **Permissions and concurrent edits.** Verify that receipt correlation cannot grant write access. Test competing edits to the same paths in an isolated checkout, including cancellation and stale revisions. Confirm that unauthorized writes fail and accepted changes survive.

## P2

- [ ] **Timing samples.** Collect anonymized per-peer results during the checks above. Reconcile counts, acceptance rates, arrival times, observation delays and empty polls with source timestamps. Keep manual approval, missing data and unbound requests visible when comparing channels.
