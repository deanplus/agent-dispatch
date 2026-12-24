# Agent Adapter: xAI Grok Bot (`grok`)

- **Canonical ID & Aliases**: `grok` (aliases: `grok_bot`, `grok-bot`, `/to-grok`, `/to-agent grok`)
- **Adapter File**: `references/agents/grok.md`
- **Integration Status**: `planned` (`[DISPATCH]` automated wake-up trigger is not yet integrated; currently supports generating standard manual dispatch artifacts only)
- **Supported Roles**: Transitional dispatch target (manual paste or drop into a user-specified shared directory)
- **Envelope Template**: `assets/templates/envelope-file-drop.md`
- **Verification Basis**: Sync directory boundaries verified against an existing local workflow configuration; automated `[DISPATCH]` wake-up has not been empirically tested.

## 1. Verified Environment Scope & Channel Gaps

- **Workflow-Specific Configuration (Not a Platform-Wide Default)**: In a configured cloud-box workflow, the remote Grok Box (`/home/box/...`) syncs only with explicitly configured local subdirectories (via `CopyToBox` / `CopyFromBox`) and designated cloud backup folders; unconfigured local directories (such as `~/projects/...`) are not automatically mirrored.
- **Wake-Up Channel Status**: Grok Bot currently has neither a dedicated task inbox nor a deployed `trigger-v1.6` persistent listener rule.

## 2. Deterministic Fallback While `planned`

When the user invokes `/to-grok` or `/to-agent grok`, never guess an email address or claim automated wake-up:

1. Generate a complete Markdown dispatch artifact using `assets/templates/envelope-file-drop.md` containing all **9 required top-level protocol fields** (`protocol`, `kind`, `task_slug`, `request_id`, `in_reply_to`, `from`, `to: grok`, `mode`, `reply_policy`);
2. Write the file only if the user explicitly specifies a readable/writable output path inside a currently mounted directory; if referencing local directories inaccessible to Grok Box, remind the user to sync the materials to an explicitly readable path first;
3. Output a copy-pasteable trigger snippet in chat for the Grok Bot window, and explicitly state: "Grok automated wake-up is currently `planned`; a standard dispatch artifact has been generated for manual triggering."

## 3. Prerequisites for Next-Phase Integration

- Select a controlled wake-up transport (e.g., `dispatch/grok/inbox/` queue polling on Grok Box or a trusted message bridge);
- Implement platform-level positive source verification aligned with `inbound-triggers.md` (the strict `trigger-v1.6` authentication baseline), unique top 9-field parsing, 5-way original-request receipt matching, `(from, to, task_slug, request_id)` two-stage idempotent tracking, and `F1–F9` acceptance testing.
