---
protocol: agent-dispatch/v1
kind: "<request | receipt>"
task_slug: "<lowercase_letters_digits_underscores_1_to_48>"
request_id: "<lowercase_letters_digits_underscores_1_to_64>"
in_reply_to: "<none | original_request_id>"
from: "<canonical_source_agent_id>"
to: "<canonical_target_agent_id>"
mode: "<new | followup>"
reply_policy: "<no-reply | reply-once>"
# Optional transport metadata (not part of the 9 core protocol validation fields):
created_at: "<YYYY-MM-DDTHH:mm:ssZ>"
---

# [DISPATCH][<task_slug>] <Short task title (MUST end with [receipt] when kind is receipt; MUST NOT when kind is request)>

## Task Objective

<Insert the corresponding payload from task-payloads.md; do not repeat control header fields in the body>

## Reference Pointers

- `<Canonicalized ~/ local path or explicit authorized Google Drive URL; use none if not applicable>`

## Output Requirements

1. <Expected deliverable format, explicit verdict field (such as review_verdict), or target file path>
2. <Reporting expectations in the peer's native UI, plus receipt instructions strictly matching reply_policy in frontmatter>
