# Agent Adapter: Anthropic Claude Duet (`duet`)

- **Canonical ID & Aliases**: `duet` (aliases: `claude_duet`, `claude-duet`, `/to-duet`, `/to-agent duet`)
- **Adapter File**: `references/agents/duet.md`
- **Integration Status**: `planned` (`[DISPATCH]` online listener and receipt channel are not yet configured; currently supports generating standard manual dispatch artifacts only)
- **Supported Roles**: Transitional dispatch target (manual drop into a designated Duet Channel)
- **Envelope Template**: `assets/templates/envelope-file-drop.md`
- **Verification Basis**: Documented from official product architecture (channel-based contexts and outbound approval gates); automated `[DISPATCH]` send/receive has not been empirically tested.

## 1. Known Product Architecture & Integration Constraints

- **Channel-Based Contexts**: Claude Duet isolates context and persistent memory per project or responsibility via independent Channels, making it well suited to map one `task_slug` to a dedicated Channel (or route from a unified intake Channel), with optional handoff to new or Remote Control `Claude Code` sessions.
- **Approval Gates & Exfiltration Protection**: Runs inside isolated cloud VMs and cloud browsers; outbound emails, writes to external SaaS, or potentially sensitive data egress are gated by exfiltration protection and human approval prompts—never assume silent, unconfirmed automatic outbound email replies.

## 2. Deterministic Fallback While `planned`

When the user invokes `/to-duet` or `/to-agent duet`:

1. **Never guess a recipient email address or send an email directly**;
2. Generate a complete Markdown dispatch artifact using `assets/templates/envelope-file-drop.md` containing all **9 required top-level protocol fields** (`protocol`, `kind`, `task_slug`, `request_id`, `in_reply_to`, `from`, `to: duet`, `mode`, `reply_policy`);
3. Write the file if the user specified an output path inside a currently mounted directory; otherwise output the structured dispatch inline in chat ready to paste into the target Claude Duet Channel, and explicitly state: "Automated Claude Duet dispatch is not yet integrated (`status: planned`); a standard manual dispatch artifact has been generated."
