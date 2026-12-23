# Agent Handoff for Omarchy

A native Omarchy panel for continuing development sessions across Claude Code and Codex. Open the swap-arrows icon on the bar, search or select an interrupted session, review the workspace and recovered context, then choose the destination agent.

The panel uses the same native Quickshell controls and theme tokens as Omarchy's Agents panel. It lists recent local sessions and marks recorded rate-limit failures. A small private session-metadata cache makes the panel open immediately, with on-demand background refresh, lazy creation of the detail view and release of panel content when it closes. There is no resident handoff helper process or periodic session polling while the panel is closed.

## Transfer modes

- Claude Code to Codex **Full conversation** uses Codex's official session import. The existing history is accessible in the new Codex thread.
- **Focused context** prepares a local handoff document for either direction. The receiving agent opens in the original working directory with instructions to read the document, verify prior work and resume the latest task.

The document includes available user prompts, plans, assistant explanations, tool outcomes, workspace changes and test evidence. Earlier handoff documents are referenced during subsequent switches. Preparation uses local session data and Git metadata. Normal destination agent usage begins when the new agent processes the continuation prompt. Full conversation mode imports the selected native history, including any sensitive historical content it contains. Focused mode applies best-effort redaction and bounds large results.

Pause the originating agent before switching. Claude's `StopFailure` hook writes a local notification event. Saved Claude and Codex quota errors are also recognized when the panel refreshes. Live activity of separately running Codex clients may appear as unknown.

## Local files

- Development source is in `~/Work/omarchy-agent-handoff`.
- Installed plugin is in `~/.config/omarchy/plugins/tinyskillet.agent-handoff`.
- Private prepared documents, transfer records and failure events are under `~/.local/state/omarchy/agent-handoff` (or the configured XDG state directory).
- The installed Claude `StopFailure` hook invokes the plugin's `handoff.py hook` command with the `rate_limit` matcher. It uses no model requests.

The helper can also be used directly from a terminal. `list`, `preview`, `continue`, `open`, `copy`, and `discard-previews` are supported; use `handoff.py --help` for arguments. `discard-previews` removes unlaunched preview documents while keeping documents referenced by launched handoffs.

## Verification

Run `/usr/bin/python3 -m unittest -v test_handoff.py` in the development directory. The tests use synthetic session data and mocked launch targets. Omarchy's manifest validator and bar preview also support the installed plugin directory.
