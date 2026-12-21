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

    # Every type is a record now: the committed built-ins (execution,
    # research) are gone (Andrey, 2026-12-20), so each one can be switched
    # off and deleted like any other.
    record: dict | None = None

    @property
    def grant(self) -> Grant:
        return GRANTS[(self.record or {}).get("grant") or "none"]

    @property
    def allowed_tools(self) -> str | None:
        # An empty tool string returns None: `build_argv` then emits no
        # `--allowedTools` at all, and a headless session is allowed nothing.
        return self.grant.tools or None

    @property
    def model(self) -> str | None:
        return (self.record or {}).get("model")

    # -- the spec-migration knobs (ticket 35ce8ae0); absent means today's
    # behaviour.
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
    def cache_ttl(self) -> str | None:
        """`5m` or `1h`; None leaves the CLI default (1h on a subscription)."""
        return (self.record or {}).get("cache_ttl")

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
        return self.grant.runs_in_target_repo

    @property
    def mcp_servers(self) -> tuple[str, ...]:
        """Names from the MCP registry, attached to this type only."""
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


def discover(store=None) -> dict[str, SessionType]:
    """Every session type this unit can run: the enabled records.

    There is no second source. The committed directory types (execution,
    research) were removed on 2026-12-20 (Andrey): a type nobody could
    switch off or delete was no design. A task no enabled type claims waits.
    """
    found: dict[str, SessionType] = {}
    if store is None:
        return found
    for name, record in sorted(store.current().items()):
        # `enabled` is the switch: a record written but not enabled must not
        # claim a task, or writing one would be enough to start spending.
        if not record.get("enabled") or record.get("retired"):
            continue
        # A record appended to the log by hand has no generated file yet;
        # the record is the truth and the file its artifact, so rebuild it.
        store.ensure_generated(record)
        found[name] = SessionType(name=name, dir=store.dirs / name, record=record)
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
    return None
