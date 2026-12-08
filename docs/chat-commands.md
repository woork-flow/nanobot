# In-Chat Commands

Use these slash commands inside the WebUI, terminal chat, or connected chat apps:

| Command | Description |
|---------|-------------|
| `/new` | Stop the current task and start a new conversation |
| `/compact` | Summarize the current conversation context while keeping saved chat history |
| `/stop` | Stop the current task without cancelling its saved goal |
| `/goal <task>` | Start a sustained goal for this conversation |
| `/cancel_goal` | Cancel the active or blocked goal (also stops work on an active goal) |
| `/restart` | Restart the bot |
| `/status` | Show bot status |
| `/model` | Show the current model and available model presets |
| `/model <preset>` | Switch and save the model preset for this conversation |
| `/dream` | Run Dream memory consolidation now |
| `/dream-log` | Show the latest Dream memory change |
| `/dream-log <sha>` | Show a specific Dream memory change |
| `/dream-restore` | List recent Dream memory versions |
| `/dream-restore <sha>` | Restore memory to the state before a specific change |
| `/dream-prompt` | Show how Dream is guided for memory |
| `/dream-prompt init` | Create an editable Dream guide at `prompts/dream.md` |
| `/skill` | List enabled skills in text channels. In WebUI and TUI, use `$` instead. |
| `/trigger <name>` | Create a named local trigger for the current chat |
| `/pairing` | List pending pairing requests |
| `/pairing approve <code>` | Approve a pairing code |
| `/pairing deny <code>` | Deny a pending pairing request |
| `/pairing revoke <user_id>` | Revoke an approved user on the current channel |
| `/pairing revoke <channel> <user_id>` | Revoke an approved user on a specific channel |
| `/git [message]` | Commit the current workspace, pull with rebase, then push |
| `/read <filename>` | Show a Markdown file from the current workspace |
| `/help` | Show available commands |

## Commands and File Paths

Only recognized command names (case-insensitive) are handled as commands. Anything else—including file paths like `/tmp` or `/Users/alice/report.md`—is sent to the agent normally. If a folder happens to match a command name (like `/new`), add a trailing slash (`/new/`) or write it in a sentence (`Look at /new`).

In the WebUI, recognized commands run immediately even while a reply is in progress (so `/stop` does not wait in the queue).

## Pairing

When an unapproved user sends a DM on a pairing-enabled chat app, nanobot replies with a short **pairing code** (such as `ABCD-EFGH`) that expires in 10 minutes. Approve them from any authorized chat or in the WebUI:

```text
/pairing approve ABCD-EFGH
```

Use `/pairing` to see pending requests and `/pairing revoke <user_id>` to remove access later. See [Configuration: Pairing](./configuration.md#pairing) for setup options.

## Model Presets

Run `/model` to see your active model and available presets, or switch presets for the current conversation:

```text
/model fast
/model deep
/model default
```

Switching persists for future turns in this conversation (even across restarts) without affecting other conversations or interrupting a reply in progress. To add presets, open **Settings → Models** or see [Configuration: Model presets](./configuration.md#model-presets).

## Goals

Use `/goal <task>` to start a sustained goal. Only you can cancel a goal—either run `/cancel_goal` or expand the goal in the WebUI and click **Cancel goal**. Cancelling an active goal stops its work while keeping chat history; cancelling a blocked goal leaves unrelated replies running.

## Local Triggers

Create a local trigger inside the chat where future messages should appear:

```text
/trigger PR review
```

In the WebUI, copy the CLI command from the creation notification or find it later in **Automations**. In text channels, nanobot replies with the trigger ID and command:

```bash
nanobot trigger trg_8K4P2Q9X "Review PR #4502"
```

You can also pipe longer content from a script:

```bash
printf '%s\n' "Review the latest failed CI job" | nanobot trigger trg_8K4P2Q9X
```

For multiple instances, pass the same `--config` or `--workspace` used by the running gateway. Keep `nanobot gateway` running so trigger messages can be delivered. Manage existing triggers in the WebUI **Automations** view, and see [Automations](./automations.md) for delivery behavior and examples.

## Periodic Tasks (Heartbeat)

Heartbeat runs quiet background checks from `~/.nanobot/workspace/HEARTBEAT.md` every 30 minutes while `nanobot gateway` is running, and only messages you when something needs attention. Add tasks under `## Active Tasks` (or ask nanobot to add one for you):

```markdown
## Active Tasks

- Check weather forecast and notify me only if storms are expected
- Scan inbox for urgent emails and notify me if any are found
```

Remove completed tasks from the file when they are no longer needed. To change the interval or disable heartbeat, see [Configuration: Heartbeat](./configuration.md#gateway-heartbeat).

## Workspace Git Sync

`/git` backs up or shares the workspace by committing it and syncing with the
remote:

```text
/git
/git Fix the onboarding notes
```

The steps always run in this order: stage everything the workspace's own ignore
rules allow, commit, `git pull --rebase`, then `git push`. Without an explicit
message the commit is titled `nanobot sync @ YYYY-MM-DD HH:MM:SS` in the
configured timezone. An explicit message is used verbatim, including spaces,
line breaks, and text that starts with `-`.

The command runs in the workspace that applies to the current chat: a chat
bound to its own project syncs that project, and every other chat syncs the
configured default workspace. Select the repository root as the workspace.

`/git` acknowledges immediately and keeps working in the background, so other
chats stay responsive while a slow remote answers. The result is reported back
in the same chat:

- `Git ✓ synced` — with the command transcript for each step. A clean tree with
  nothing to commit is a success, not an error.
- `Git ✗ failed (exit N)` — with the failing step, the transcript, and a
  readable explanation. The sequence stops at the first real failure, so a
  broken commit is never pushed.

Failures are explained in plain terms, including: the workspace is not a Git
repository, no remote or upstream is configured, the remote is unreachable,
credentials or push rights were rejected, and a rebase conflict. Each Git step
is time-limited and never waits for interactive input, so credential prompts or
unknown host keys fail fast instead of hanging. A rebase conflict leaves the
workspace mid-rebase, and the reply says how to continue or abort.

Credentials are never echoed: tokens and passwords inside remote URLs are
redacted from the output.

**Access and availability.** `/git` pushes workspace content to a remote, so it
follows the same authorization as other chat commands: only user messages from senders your channel
accepts — the allowlist, a `*` allow-all entry, or an approved pairing — can run
it. It is available in every channel that supports slash commands (including the
WebUI). Ignore rules are respected as-is: `/git` stages what the workspace's own
`.gitignore` allows and never weakens it to make a sync succeed.

## Reading Workspace Markdown

`/read` prints a Markdown file from the workspace:

```text
/read NANOBOT.md
/read docs/notes.md
```

Paths resolve against the current chat's workspace and support subdirectories.
Only `.md` files are served, and the file must stay inside that workspace even
when `tools.restrictToWorkspace` is disabled — absolute paths, `..` traversal,
and symlinks that point outside are refused. Large files are truncated with a
notice, and content that is not UTF-8 text is reported rather than dumped. The
command is read-only and always replies with a readable message; it never
changes a file or the workspace boundary. Like other commands, `/read` is
available only to senders your channel accepts, in every channel that supports
slash commands.
