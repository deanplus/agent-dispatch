# Agent Adapter: Host-Local Synchronous CLI Transport (`agy_cli` / `codex_cli`)

> **Scope Tag: `host-local CLI only`** — Cloud-hosted runtimes (such as Gemini App) lack local `agy`/`codex` binaries and MUST NOT load this adapter or attempt to invoke `scripts/local_cli_transport.mts`.

- **Canonical IDs**:
  - `agy_cli`: Local Antigravity CLI (`agy -p ... --output-format stream-json`), distinct from `antigravity` (the Gmail asynchronous host adapter in `references/agents/antigravity.md`).
  - `codex_cli`: Local OpenAI Codex CLI (`codex exec ... --json --output-last-message <file>`).
- **Adapter File**: `references/agents/local-cli.md`
- **Transport Implementation**: `scripts/local_cli_transport.mts` (Node 22+ zero-dependency TypeScript module + standalone CLI)
- **Integration Status**: `active` (host-local synchronous subprocess transport only; NOT a 9-field email envelope target and mounts zero inbox watchers)
- **Transport Channel**: Direct local process invocation (`spawn(..., { shell: false, stdio: ['ignore', 'pipe', 'ignore'] })`), native session UUID resume (`--conversation <uuid>` / `exec resume <uuid>`), structured JSONL event parsing, and isolated `0600` report output. Do **NOT** wrap local CLI prompts in the `agent-dispatch/v1` 9-field email envelope.

## 1. Permission profiles and enforcement boundaries

`local_cli_transport.mts` always reconstructs the authoritative `argv` from structured options + `permissionProfile` (defaulting strictly to `read-only`). When an upper-layer caller passes a precomputed `expectedCommand` (for example from a `plan` phase), `runCliCommand` enforces exact element-by-element equality against the rebuilt `argv` before spawning—preventing any entry point from bypassing the selected `permissionProfile`.

| Agent | Profile | CLI Flags | Enforcement and limitations |
| :--- | :--- | :--- | :--- |
| **`agy_cli`** | `read-only` (default) | `--mode plan --sandbox --settings '{"enableTerminalSandbox":true,"allowNonWorkspaceAccess":false,"permissions":{"deny":["write_file(*)","edit_file(*)","command(*)","unsandboxed(*)","mcp(*)","subagent(*)"]}}' --output-format stream-json -p <prompt>` | Require explicit deny rules. `--mode plan --sandbox` alone permits writes on `agy 1.6.4`. The client checks edits against `write_file(*)` and ignores `subagent(*)`, though `self` subagents inherit the parent settings. The transport probes `agy --version`, reports `cliVersion` and refuses versions outside `VERIFIED_AGY_READ_ONLY_VERSIONS`. Requalify any upgrade. |
| **`agy_cli`** | `read-only-git` (explicit opt-in for trusted Git worktrees) | `--mode plan --sandbox --settings <buildAgyReadOnlyGitSettings()> --output-format stream-json -p <prompt>` | Requires `darwin` and a verified `agy` version. Permits only 10 pure-query Git subcommands (`status`, `diff`, `log`, `show`, `rev-parse`, `merge-base`, `rev-list`, `diff-tree`, `show-ref`, `blame`) up to `MAX_TOKENS = 8`, with deterministic RE2 complement `deny` rules covering: (1) all non-`git` commands (overriding Global/Shared/Project user `permissions.allow`), (2) all other `git` subcommands and global options (`-c`, `-C`, `--git-dir`, etc.), (3) `>= 9` tokens, (4) per-subcommand positive flag allowlists across slots `3..8` (no `=` flags; eliminates cross-subcommand hazards like `git blame -S <revs-file>`), and (5) absolute/`~`/`..`/`rev:/abs` positional escapes. Pre-launch gates fail closed on `--non-git`, `GIT_*` repo/exec/config override env vars (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_NAMESPACE`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`, `GIT_EXEC_PATH`, `GIT_EXTERNAL_DIFF`, `GIT_SSH_COMMAND`; host-injected `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_*`/`GIT_CONFIG_VALUE_*` are stripped from the child environment), non-Git dirs, subdirectories of a parent repo, non-`darwin` platforms, or unverified `agy` versions. Defense-in-depth denies `write_file(*)`, `write_file(/tmp)`, `write_file(/private/tmp)`, `write_file(<realpath(tmpdir())>)`, `unsandboxed(*)`, `mcp(*)`, `execute_url(*)`, and `read_url(*)`. **Boundaries**: strictly for **trusted Git worktree roots** (a malicious `.git/config` can still trigger configured helpers); does **not** permit running project tests or arbitrary code; does **not** claim absolute OS process-level zero-write isolation or suppress pre-existing Shared `read_file` grants. |
| **`agy_cli`** | `unrestricted` (explicit caller opt-in only) | `--mode accept-edits --dangerously-skip-permissions --settings '{"enableTerminalSandbox":false,"allowNonWorkspaceAccess":true}' --output-format stream-json -p <prompt>` | Requires an explicitly authorized upper-layer workflow. |
| **`codex_cli`** | `read-only` (default) / `read-only-git` | Disabled | `buildCliCommand` refuses to launch either profile. Successful flag parsing alone cannot establish write denial. |
| **`codex_cli`** | `unrestricted` (explicit caller opt-in only) | `exec [-m <model>] [-c model_reasoning_effort="<effort>"] -c web_search="live" --dangerously-bypass-approvals-and-sandbox --json --output-last-message <report> [--skip-git-repo-check] [resume <uuid>] <prompt>` | Requires explicit authorization. Global `exec` flags precede `resume <uuid>`. Do not forward the root `--search` flag to `exec`. |

