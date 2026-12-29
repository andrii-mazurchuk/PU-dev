"""Two operator facts kept in private storage: the kill switch, and the
why-not log.

**The kill switch** is one flag. While it is set nothing happens: no
trigger is evaluated, no work is created, nothing launches. On resume a
schedule does not catch up on the windows the pause covered; a watch
sees whatever its source holds then. Pausing one session type is
already `enabled: false` on its record. Whether pressing this must be
human-only falls under the standards ticket on human-only endpoints; a
pause is the safe direction, so it is not held back waiting for that.

**The why-not log** answers "why didn't X run?", which until now had an
answer only for runs that happened. Every tick's decision is appended --
but a decision identical to the previous one is not, so a gate blocked
for six hours is one line and an idle unit writes nothing.
(pu vision, 2026-10-24.)
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PAUSE_FILE = "paused.json"

# Drain before a deploy (UNIT_STANDARDS.md, ticket f8b57a50): no new
# launches while it holds; running sessions finish. In memory on purpose --
# the recreate that follows a deploy always ends it, and it expires on its
# own so a deploy killed mid-way cannot leave pu idle. Not the kill switch:
# that one is Andrey's and survives restarts.
_DRAIN: dict[str, Any] = {}
_DRAIN_LOCK = threading.Lock()


def set_drain(value: bool, by: str = "", ttl_s: float | None = None) -> dict[str, Any]:
    with _DRAIN_LOCK:
        _DRAIN.clear()
        if value:
            _DRAIN.update(by=by, since=_now(),
                          until=time.monotonic() + float(ttl_s or 4500))
    return {"draining": value}


def draining() -> dict[str, Any] | None:
    """{by, since} while a drain holds, None otherwise."""
    with _DRAIN_LOCK:
        if not _DRAIN:
            return None
        if time.monotonic() >= _DRAIN["until"]:
            _DRAIN.clear()
            return None
        return {"by": _DRAIN["by"], "since": _DRAIN["since"]}
TICK_LOG = "ticks.jsonl"

# ponytail: trimmed by line count on write, not by age. A deduplicated log
# at a 30s heartbeat stays far under this; move to dated files if it ever
# does not.
MAX_LINES = 5000
KEEP_LINES = 4000


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# -- the kill switch ------------------------------------------------------


def paused(state_dir: Path | None) -> dict[str, Any] | None:
    """The pause record while set, else None. Unreadable means not paused:
    a corrupt file must not stop the unit, and must not start it either --
    it simply was never paused."""
    if state_dir is None:
        return None
    try:
        record = json.loads((Path(state_dir) / PAUSE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("paused") else None


def resumed_at(state_dir: Path | None) -> str | None:
    """When the switch was last turned back on, else None."""
    if state_dir is None:
        return None
    try:
        record = json.loads((Path(state_dir) / PAUSE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(record, dict) and not record.get("paused"):
        return record.get("since")
    return None


def set_paused(state_dir: Path, value: bool, reason: str = "") -> dict[str, Any]:
    path = Path(state_dir) / PAUSE_FILE
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        current = None
    # Pressing the same side twice keeps the original moment: a second
    # "resume" must not swallow schedules missed since the first.
    since = (current.get("since") if isinstance(current, dict)
             and bool(current.get("paused")) == bool(value) else None) or _now()
    record = {"paused": bool(value), "since": since, "reason": reason or ""}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return record


# -- the concurrency ceiling, as a live setting ---------------------------

CONCURRENCY_FILE = "concurrency.json"


def configured_max(state_dir: Path | None) -> int | None:
    """The owner's live ceiling, or None to fall back to the env var."""
    if state_dir is None:
        return None
    try:
        value = int(json.loads((Path(state_dir) / CONCURRENCY_FILE)
                               .read_text(encoding="utf-8"))["max"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return value if value >= 1 else None


def set_max_concurrent(state_dir: Path, value: int) -> dict[str, Any]:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("max is a whole number of sessions, at least 1")
    record = {"max": value, "since": _now()}
    path = Path(state_dir) / CONCURRENCY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return record


# -- scoped limits (ticket 29efb26b, Andrey 2026-12-16) ---------------------
#
# A scope is an agent role, optionally followed by sub-roles: `system`,
# `system.spec`. A session type names its scope (agent_role + sub_role) and
# a run counts against it and every scope above it. Each scope may carry its
# own concurrency, daily budget and account-usage ceilings, set at runtime,
# so a big batch under `system.spec` is capped without touching `manager`.

SCOPES_FILE = "scopes.json"
SCOPE_FIELDS = ("max_concurrent", "daily_budget_usd", "five_hour", "seven_day")
_SCOPE = re.compile(r"^[a-z0-9][a-z0-9_-]*(\.[a-z0-9][a-z0-9_-]*)*$")


def scope_limits(state_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((Path(state_dir) / SCOPES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def set_scope_limits(state_dir: Path, scope: str,
                     limits: dict[str, Any]) -> dict[str, Any]:
    """Change the fields sent; a field sent as null is removed, and a scope
    left with no limit is dropped. Returns every scope's limits."""
    if not isinstance(scope, str) or not _SCOPE.match(scope) or len(scope) > 128:
        raise ValueError(f"not a usable scope: {scope!r} (e.g. system.spec)")
    if not isinstance(limits, dict):
        raise ValueError("limits are a JSON object")
    unknown = set(limits) - set(SCOPE_FIELDS)
    if unknown:
        raise ValueError(f"unknown limit(s) {sorted(unknown)} (allowed: {SCOPE_FIELDS})")
    for field, value in limits.items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} is a number or null")
        if field == "max_concurrent" and (value < 0 or value != int(value)):
            raise ValueError("max_concurrent is a whole number, 0 or more")
        if field == "daily_budget_usd" and value <= 0:
            raise ValueError("daily_budget_usd is above 0")
        if field in ("five_hour", "seven_day") and not 0 < value <= 1:
            raise ValueError(f"{field} is a share of the window, above 0 and at most 1")
    every = scope_limits(state_dir)
    current = {k: v for k, v in (every.get(scope) or {}).items() if k in SCOPE_FIELDS}
    for field, value in limits.items():
        if value is None:
            current.pop(field, None)
        else:
            current[field] = int(value) if field == "max_concurrent" else value
    if current:
        every[scope] = dict(current, since=_now())
    else:
        every.pop(scope, None)
    path = Path(state_dir) / SCOPES_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(every, indent=1), encoding="utf-8")
    return every


# -- the network hold (ticket dc392e86) ---------------------------------------
#
# Set when a run fails because the API was unreachable; while it is set no
# session starts, and each tick probes until the network answers again.

NETWORK_FILE = "network.json"


def network_down(state_dir: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((Path(state_dir) / NETWORK_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def set_network_down(state_dir: Path, why: str) -> dict[str, Any]:
    """Keeps the first `since`, so a second failure does not hide how long
    the outage has lasted."""
    record = {"since": (network_down(state_dir) or {}).get("since") or _now(),
              "why": why}
    path = Path(state_dir) / NETWORK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")
    return record


def clear_network_down(state_dir: Path) -> None:
    try:
        (Path(state_dir) / NETWORK_FILE).unlink()
    except OSError:
        pass


# -- the why-not log ------------------------------------------------------


def _key(entry: dict[str, Any]) -> tuple:
    return (entry.get("ran"), entry.get("reason"), entry.get("outcome"),
            entry.get("task_uuid"), json.dumps(entry.get("emitted") or []))


def _lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def note_tick(state_dir: Path, result: dict[str, Any]) -> bool:
    """Append this tick's decision unless it repeats the last one. A tick
    that ran a session is always written. Best-effort: losing a log line
    must never fail a tick. Returns whether a line was written."""
    path = Path(state_dir) / TICK_LOG
    lines = _lines(path)
    if not result.get("ran") and lines:
        try:
            if _key(json.loads(lines[-1])) == _key(result):
                return False
        except ValueError:
            pass
    entry = {"at": _now(), **result}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if len(lines) >= MAX_LINES:
            path.write_text("\n".join(lines[-KEEP_LINES:]) + "\n",
                            encoding="utf-8", newline="\n")
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(entry) + "\n")
    except OSError:
        return False
    return True


def ticks(state_dir: Path | None, limit: int = 50) -> list[dict[str, Any]]:
    """Most recent first."""
    if state_dir is None:
        return []
    out: list[dict[str, Any]] = []
    for line in reversed(_lines(Path(state_dir) / TICK_LOG)):
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
        if len(out) >= limit:
            break
    return out


# -- silence --------------------------------------------------------------
#
# A dead loop looks exactly like a quiet day: no runs, no errors, nothing.
# So every tick stamps when it happened, and a tick that finds the previous
# stamp far older than the heartbeat says so -- once, on the tick that ends
# the silence. Slots a schedule missed in the gap fire late on this tick
# (triggers walk forward from their last fire), which is why the message
# says so. pu being dead outright is the gateway's to notice; it polls
# health. (pu vision, 2026-10-24.)

HEARTBEAT_FILE = "heartbeat.json"
DEFAULT_HEARTBEAT_SECONDS = 30
# Ten missed beats, and never less than ten minutes: a slow tick or one
# restart is not silence.
SILENT_BEATS = 10
SILENT_FLOOR_SECONDS = 600


def heartbeat_seconds(environ: dict[str, str] | None = None) -> float:
    """The interval the gateway pokes at. One value, set where the gateway
    sets everything else; this only reads it."""
    raw = (environ if environ is not None else os.environ).get(
        "PU_HEARTBEAT_SECONDS", "")
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_HEARTBEAT_SECONDS
    return value if value > 0 else DEFAULT_HEARTBEAT_SECONDS


def silence(state_dir: Path, moment: datetime,
            interval: float = DEFAULT_HEARTBEAT_SECONDS) -> float | None:
    """Stamp this tick. Returns how many seconds pu went unticked, when
    that gap counts as silence, else None."""
    path = Path(state_dir) / HEARTBEAT_FILE
    gap = None
    state: dict[str, Any] = {}
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        gap = (moment - datetime.fromisoformat(state["at"])).total_seconds()
    except (OSError, ValueError, KeyError, TypeError):
        pass
    silent = gap is not None and gap > max(SILENT_BEATS * interval,
                                           SILENT_FLOOR_SECONDS)
    # Counters that only grow, for stats: ticks, silences, and when the
    # count started.
    record = {
        "at": moment.isoformat(),
        "since": state.get("since") or moment.isoformat(),
        "ticks": int(state.get("ticks") or 0) + 1,
        "silences": int(state.get("silences") or 0) + (1 if silent else 0),
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(record), encoding="utf-8")
    except OSError:
        pass
    return gap if silent else None


def heartbeat(state_dir: Path | None) -> dict[str, Any]:
    if state_dir is None:
        return {}
    try:
        return json.loads((Path(state_dir) / HEARTBEAT_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
