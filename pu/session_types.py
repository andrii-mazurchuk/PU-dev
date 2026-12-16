"""Which session types exist, and what each is allowed to do.

**A session type is a directory containing a `CLAUDE.md`.** That is the
whole definition, and discovery is a filesystem walk rather than a
manifest. A sibling unit's architecture audit found session-type identity
defined in four separate places and already silently drifted between them;
one definition derived from the tree cannot do that.

Adding a type is dropping a directory in. The two maps below are the only
code that has to change, and only because a tool grant is a security
decision that should be visible in code review rather than inferred from a
file someone dropped in.

## On the grants

Each grant is built from what the type's `CLAUDE.md` actually instructs,
starting from nothing -- not from what might be convenient. The prose in a
`CLAUDE.md` is advisory; the grant is what actually holds. A research
session cannot write files because `Write` is not in its list, and the
sentence telling it not to is a courtesy on top of that.

`research` gets the SOP lookup script specifically rather than
`Bash`, so resolving a procedure is always possible and reading the
filesystem generally is not.

`execution` gets Bash outright: its job is writing and testing real code in
a real repository, which cannot be enumerated in advance.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
from pathlib import Path

# The interpreter a session should invoke. `python3` is right on Linux and
# absent on Windows, where only `python` exists -- so a grant naming just
# one of them silently fails on the other platform, and a session with no
# way to resolve a procedure does not fail loudly, it just quietly ignores
# a mandatory one.
INTERPRETER = "python" if os.name == "nt" else "python3"
LOOKUP_SCRIPT = "../../scripts/tag_sop_lookup.py"
LOOKUP_COMMAND = f"{INTERPRETER} {LOOKUP_SCRIPT}"

# Both spellings are granted regardless of platform. It costs nothing, and
# it means a session that reaches for the other name still works rather
# than hitting a permission prompt nobody is present to answer.
LOOKUP = (f"Bash(python3 {LOOKUP_SCRIPT}:*),"
          f"Bash(python {LOOKUP_SCRIPT}:*)")

ALLOWED_TOOLS: dict[str, str] = {
    "research": f"Read,WebSearch,WebFetch,{LOOKUP}",
    "execution": f"Bash,Read,Write,Edit,{LOOKUP}",
}


@dataclasses.dataclass(frozen=True)
class Grant:
    """What a session type is permitted, as one named bundle.

    Named `grant` and not `role` on purpose: the node's shared glossary
    already owns Role as a delivery-capability slot (`owner`, `logs`,
    `thinking`, resolved at the bridge), and this is the word this file
    already used for the other thing.

    Everything in here is a permission, which is why they travel together
    and why the set is small and fixed rather than composable: a grant is a
    security decision and stays visible in code review rather than inferred
    from a record someone wrote at runtime. `model` is deliberately *not* a
    field here -- it is cost and reasoning load, not permission, so it
    stays an ordinary field of the record.

    `runs_in_target_repo` is in here because it decides *where* code runs,
    and the system-allocated per-type directory is the scoping enforcement
    point. A runtime-authored type able to grant itself target-repo
    execution would walk straight out of that.
    """

    tools: str
    runs_in_target_repo: bool


# The four grants, which are the four already in force -- renamed from the
# job each directory happened to do to what each actually permits, because
# a person approving a new type judges risk in one glance and "grant: repo"
# says it where "grant: execution" does not. They read in escalation order.
#
# Adding a fifth is adding one line here, visible in review. That is the
# escape hatch, and it is the reason the set stays fixed: `read` plus peer
# reach is the obvious gap and no type has asked for it yet.
#
# Each grant names its own peer reach rather than leaving it per-type:
# handing a session a bridge URL adds `mcp__mcp-bridge__*`, every tool
# every peer exposes, and that is not something a deployment setting should
# widen by filling in an env var.
GRANTS: dict[str, Grant] = {
    "none": Grant(tools="", runs_in_target_repo=False),
    "read": Grant(tools=f"Read,{LOOKUP}",
                  runs_in_target_repo=False),
    "web": Grant(tools=f"Read,WebSearch,WebFetch,{LOOKUP}",
                 runs_in_target_repo=False),
    "repo": Grant(tools=f"Bash,Read,Write,Edit,{LOOKUP}",
                  runs_in_target_repo=True),
}

# Which grant each of the directory-defined types would carry. Not wired
# into the properties below yet, deliberately: that is the migration
# ticket's job.
GRANT_FOR_DIRECTORY_TYPE: dict[str, str] = {
    "research": "web",
    "execution": "repo",
}

# Absent means "whatever the CLI defaults to". Only set a model where the
# work genuinely differs in reasoning load.
MODELS: dict[str, str] = {}

# A type that runs in the *target repository* rather than in its own
# directory. That repo's own CLAUDE.md, conventions and hooks then apply,
# which is the point -- a per-repo gate is the strongest safety property
# available and it is wired there, not here. The cost is that this type's
# own CLAUDE.md no longer loads from cwd, so it is injected instead.
RUNS_IN_TARGET_REPO = frozenset({"execution"})

# Every session the queue runs reaches holonic MCP, whatever its grant;
# grants are local tools only (pu vision, 2026-10-24).
#
# ponytail: holonic is hard-coded onto every session (pipeline passes the
# bridge to every run). Remove the hard-coding once the bridge scopes tools
# per agent role and holonic can be one entry in the MCP registry like any
# other server.


# The role every session runs under unless its type names another. An
# agent across the node is one or more session types here, a channel in cu
# and a memory namespace in mu-agent, joined by this name. The list of roles
# is the gateway's, written by cu; `system` is the one that always exists,
# so system work never depends on either. (pu vision, 2026-10-24.)
DEFAULT_AGENT_ROLE = "system"


def refs_root() -> str:
    """Where reference clones are mounted (the gateway's job); a type may
    read only under it."""
    return os.environ.get("PU_REFS_ROOT", "/refs").rstrip("/") or "/refs"


class SessionTypeError(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class SessionType:
    name: str
    dir: Path

    # Set for a runtime-authored type, None for one of the committed
    # directories. Which source a type came from decides where every
    # property below reads from, and nothing else in this unit has to care.
    record: dict | None = None

    @property
    def grant(self) -> Grant | None:
        """The permission bundle, or None for a directory-defined type --
        those still answer from the name-keyed maps, which is the migration
        decision rather than an oversight."""
        if self.record is None:
            return None
        return GRANTS[self.record["grant"]]

    @property
    def allowed_tools(self) -> str | None:
        if self.record is not None:
            # An empty tool string returns None, which is what absence from
            # ALLOWED_TOOLS already means downstream: `build_argv` emits no
            # `--allowedTools` at all for a falsy value. Whether that
            # genuinely denies everything is an open question, and this
            # property deliberately does not answer it -- it only has to
            # avoid changing the answer.
            return self.grant.tools or None
        return ALLOWED_TOOLS.get(self.name)

    @property
    def model(self) -> str | None:
        if self.record is not None:
            return self.record.get("model")
        return MODELS.get(self.name)

    # -- the spec-migration knobs (ticket 35ce8ae0); absent means today's
    # behaviour, and the committed directories never carry them.
    @property
    def bridge_tools(self) -> tuple[str, ...] | None:
        """Named bridge/server tools replacing the wildcards; None = all."""
        tools = (self.record or {}).get("tools")
        return None if tools is None else tuple(tools)

    @property
    def deny(self) -> tuple[str, ...]:
        return tuple((self.record or {}).get("deny") or ())

    @property
    def read_dirs(self) -> tuple[str, ...]:
        return tuple((self.record or {}).get("read_dirs") or ())

    @property
    def max_budget_usd(self) -> float | None:
        return (self.record or {}).get("max_budget_usd")

    @property
    def timeout_seconds(self) -> float | None:
        return (self.record or {}).get("timeout_seconds")

    @property
    def on_failure(self) -> str:
        return (self.record or {}).get("on_failure") or "retry"

    @property
    def notify(self) -> bool:
        return (self.record or {}).get("notify", True)

    @property
    def scope(self) -> str:
        """Where this type's runs count for scoped limits: the agent role,
        then its sub-role -- `system.spec`."""
        sub = (self.record or {}).get("sub_role")
        return f"{self.agent_role}.{sub}" if sub else self.agent_role

    @property
    def runs_in_target_repo(self) -> bool:
        if self.record is not None:
            return self.grant.runs_in_target_repo
        return self.name in RUNS_IN_TARGET_REPO

    @property
    def mcp_servers(self) -> tuple[str, ...]:
        """Names from the MCP registry, attached to this type only. The
        committed directories attach none beyond holonic."""
        return tuple((self.record or {}).get("mcp_servers") or ())

    @property
    def version(self) -> str | None:
        """Which instructions a run ran under, as a short hash of the
        `CLAUDE.md` it was given. One rule for both sources: a record's
        file is generated from the record, so its hash pins the record
        line too, and a committed directory's pins the deployed text."""
        try:
            text = (self.dir / "CLAUDE.md").read_bytes()
        except OSError:
            return None
        return hashlib.sha256(text).hexdigest()[:12]

    @property
    def agent_role(self) -> str:
        """The committed directories are system work by definition."""
        return (self.record or {}).get("agent_role") or DEFAULT_AGENT_ROLE

    @property
    def claim_tags(self) -> tuple[str, ...]:
        return tuple(((self.record or {}).get("claims") or {}).get("tags") or ())

    def claims(self, kind: str | None, tags) -> bool:
        """Whether this type claims a task of this kind carrying these tags.

        The settled binding is "session types claim by kind and tag", and it
        points one way only: a type names what it claims, and a task says
        nothing about session types. So writing a type never edits a task,
        and a task written before a type existed becomes claimable the
        moment that type is.

        A claim with no `kind` claims nothing. Matching every kind would let
        one careless record swallow the whole queue, and the failure would
        look like tasks silently running under the wrong instructions."""
        claims = (self.record or {}).get("claims") or {}
        if not claims.get("kind") or claims["kind"] != kind:
            return False
        return set(self.claim_tags).issubset(set(tags or ()))

    def instructions(self) -> str:
        """The type's own CLAUDE.md text.

        Read explicitly only for a type that runs elsewhere -- normally
        Claude Code loads it natively because the session's cwd *is* this
        directory, and reading it here as well would be a second copy."""
        try:
            return (self.dir / "CLAUDE.md").read_text(encoding="utf-8")
        except OSError:
            return ""


def discover(session_types_dir: Path, store=None) -> dict[str, SessionType]:
    """Every session type this unit can run, from both of its sources.

    **The committed directories stay the source for themselves** and the
    store adds runtime-authored types beside them. That is the migration
    decision rather than a halfway state.

    A directory wins over a record of the same name. Such a record is
    refused at the store, so this is defence in depth rather than the real
    guard -- but a record able to shadow `execution` would be a record able
    to redefine what `execution` is allowed to do.
    """
    root = Path(session_types_dir)
    if not root.exists():
        raise SessionTypeError(f"session types directory not found: {root}")

    found: dict[str, SessionType] = {}
    if store is not None:
        for name, record in sorted(store.current().items()):
            # `enabled` is the switch, and this is the only place it has
            # teeth. A record that is written but not enabled must not
            # claim a task: writing one would otherwise be enough to start
            # spending money, which is what the flag exists to prevent.
            # The committed directories have no flag -- being
            # committed *is* their approval.
            if not record.get("enabled"):
                continue
            # A record appended to the log by hand has no generated file
            # and no directory to run in. The record is the truth and the
            # file is its artifact, so a missing artifact is rebuilt
            # rather than being a session that runs with no instructions.
            store.ensure_generated(record)
            found[name] = SessionType(
                name=name, dir=store.dirs / name, record=record)

    for path in sorted(root.iterdir()):
        if path.is_dir() and (path / "CLAUDE.md").exists():
            found[path.name] = SessionType(name=path.name, dir=path)
    return found


def switched_off(store) -> dict[str, SessionType]:
    """Records written but not enabled, for their claims only: a task one
    of them claims waits, rather than falling through to its kind's
    default and running under other instructions."""
    if store is None:
        return {}
    return {name: SessionType(name=name, dir=store.dirs / name, record=record)
            for name, record in store.current().items()
            if not record.get("enabled") and not record.get("retired")}


def for_task(types: dict[str, SessionType], task) -> SessionType | None:
    """Which session type runs this task.

    A claiming type wins over the kind's default, because claiming is the
    whole point: a task of kind `execution` tagged `digest` should reach the
    type written for digests rather than the general execution session.

    **Most specific wins**, by number of claim tags, then by name so the
    outcome never depends on dict ordering. A type claiming more tags has
    stated a narrower case, and a tie broken arbitrarily would mean one
    task running under different instructions on different ticks.
    """
    claiming = [t for t in types.values() if t.claims(task.kind, task.tags)]
    if claiming:
        return sorted(claiming, key=lambda t: (-len(t.claim_tags), t.name))[0]
    return types.get(task.session_type or "")