## 2. Responsibility Boundary (Transport vs. Upper-Layer Workflows)

- **Owned by `local_cli_transport.mts`**:
  - Validating target (`agy_cli` / `codex_cli`), permission profile (`read-only` default vs `unrestricted`), and non-empty prompt/cwd;
  - Building exact `argv` without shell interpolation, enforcing `expectedCommand` parity, and requiring **strict native UUIDs** on both input `resume` (rejected before spawn) and emitted `session` IDs (rejected before `onStarted`/success);
  - Parsing stdout JSONL streams (`init`/`result` for `agy_cli`, `thread.started`/`turn.completed`/`turn.failed` for `codex_cli`), verifying session UUID continuity on `resume`, and enforcing **private regular `0600` report files** (no symlink following via `lstatSync` + `O_NOFOLLOW` + `fchmodSync(0o600)`) for **both** CLIs (including tightening retained failure artifacts);
  - Rejecting repeated/conflicting standalone CLI flags (e.g., duplicate `--permission`), suppressing native CLI stderr, and returning bounded structured diagnostics (`exitCode`, `signal`, `terminal`, `responseType`, `responseBytes`, `problems`, `retry: false`) on any non-zero exit, signal, malformed JSON, missing terminal event, session mismatch, post-completion event, or blank response. Never auto-retry failures.
- **Owned strictly by upper-layer workflows (never hardcoded here)**:
  - Default model/effort pairing, business phase/round caps, prompt templates, approval text, `plan -> run` hash locks (callers SHOULD verify the approved `realpath` and SHA-256 of `local_cli_transport.mts` **before** importing/evaluating the module), Git workspace snapshots/parent-chain checks, and external review archiving.

## 3. Standalone CLI Usage

For general host-local read-only dispatch outside specialized workflows:

```bash
node --experimental-strip-types skills/agent-dispatch/scripts/local_cli_transport.mts send \
  --to agy_cli \
  --cwd /path/to/workspace \
  --prompt-file /path/to/prompt.txt
```

- `--permission` defaults to `read-only` (explicitly pass `--permission read-only-git` for trusted Git worktree root inspection on `agy_cli`, or `--permission unrestricted` only under authorized workflows).
- Optional flags: `--model <model>`, `--effort <effort>`, `--resume <session_id>`, `--non-git`.
- Emits NDJSON (`started`, then `received` or `failed`) to stdout; exits `0` on verified non-empty delivery and `1` on any error.
