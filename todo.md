# Active acceptance checks

Keep raw mail, identities and private ledgers outside Git. See [past observations](CHANGELOG.md) and [acceptance criteria](README.md). Do not automatically resend or change listener settings.

## Work to complete

- [ ] **P0 · Consumer ownership.** Check other devices for broad listeners that may wake on scoped mail. Read back any approved exclusions. Reconcile the idle Grok ledger with its original owner before cleanup.
- [ ] **P1 · Grok formatting.** Match a failing draft input and card with the original sender and receiver MIME. Isolate composer changes from backend changes one variable at a time. Check merged envelope headers separately from prose wrapping. Keep owner-only Send and strict header validation.
- [ ] **P1 · Gemini App installation.** On the next authorized sync, include the updated `SKILL.md`, `references/agents/gemini-app.md` and `references/inbound-triggers.md`. Read back the installed files and verify both watcher resource digests before using the new version.
- [ ] **P2 · Low-friction Gemini Skill Store sync.** Add a local helper (e.g., `scripts/pack_gemini_skill.py`) that checks whether recent commits changed any Gemini-facing files (`SKILL.md`, `references/agents/gemini-app.md`, `references/inbound-triggers.md`, or templates), reports which peers auto-sync via local symlinks (Antigravity, Codex, Dot, Grok) vs. whether Gemini App actually needs re-upload, and builds a clean upload zip excluding `.mts` and `__pycache__` with exact SHA-256 digests.
- [ ] **Duet.** Integrate asynchronous channels and bidirectional local CLI adapters.

## Awaiting acceptance

- [ ] **P0 · Antigravity.** Observe an empty Stage A followed by first acceptance on Stage B. Verify the send block and permitted draft fallback in a genuine unattended runtime. Cover competing receipts, conflicts and all F1–F9 failure paths live.
- [ ] **P1 · Gemini App.** Record SENT, first candidate, Fast-Path result, fallback ownership, cooldown and callback times in the originating session. Reconcile a manual scan without duplicating effects. Verify G1–G11, including closure notice and listener cleanup. The original missed wake remains unidentified.
- [ ] **Dot.** Repeat live F1–F9 on `trigger-v1.6`, including F2 with unverified identity and F6 with interrupted receipt delivery.
- [ ] **Grok.** Complete live F1–F9 with owner-approved sending.
- [ ] **Codex CLI.** When quota permits, verify write denial on fresh, resumed and previously unrestricted sessions. Keep unverified read-only profiles disabled.
