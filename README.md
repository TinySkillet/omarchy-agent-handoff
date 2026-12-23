# Agent Handoff

An [Omarchy](https://omarchy.org) shell plugin that moves a coding session between Claude Code and Codex.

When one agent hits its usage limit mid-task, pick the session from the bar and continue it in the other. The new agent opens in the same directory with your instructions, the latest plan, relevant decisions, test results and the current Git state.

## Features

- Transfers in both directions between Claude Code and Codex
- Lists recent local sessions and marks those stopped by a usage limit
- Shows the handoff and its estimated token count before you send it
- Three handoff sizes, from about 4,000 tokens to the full conversation
- Keeps a searchable local index, so the new agent can look up details left out of a smaller handoff
- Prepares handoffs locally, without calling a model

## Requirements

- Omarchy with shell plugin support (`omarchy plugin`)
- Python 3 at `/usr/bin/python3`
- [Claude Code](https://code.claude.com/docs) and [Codex CLI](https://github.com/openai/codex), both signed in

## Installation

```bash
omarchy plugin add https://github.com/TinySkillet/omarchy-agent-handoff.git --enable
```

Omarchy asks for confirmation and a bar position. The swap-arrows icon then appears on the bar.

Omarchy plugins run unsandboxed inside the shell, so review the code before enabling it.

### Usage-limit alerts (optional)

The panel detects usage limits whenever it refreshes. To highlight the bar icon as soon as Claude Code reaches one, merge this hook into `~/.claude/settings.json`:

```json
{
  "hooks": {
    "StopFailure": [
      {
        "matcher": "rate_limit",
        "hooks": [
          {
            "type": "command",
            "command": "/usr/bin/python3 ~/.config/omarchy/plugins/tinyskillet.agent-handoff/handoff.py hook",
            "timeout": 5
          }
        ]
      }
    ]
  }
}
```

### Better token estimates (optional)

By default, token counts are approximated from text length. For closer estimates, install [tiktoken](https://github.com/openai/tiktoken) and its vocabulary in the plugin's state directory. This uses [uv](https://docs.astral.sh/uv/):

```bash
state="${XDG_STATE_HOME:-$HOME/.local/state}/omarchy/agent-handoff"
mkdir -p "$state/tokenizer-cache"
uv pip install --python /usr/bin/python3 --target "$state/tokenizer" tiktoken
curl -fL https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken \
  -o "$state/tokenizer-cache/fb374d419588a4632f3f557e76b4b70aebbca790"
```

The long filename is the cache key tiktoken expects.

## Usage

1. Stop the original agent, or wait for it to finish its turn.
2. Click the swap-arrows icon and select a session. Use the search field or the **Interrupted** filter to narrow the list.
3. Check the worktree, latest request and handoff text.
4. Choose an account and a handoff size.
5. Select **Continue in Codex** or **Continue in Claude Code**.

**Copy handoff** puts the text on the clipboard. **Open original** resumes the session in its original agent.

### Handoff sizes

| Size | Target | Contents |
|---|---:|---|
| Compact (default) | 4,000 tokens | User instructions, latest plan, and selected decisions, failures, tests and changes |
| Detailed | 12,000 tokens | The same, with more explanation and tool output |
| Full | No target | All recovered conversation and evidence |

User instructions and the latest plan are kept even when they exceed the target. The panel tells you when this happens.

For Claude Code to Codex, Full uses Codex's session importer when available and otherwise sends the recovered text.

Counts cover the handoff text only. They use an OpenAI tokenizer or an approximation, so Claude's count will differ.

## Command line

The panel uses `handoff.py`, which you can also run directly:

```bash
cd ~/.config/omarchy/plugins/tinyskillet.agent-handoff
./handoff.py list
./handoff.py preview claude SESSION_ID main
./handoff.py evidence HANDOFF_ID --query "migration test"
./handoff.py evidence HANDOFF_ID --event E12
./handoff.py discard-previews
```

`list` prints session and account IDs, and `preview` prints the handoff ID as `key`. `discard-previews` deletes handoffs that were prepared but never launched. Run `./handoff.py --help` for all commands.

## Privacy

Handoffs and their indexes are stored in `$XDG_STATE_HOME/omarchy/agent-handoff`, or `~/.local/state/omarchy/agent-handoff` if that variable is unset. They stay there until you delete them.

Continuing a session sends its context to the other agent's provider. The plugin redacts common credential formats, but it cannot catch every secret. Codex's session importer reads the original transcript without redaction. Review the handoff before continuing if the session contains sensitive data.

## Limitations

- Only local sessions are supported.
- The list shows up to 60 sessions.
- Claude Code transcripts larger than 64 MiB cannot be transferred.
- The panel may not know whether a Codex session running elsewhere is still active. Stop it before continuing.

## Updating and removing

```bash
omarchy plugin update tinyskillet.agent-handoff
omarchy plugin remove tinyskillet.agent-handoff
```

After removing the plugin, delete the `StopFailure` hook if you added it, and the state directory if you no longer need your saved handoffs.

## Development

```bash
git clone https://github.com/TinySkillet/omarchy-agent-handoff.git
cd omarchy-agent-handoff
/usr/bin/python3 -m unittest -v test_handoff.py
omarchy plugin validate .
omarchy agent look plugin .
```

| File | Purpose |
|---|---|
| `BarWidget.qml` | Bar icon and panel |
| `handoff.py` | Session discovery, transfer and command line |
| `context_packet.py` | Handoff sizing, token counts and evidence search |
| `i18n/` | Interface text |

Issues and pull requests are welcome. Please include a test with changes to the Python code.

## License

[MIT](LICENSE)
