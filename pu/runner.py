"""The `claude -p` invocation, and parsing what came back.

Injectable, so the suite never spends a real API call or real wall-clock
time on it -- but note the seam is the *subprocess*, not the argv
construction. Argv is built here and asserted on in tests, because a fake
that also builds the argv would test nothing.

Every session runs `--output-format stream-json --verbose`. That is not
optional in two senses: the CLI refuses `--print --output-format
stream-json` without `--verbose`, and the stream is the only place cost,
duration, the ordered tool-call sequence and permission denials are
reported at all.

**Nothing multi-line ever goes in argv.** On Windows the CLI is an npm
batch shim, and a command line containing a newline is truncated there --
silently, at the newline. Measured: a prompt passed as an argument reached
the model as its first line only, *and* took the trailing
`--output-format stream-json --verbose` down with it, so the session both
misunderstood its task and reported in plain text. The prompt goes on
stdin, and session-type instructions are folded into it rather than passed
as `--append-system-prompt`, which would have exactly the same problem.

That leaves argv holding only short single-line flags, which is the shape
that survives every launcher.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shlex
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Callable, Sequence

from pu import usage_gate


def claude_command(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """The command that actually launches Claude Code on this machine.

    Resolved rather than assumed. On Windows the CLI is an npm shim -- the
    real file is `claude.cmd`, and `CreateProcess` cannot run a bare
    extensionless name, so a plain `["claude", ...]` fails with "the system
    cannot find the file specified". `shutil.which` applies `PATHEXT` and
    returns the name that will actually start.

    `PU_CLAUDE_CMD` overrides, for the same reason `PU_TASK_CMD` exists:
    where a binary lives is deployment config, not an assumption to bake
    into the code."""
    env = os.environ if environ is None else environ
    override = env.get("PU_CLAUDE_CMD", "").strip()
    if override:
        return tuple(shlex.split(override))
    return (shutil.which("claude") or "claude",)


@dataclasses.dataclass(frozen=True)
class SessionResult:
    """What one invocation did.

    `exit_code` always comes from the real process, never inferred from
    the stream's own `is_error`: a crash before any valid JSON is emitted
    must still produce a real non-zero code with everything else absent.

    Every other field degrades to None when the stream never produced a
    final result line -- a process killed mid-stream is missing data, not
    an error.

    `tool_calls` is the ordered *sequence* of names, not counts. A consumer
    derives counts in one line; aggregating here would permanently lose
    the order, which is the question the field exists to answer."""

    exit_code: int
    text: str = ""
    cost_usd: float | None = None
    duration_ms: int | None = None
    num_turns: int | None = None
    is_error: bool | None = None
    tool_calls: tuple[str, ...] = ()
    models_used: tuple[str, ...] = ()
    permission_denials: tuple[str, ...] = ()
    # What this session saw of the account's rolling usage windows, if it
    # reported them. Empty when the CLI emitted no rate_limit_event --
    # which is normal, and means the previous reading stands.
    rate_limit_windows: dict = dataclasses.field(default_factory=dict)
    # Tokens as the CLI's final result line reports them: input, output,
    # cache writes, cache reads, and thinking. Empty when there was none.
    tokens: dict = dataclasses.field(default_factory=dict)
    raw_stream: str = ""
    timed_out: bool = False
    # The final result line's subtype, e.g. `error_max_budget_usd` when the
    # type's --max-budget-usd stopped it (measured on the node, 2026-12-17).
    subtype: str | None = None

    @property
    def over_budget(self) -> bool:
        return (self.subtype or "").startswith("error_max_budget")

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.is_error


@dataclasses.dataclass(frozen=True)
class CompletedRun:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False


Runner = Callable[[Sequence[str], "Path | None", str], CompletedRun]


def subprocess_runner(argv: Sequence[str], cwd: Path | None, stdin: str,
                      timeout: float | None = None,
                      env: dict[str, str] | None = None) -> CompletedRun:
    """Run it, and past `timeout` kill it with everything it started.

    Its own process group, because the CLI starts MCP children that would
    otherwise outlive it. Whatever it printed before the kill is kept: a
    partial stream still says which tools it reached."""
    posix = os.name == "posix"
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
        start_new_session=posix,
        creationflags=0 if posix else subprocess.CREATE_NEW_PROCESS_GROUP,
        env={**os.environ, **env} if env else None,
    )
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
        return CompletedRun(proc.returncode, out or "", err or "")
    except subprocess.TimeoutExpired:
        if posix:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        proc.kill()
        out, err = proc.communicate()
        return CompletedRun(-9, out or "", err or "", timed_out=True)


def build_argv(
    allowed_tools: str | None = None,
    model: str | None = None,
    mcp_bridge_url: str | None = None,
    command: Sequence[str] = ("claude",),
    mcp_servers: Sequence[str] = (),
    mcp_config_path: str | None = None,
    tools: Sequence[str] | None = None,
    deny: Sequence[str] = (),
    add_dirs: Sequence[str] = (),
    max_budget_usd: float | None = None,
    append_system_prompt_file: str | None = None,
) -> list[str]:
    """The command, exactly.

    A type that attaches MCP servers gets them through a config *file* in
    its own directory (`mcp_config_path`), written by the tick, rather than
    inline: resolved headers carry tokens, and argv is readable by anyone
    who can list processes on the host. Attaching a server allows all of
    its tools, `mcp__<name>__*` -- narrowing that per agent role is the
    bridge's job, later.

    `--allowedTools` matters more than it looks: without it every tool call
    sits behind an interactive permission prompt, and there is nobody
    present to answer one. A headless session with no grant does not fail
    loudly -- it stalls.

    `--mcp-config` is passed inline rather than persisted to a `.mcp.json`,
    so a session's tool surface is a property of how it was launched and
    cannot leak into anyone else's. `--strict-mcp-config` is deliberately
    not passed."""
    # `-p` with no prompt argument: the prompt arrives on stdin.
    argv = [*command, "-p"]
    if model:
        argv += ["--model", model]

    grants = [allowed_tools] if allowed_tools else []
    wildcards = []
    if mcp_config_path:
        argv += ["--mcp-config", mcp_config_path]
        if mcp_bridge_url:
            wildcards.append("mcp__mcp-bridge__*")
        wildcards += [f"mcp__{name}__*" for name in mcp_servers]
    elif mcp_bridge_url:
        argv += ["--mcp-config", json.dumps(
            {"mcpServers": {"mcp-bridge": {"type": "http", "url": mcp_bridge_url}}}
        )]
        wildcards.append("mcp__mcp-bridge__*")
    # A type's `tools` list replaces the wildcards: named tools only, and
    # an empty list means no bridge tool at all (ticket 35ce8ae0).
    grants += wildcards if tools is None else list(tools)
    if add_dirs:
        grants.append("Read,Grep,Glob")
        for directory in add_dirs:
            argv += ["--add-dir", directory]
    if grants:
        argv += ["--allowedTools", ",".join(grants)]
    if deny:
        argv += ["--disallowedTools", ",".join(deny)]
    if max_budget_usd is not None:
        argv += ["--max-budget-usd", f"{max_budget_usd:g}"]
    if append_system_prompt_file:
        # A path, one line: safe through the batch shim (see module note).
        argv += ["--append-system-prompt-file", append_system_prompt_file]

    argv += ["--output-format", "stream-json", "--verbose"]
    return argv


def parse_stream(stdout: str) -> SessionResult:
    """Fold the stream into a result.

    Tolerant by construction: a line that is not JSON is skipped rather
    than raising, because a partial stream from a killed process is a
    normal thing to be handed and losing the tool sequence it *did* record
    would be worse than losing nothing."""
    tool_calls: list[str] = []
    denials: list[str] = []
    final: dict = {}
    rate_limit_windows: dict = {}

    for line in stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue

        if event.get("type") == "result":
            final = event
            continue

        # The only place the account's rolling usage windows are ever
        # visible: the CLI emits them mid-session and offers no way to
        # ask. Captured here so the gate has something to read next tick
        # -- see pu/usage_gate.py.
        if event.get("type") == "rate_limit_event":
            windows = usage_gate.parse_rate_limit_event(event)
            if windows:
                rate_limit_windows = windows
            continue

        message = event.get("message")
        if isinstance(message, dict):
            for block in message.get("content") or ():
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_calls.append(str(block.get("name", "")))

        if event.get("subtype") == "permission_denial" or "permission_denial" in str(
            event.get("type", "")
        ):
            denials.append(json.dumps(event)[:500])

    usage = final.get("modelUsage")
    models = tuple(usage.keys()) if isinstance(usage, dict) else ()

    for denial in final.get("permission_denials") or ():
        denials.append(json.dumps(denial)[:500] if not isinstance(denial, str) else denial)

    return SessionResult(
        exit_code=0,
        text=str(final.get("result") or ""),
        cost_usd=final.get("total_cost_usd"),
        duration_ms=final.get("duration_ms"),
        num_turns=final.get("num_turns"),
        is_error=final.get("is_error"),
        subtype=final.get("subtype"),
        tool_calls=tuple(tool_calls),
        models_used=models,
        permission_denials=tuple(denials),
        rate_limit_windows=rate_limit_windows,
        tokens=_tokens(final.get("usage")),
        raw_stream=stdout,
    )


def _tokens(usage) -> dict:
    if not isinstance(usage, dict):
        return {}
    out = {key: usage[key] for key in (
        "input_tokens", "output_tokens", "cache_creation_input_tokens",
        "cache_read_input_tokens") if isinstance(usage.get(key), int)}
    thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
    if isinstance(thinking, int):
        out["thinking_tokens"] = thinking
    return out


def run_session(
    prompt: str,
    cwd: Path | None,
    allowed_tools: str | None = None,
    model: str | None = None,
    mcp_bridge_url: str | None = None,
    runner: Runner = subprocess_runner,
    command: Sequence[str] | None = None,
    mcp_servers: Sequence[str] = (),
    mcp_config_path: str | None = None,
    tools: Sequence[str] | None = None,
    deny: Sequence[str] = (),
    add_dirs: Sequence[str] = (),
    max_budget_usd: float | None = None,
    timeout: float | None = None,
    cache_ttl: str | None = None,
    append_system_prompt_file: str | None = None,
) -> SessionResult:
    argv = build_argv(
        allowed_tools, model, mcp_bridge_url, command or claude_command(),
        mcp_servers=mcp_servers, mcp_config_path=mcp_config_path,
        tools=tools, deny=deny, add_dirs=add_dirs, max_budget_usd=max_budget_usd,
        append_system_prompt_file=append_system_prompt_file,
    )
    # Only what is set is passed, so a runner that predates a knob is called
    # exactly as before. The cache lifetime is an env var, not a flag
    # (CLAUDE_CODE_PROMPT_CACHE_TTL, CLI 2.1.242+; ticket 9caa26fa).
    extra: dict = {}
    if timeout:
        extra["timeout"] = timeout
    if cache_ttl:
        extra["env"] = {"CLAUDE_CODE_PROMPT_CACHE_TTL": cache_ttl}
    completed = runner(argv, cwd, prompt, **extra)
    parsed = parse_stream(completed.stdout)
    return dataclasses.replace(parsed, exit_code=completed.returncode,
                               timed_out=completed.timed_out)
