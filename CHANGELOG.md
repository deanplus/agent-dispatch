# Changelog

## Unreleased

### Parallel dispatch and receipts

- Separate ledgers by peer and task. A stable file lock protects each ledger across atomic replacements.
- Bind formal review requests to a revision, phase, round and reviewer set. Export one verified receipt with `--out-accepted-body`. Defer first acceptance when the scan contains a malformed candidate alongside a match.
- Use `dispatch_tool.py stats` to compare transport rounds, arrival times and empty polls. Formal reviews also report retries and time to the last required acceptance.

### Live mail check on 2026-12-26

One Codex session sent ordinary requests via Gmail and checked the inbox manually. The test used the nonstandard sender ID `codex`. Both peers replied. All three receipts passed the transport checks and retained `correlated_only` trust.

| Peer | Transport round | Sent to inbox | Inbox to local acceptance |
| --- | --- | ---: | ---: |
| Dot | 1 | 85 s | 19 s |
| Grok | 1 | 250 s | 29 s |
| Dot | 2 | 54 s | 12 s |

The first sends were 3 seconds apart, with 82 seconds in flight together. Grok's time includes manual approval. Rechecking the inbox left the counts unchanged. Automatic watchers and formal review grouping still need live checks.

Grok preserved all nine header lines and all 15 line-break probes in this run. In an earlier multipart failure, the plain text had spaces at four positions where the HTML preformatted text had newlines. The signed body already contained the merged lines. The responsible component remains unknown. Keep the short-ID limit and reject merged plain-text headers.
