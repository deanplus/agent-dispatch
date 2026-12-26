# Active acceptance checks

Keep raw mail, account identities and private ledgers outside Git. Start with the [recorded mail checks](CHANGELOG.md). No automatic resend or change to listener settings.

## Work to complete

- [ ] **P0 · Consumer ownership.** Local Antigravity sidecars and Gemini App `schedules:list(include_all=true)` both confirmed zero active Gmail/dispatch broad listeners, and three-session shared-root mutual exclusion passed without outbound mail; still confirm no other-device broad watch wakes on scoped mail, coordinate any approved exclusion with read-back, and reconcile the historical idle Grok ledger with its original owner before cleanup.
- [ ] **P1 · Grok formatting.** Match a failing draft input to its original sent and received MIME. R2 had two prose fields on one line and all nine envelope headers intact; a subsequent live probe kept 27c and 45c lines intact while merging a 73c prose line with the next line (`outbound_draft_input`), and Grok's own Sent copy showed the same merge alongside Gmail's Amazon SES DKIM-signed `text/plain`—narrowing the rewrite to between draft-tool submission and SES signing (excluding reader-only display). Without raw draft-card captures and sender MIME, the composer vs. mail-backend split and earlier 5-line merged header failures remain open. Test one variable at a time and keep owner-only Send and strict admission.

## Awaiting acceptance

- [ ] **P0 · Remaining authenticated polling paths.** Live desktop runs now verified sequential `check-tick`-before-search, fresh per-tick Stage B `gmail readonly get` duplicate checks, in-flight Stage B tick rejection during closure, fresh closure censuses, standalone pre-authorized conditional early stop (`approved_awaiting_user`), two-round live `mode: followup` handoff, and zero-remnant cleanup. Still pending live acceptance: empty-Stage-A followed by first acceptance on a Stage B tick, real unattended-runtime `AGY_UNATTENDED` send block and draft fallback (interactive sandbox shell `AGY_UNATTENDED=1` did not block `gmail mutate send`), live competing/conflict mail, and full F1–F9 negative paths.
- [ ] **P1 · Next Gemini App receipt.** Collect the originating session's SENT, first candidate, Fast-Path result, fallback ownership, cooldown and callback times, then reconcile a manual scan without duplicating effects. Verify installed resources and [G1–G11](README.md). The historical examples do not identify the operator's original event.
