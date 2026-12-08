"""Workspace Git sync and Markdown commands."""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from loguru import logger

from nanobot.bus.events import OutboundMessage
from nanobot.command.results import command_reply
from nanobot.command.router import CommandContext
from nanobot.security.workspace_policy import WorkspaceBoundaryError, resolve_allowed_path
from nanobot.utils.cancellation import shield_and_drain

_WORKSPACE_UNAVAILABLE_MESSAGE = "Cannot resolve the workspace for this session."


async def _effective_workspace(ctx: CommandContext) -> Path:
    resolver = ctx.loop.workspace_scopes
    session = ctx.session
    if session is None and ctx.msg.channel == resolver.scoped_channel:
        session = await ctx.loop.sessions.state.read_header(ctx.key)
    return resolver.for_turn(
        channel=ctx.msg.channel,
        message_metadata=ctx.msg.metadata,
        session_metadata=session.metadata if session is not None else None,
    ).project_path


def _command_outbound(ctx: CommandContext, content: str, *, render_as_text: bool = True) -> OutboundMessage:
    command = ctx.raw.split(maxsplit=1)[0].partition("@")[0].lower()
    return command_reply(ctx.msg, command, content, metadata={"render_as": "text"} if render_as_text else None)


# --- /git -------------------------------------------------------------------

# Every step is bounded so a credential prompt, an unreachable remote, or a
# hung host-key check cannot keep the workspace sync waiting forever.
_GIT_STEP_TIMEOUT_S = 120
_GIT_EXIT_TIMEOUT = 124
_GIT_LOCKS: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()

_GIT_NOT_INSTALLED_MESSAGE = "Git is not installed (`git` not found on PATH)."

_GIT_NOT_A_REPO_HINT = (
    "This workspace is not a Git repository, so there is nothing to sync.\n\n"
    "Run `git init` (and add a remote) in the workspace, or point this chat at "
    "a workspace that is already a repository."
)
_GIT_NO_REMOTE_HINT = (
    "No usable remote is configured for this workspace, so the sync stopped "
    "before contacting one.\n\n"
    "Add a remote with `git remote add origin <url>` and make sure the current "
    "branch tracks it, then run `/git` again."
)
_GIT_AUTH_HINT = (
    "The remote rejected the credentials or the access rights, so nothing was "
    "pushed.\n\n"
    "Check that this host can authenticate non-interactively (SSH key, "
    "credential helper, or token) and that it may push to this branch. nanobot "
    "never prompts for credentials, so an interactive login cannot complete here."
)
_GIT_UNREACHABLE_HINT = (
    "The remote could not be reached, so nothing was pushed.\n\n"
    "Check the network path and the remote URL from this host, then run `/git` "
    "again. Your local commit, if any, is still in place."
)
_GIT_PULL_CONFLICT_HINT = (
    "`git pull --rebase` stopped on a conflict, so nothing was pushed.\n\n"
    "The workspace is left mid-rebase with conflict markers in the affected "
    "files. Resolve them, then run `git rebase --continue` — or "
    "`git rebase --abort` to return to the state before this `/git` — and run "
    "`/git` again once the rebase is finished."
)
_GIT_HOST_KEY_HINT = (
    "The SSH connection could not be established without interaction, so "
    "nothing was pushed.\n\n"
    "Accept the host key once from a shell on this host (or add it to "
    "`known_hosts`), then run `/git` again."
)

_GIT_CONFLICT_MARKERS = (
    "could not apply",
    "fix conflicts",
    "conflict",
    "unmerged",
    "rebase in progress",
)
_GIT_NO_REMOTE_MARKERS = (
    "no remote repository specified",
    "there is no tracking information",
    "no configured push destination",
    "does not appear to be a git repository",
)
_GIT_AUTH_MARKERS = (
    "could not read from remote repository",
    "permission denied",
    "authentication failed",
    "invalid username or password",
    "could not read username",
    "terminal prompts disabled",
    "correct access rights",
    " 403",
)
_GIT_UNREACHABLE_MARKERS = (
    "connection refused",
    "could not resolve host",
    "connection timed out",
    "network is unreachable",
)

# Redact credentials that Git can echo back, e.g. remote URLs carrying a token.
_GIT_URL_CREDENTIAL_RE = re.compile(
    r"([a-z][a-z0-9+.-]*://)[^/\s@]+@",
    re.IGNORECASE,
)
_GIT_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_|github_pat_|glpat-|xox[baprs]-)[A-Za-z0-9_-]{6,}\b",
)


def _redact_git_text(text: str) -> str:
    """Strip credentials and tokens from Git output before it reaches a chat."""
    if not text:
        return text
    redacted = _GIT_URL_CREDENTIAL_RE.sub(r"\1***@", text)
    return _GIT_TOKEN_RE.sub("***", redacted)


def _git_env() -> dict[str, str]:
    """Environment for Git steps: non-interactive, bounded, stable messages."""
    env = dict(os.environ)
    for key in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX", "GIT_NAMESPACE"):
        env.pop(key, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "Never"
    env["LC_ALL"] = "C"
    ssh_command = env.get("GIT_SSH_COMMAND") or "ssh"
    if "BatchMode" not in ssh_command:
        ssh_command = f"{ssh_command} -o BatchMode=yes"
    env["GIT_SSH_COMMAND"] = ssh_command
    return env


@dataclass(frozen=True)
class _GitStep:
    """One Git invocation, recorded for the user-facing transcript."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    visible: bool = True

    def echo(self) -> str:
        command = _redact_git_text(" ".join(shlex.quote(part) for part in self.argv))
        body = _redact_git_text("\n".join(part for part in (self.stdout.strip(), self.stderr.strip()) if part))
        if self.timed_out:
            body = f"{body}\n(timed out after {_GIT_STEP_TIMEOUT_S}s)".strip()
        return f"$ {command}\n{body}".strip() if body else f"$ {command}"

    @property
    def output(self) -> str:
        return f"{self.stdout}\n{self.stderr}".lower()


def _run_git_step(
    argv: list[str],
    workspace: Path,
    env: dict[str, str],
    *,
    visible: bool = True,
) -> _GitStep:
    """Run one Git step with a hard timeout and no chance of a prompt."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, workspace-scoped cwd
            argv,
            cwd=str(workspace),
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_STEP_TIMEOUT_S,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        return _GitStep(
            argv=tuple(argv),
            returncode=_GIT_EXIT_TIMEOUT,
            stdout=_decode_git_output(exc.stdout),
            stderr=_decode_git_output(exc.stderr),
            timed_out=True,
            visible=visible,
        )
    except OSError as exc:
        # A missing working directory surfaces here; report it as a step
        # failure instead of blaming the Git binary, which is checked up front.
        return _GitStep(
            argv=tuple(argv),
            returncode=1,
            stderr=exc.strerror or str(exc),
            visible=visible,
        )
    return _GitStep(
        argv=tuple(argv),
        returncode=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        visible=visible,
    )


def _decode_git_output(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _git_step_hint(step: str, result: _GitStep) -> str:
    """Translate raw Git failures into something a user can act on."""
    output = result.output
    if result.timed_out:
        if step == "git push":
            return "Git push timed out. Check the remote branch before retrying."
        return (
            f"`{step}` did not finish within {_GIT_STEP_TIMEOUT_S}s and was "
            "cancelled. Nothing was pushed.\n\n"
            "This usually means the remote is unreachable or a prompt was "
            "waiting for input; run the same step from a shell on this host to "
            "see what it needs."
        )
    if "not a git repository" in output:
        return _GIT_NOT_A_REPO_HINT
    if "host key verification failed" in output or "batchmode" in output:
        return _GIT_HOST_KEY_HINT
    if step == "git pull --rebase" and _git_has_conflict(output):
        return _GIT_PULL_CONFLICT_HINT
    # A remote that is configured but unreachable or unauthorized is an access
    # problem; a missing remote or upstream is a configuration problem. Check
    # the configuration markers first so they are not reported as auth failures.
    if any(marker in output for marker in _GIT_NO_REMOTE_MARKERS):
        return _GIT_NO_REMOTE_HINT
    if any(marker in output for marker in _GIT_UNREACHABLE_MARKERS):
        return _GIT_UNREACHABLE_HINT
    if any(marker in output for marker in _GIT_AUTH_MARKERS):
        return _GIT_AUTH_HINT
    return f"`{step}` failed (exit {result.returncode})."


def _git_has_conflict(output: str) -> bool:
    return any(marker in output for marker in _GIT_CONFLICT_MARKERS)


@dataclass(frozen=True)
class _GitSyncOutcome:
    """Result of the fixed stage → commit → pull → push sequence."""

    returncode: int
    steps: tuple[_GitStep, ...]
    failed_step: str | None = None
    hint: str | None = None
    state: str | None = None
    no_changes: bool = False


def _git_sync(workspace: Path, message: str) -> _GitSyncOutcome:
    """Commit the workspace, rebase onto the remote, then push.

    Only "nothing to commit" is tolerated; every other failure stops the
    sequence so a broken commit is never pushed.
    """
    env = _git_env()
    steps: list[_GitStep] = []

    def run(argv: list[str], *, visible: bool = True) -> _GitStep:
        result = _run_git_step(argv, workspace, env, visible=visible)
        steps.append(result)
        return result

    if not workspace.is_dir():
        return _GitSyncOutcome(
            returncode=1,
            steps=tuple(steps),
            hint=(
                f"The workspace `{workspace}` does not exist, so there is "
                "nothing to sync."
            ),
        )
    probe = run(["git", "rev-parse", "--show-toplevel"], visible=False)
    if probe.returncode != 0:
        return _GitSyncOutcome(
            returncode=probe.returncode or 128,
            steps=tuple(steps),
            hint=_GIT_NOT_A_REPO_HINT,
        )

    if Path(probe.stdout.strip()).resolve() != workspace:
        return _GitSyncOutcome(
            returncode=1, steps=tuple(steps),
            hint="Select the Git repository root as this session’s workspace before running `/git`.",
        )

    operation = run([
        "git", "rev-parse", "--git-path", "rebase-merge", "--git-path", "rebase-apply",
        "--git-path", "MERGE_HEAD", "--git-path", "CHERRY_PICK_HEAD", "--git-path", "REVERT_HEAD",
    ], visible=False)
    if operation.returncode != 0:
        return _GitSyncOutcome(returncode=operation.returncode, steps=tuple(steps), hint="Cannot inspect Git state.")
    if any((workspace / path).exists() for path in operation.stdout.splitlines() if path):
        return _GitSyncOutcome(
            returncode=1, steps=tuple(steps),
            hint="Finish or abort the Git operation already in progress before running `/git` again.",
        )

    staged = run(["git", "add", "-A"])
    if staged.returncode != 0:
        return _GitSyncOutcome(
            returncode=staged.returncode,
            steps=tuple(steps),
            failed_step="git add -A",
            hint=_git_step_hint("git add -A", staged),
        )

    # A clean tree is the only non-failure exit from the commit step.
    no_changes = run(["git", "diff", "--cached", "--quiet"], visible=False).returncode == 0
    if not no_changes:
        commit = run(["git", "commit", "--cleanup=verbatim", "-m", message])
        if commit.returncode != 0:
            return _GitSyncOutcome(
                returncode=commit.returncode,
                steps=tuple(steps),
                failed_step="git commit",
                hint=_git_step_hint("git commit", commit),
            )

    pull = run(["git", "pull", "--rebase"])
    if pull.returncode != 0:
        conflicted = _git_has_conflict(pull.output)
        state = None
        if conflicted:
            status = _run_git_step(
                ["git", "status", "--short", "--branch"],
                workspace,
                env,
                visible=False,
            )
            state = _redact_git_text(status.stdout.strip() or status.stderr.strip()) or None
        return _GitSyncOutcome(
            returncode=pull.returncode,
            steps=tuple(steps),
            failed_step="git pull --rebase",
            hint=_git_step_hint("git pull --rebase", pull),
            state=state,
            no_changes=no_changes,
        )

    push = run(["git", "push"])
    if push.returncode != 0:
        return _GitSyncOutcome(
            returncode=push.returncode,
            steps=tuple(steps),
            failed_step="git push",
            hint=_git_step_hint("git push", push),
            no_changes=no_changes,
        )

    return _GitSyncOutcome(returncode=0, steps=tuple(steps), no_changes=no_changes)


def _format_git_sync(workspace: Path, outcome: _GitSyncOutcome) -> str:
    """Render a `/git` result: status line, command transcript, then guidance."""
    if outcome.returncode == 0:
        header = "Git ✓ synced"
    else:
        header = f"Git ✗ failed (exit {outcome.returncode})"
        if outcome.failed_step:
            header += f" at `{outcome.failed_step}`"

    transcript = "\n".join(step.echo() for step in outcome.steps if step.visible)
    lines = [header, f"Workspace: `{workspace}`", ""]
    if transcript:
        fence = _markdown_fence(transcript)
        lines += [fence, transcript, fence]
    if outcome.no_changes and outcome.returncode == 0:
        lines += ["", "No local changes to commit; the working tree was already clean."]
    if outcome.hint:
        lines += ["", outcome.hint]
    if outcome.state:
        fence = _markdown_fence(outcome.state)
        lines += ["", "Current repository state:", fence, outcome.state, fence]
    return "\n".join(lines)


def _default_git_message(ctx: CommandContext) -> str:
    """Build the timestamped default commit message in the runtime timezone."""
    tz_name = ctx.loop.context.timezone
    try:
        tz = ZoneInfo(tz_name) if tz_name else None
    except (ValueError, ZoneInfoNotFoundError):
        tz = None
    now = datetime.now(tz) if tz is not None else datetime.now().astimezone()
    return f"nanobot sync @ {now.strftime('%Y-%m-%d %H:%M:%S')}"


async def cmd_git(ctx: CommandContext) -> OutboundMessage:
    """Sync the admitted user's workspace and send the report to the same chat."""
    ctx.record_exchange = False
    if not ctx.is_user_turn:
        return _command_outbound(ctx, "Only an authorized user can run `/git` from a chat.")
    if shutil.which("git") is None:
        return _command_outbound(ctx, _GIT_NOT_INSTALLED_MESSAGE)
    try:
        workspace = (await _effective_workspace(ctx)).resolve()
    except Exception:
        logger.exception("Cannot resolve workspace for /git")
        return _command_outbound(ctx, _WORKSPACE_UNAVAILABLE_MESSAGE)
    # The router normalizes the command name for dispatch. Read the original
    # message here so whitespace in a user-supplied commit message survives.
    original = ctx.msg.content
    prefix = re.match(r"\s*/git(?:@[^\s]+)?\s", original, flags=re.IGNORECASE)
    message = original[prefix.end():] if prefix else ""
    if not message.strip():
        message = _default_git_message(ctx)
    msg = ctx.msg

    async def run_sync() -> None:
        lock = _GIT_LOCKS.setdefault(workspace, asyncio.Lock())
        try:
            async with lock:
                outcome = await shield_and_drain(asyncio.to_thread(_git_sync, workspace, message))
            content = _format_git_sync(workspace, outcome)
        except Exception:
            logger.exception("Git sync failed for {}", workspace)
            content = (
                f"Git ✗ failed\n\nWorkspace: `{workspace}`\n\n"
                "The sync could not be completed because of an internal error. Check the gateway log for details."
            )
        await ctx.loop.bus.publish_outbound(command_reply(
            msg, "/git", content, notification_id=f"command-result:{uuid4().hex}",
        ))

    ctx.after_reply = lambda: ctx.loop.schedule_background(run_sync())
    return _command_outbound(
        ctx, f"Git syncing `{workspace}`…\n\nCommit → pull --rebase → push; the result follows in this chat.",
    )


# --- /read ------------------------------------------------------------------

# Bound the echoed body so a huge workspace file cannot flood a chat channel.
# The byte cap keeps the in-memory read bounded too; four bytes per character
# covers the widest UTF-8 sequence, so truncation never loses visible content.
_READ_MAX_CHARS = 64_000
_READ_MAX_BYTES = _READ_MAX_CHARS * 4
_READ_OUTSIDE_HINT = (
    "Only files inside this session's workspace can be read, regardless of the "
    "workspace restriction setting."
)


def _read_text_file(path: Path) -> tuple[str, bool]:
    """Read *path* as bounded UTF-8 text.

    Returns the decoded text and whether reading stopped early at the byte cap.
    Binary or non-UTF-8 content raises ``UnicodeError``.
    """
    with path.open("rb") as handle:
        data = handle.read(_READ_MAX_BYTES + 1)
    capped = len(data) > _READ_MAX_BYTES
    if capped:
        data = data[:_READ_MAX_BYTES]
    if b"\x00" in data[:8192]:
        raise UnicodeError("binary content")
    if not capped:
        return data.decode("utf-8"), False
    # The byte cap can split a multi-byte sequence; drop only the partial tail.
    for trim in range(4):
        if trim:
            data = data[:-1]
        try:
            return data.decode("utf-8"), True
        except UnicodeDecodeError:
            continue
    raise UnicodeError("binary content")


def _markdown_fence(text: str) -> str:
    """Return a backtick fence long enough to wrap *text* verbatim."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    return "`" * max(3, longest + 1)


async def cmd_read(ctx: CommandContext) -> OutboundMessage:
    """Print a Markdown file from the session workspace.

    Usage: /read <filename>

    Paths resolve against the session's workspace and must stay inside it even
    when workspace restriction is disabled; only ``.md`` files are served. The
    command is read-only and always replies with a readable message instead of
    raising into the agent loop.
    """
    ctx.record_exchange = False
    name = ctx.args.strip()
    if not name:
        return _command_outbound(
            ctx,
            "Usage: /read <filename>\n\nRead a Markdown file from the workspace.",
        )

    try:
        workspace = await _effective_workspace(ctx)
    except Exception:
        logger.exception("Cannot resolve workspace for /read")
        return _command_outbound(ctx, _WORKSPACE_UNAVAILABLE_MESSAGE)

    try:
        path = Path(name).expanduser()
        if path.anchor:
            raise WorkspaceBoundaryError(name)
        resolved = resolve_allowed_path(
            name,
            workspace=workspace,
            allowed_root=workspace,
            strict=False,
        )
        display = resolved.relative_to(workspace).as_posix()
        if resolved.is_dir():
            return _command_outbound(ctx, f"`{display}` is a directory, not a Markdown file.")
        if resolved.suffix.lower() != ".md":
            return _command_outbound(
                ctx,
                f"Refused: `{display}` is not a Markdown file (only `.md` is supported).",
            )
        if not resolved.is_file():
            return _command_outbound(ctx, f"File not found: `{display}`")
        try:
            text, byte_capped = await asyncio.to_thread(_read_text_file, resolved)
        except PermissionError:
            return _command_outbound(ctx, f"Permission denied: cannot read `{display}`.")
        except UnicodeError:
            return _command_outbound(
                ctx,
                f"Cannot read `{display}`: the file is not UTF-8 text "
                "(binary content or another encoding).",
            )
        except OSError as exc:
            return _command_outbound(
                ctx,
                f"Failed to read `{display}`: {exc.strerror or exc.__class__.__name__}.",
            )
    except WorkspaceBoundaryError:
        return _command_outbound(
            ctx,
            f"Cannot read `{name}`: it is outside the workspace.\n\n{_READ_OUTSIDE_HINT}",
        )
    except Exception:
        logger.exception("Cannot read {!r} from {}", name, workspace)
        return _command_outbound(ctx, f"Cannot read `{name}`: the path could not be resolved.")

    body = text[:_READ_MAX_CHARS]
    truncated = len(text) > _READ_MAX_CHARS or byte_capped
    fence = _markdown_fence(body)
    content = f"# 📄 {display}\n\n{fence}markdown\n{body}\n{fence}"
    if truncated:
        content += (
            f"\n\n(truncated: showing the first {len(body):,} characters of a larger file)"
        )
    return _command_outbound(ctx, content, render_as_text=False)
