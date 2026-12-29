"""Routing and the tool manifest. The only module that knows HTTP.

The four standard endpoints are reimplemented here rather than inherited
from anywhere. That duplication across units is a standing decision, not an
oversight -- do not factor it out.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from pu import (
    bodies, control, docs, logs_client, mcpstore, pipeline,
    stats as stats_mod, records, service, session_types, sops,
    taskstore, triggers, typestore,
)

UNIT_NAME = "pu"
PROMPT_TIERS = ("default", "reference", "insights")

# Resolved against this module, not the working directory: the
# gateway starts this unit with a cwd of its own choosing.
DASHBOARD_HTML = Path(__file__).resolve().parent / "dashboard.html"

# Hand-written, never generated from the routing table: every entry needs a
# description written for a model to read. Excludes /health and /tools.
#
# Names are action-style rather than path echoes -- one route served under
# two methods is two tools.
TOOLS = [
    {
        "name": "get_stats",
        "description": "Mechanical counts for this unit's task queue: pending tasks, a breakdown by kind, how many are runnable right now, how many are claimed or blocked.",
        "method": "GET",
        "path": "/stats",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "query_tasks",
        "description": "List tasks. Every task in this unit is the same universal record whatever its source -- a wayfinder decision ticket, a mirrored GitHub issue, a task a trigger created. Filter by project (matches nested projects by prefix), kind, status, or parent.",
        "method": "GET",
        "path": "/tasks",
        "input_schema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description": "dotted project scope; matches nested scopes by prefix"},
                "kind": {"type": "string", "enum": list(records.KINDS)},
                "status": {"type": "string", "description": "pending (default), completed, deleted, waiting"},
                "parent": {"type": "string", "description": "uuid of a map, to list only its children"},
            },
        },
    },
    {
        "name": "get_task",
        "description": "One task by uuid, including its body if it has one. Tasks are addressed by uuid only -- Taskwarrior renumbers the short id as work completes, so an id held across two calls addresses a different task.",
        "method": "GET",
        "path": "/tasks/{uuid}",
        "input_schema": {
            "type": "object",
            "properties": {"uuid": {"type": "string"}},
            "required": ["uuid"],
        },
    },
    {
        "name": "list_projects",
        "description": "Every project that has open work, with its open task count. Derived from the tasks themselves; there is no separate project record.",
        "method": "GET",
        "path": "/projects",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_frontier",
        "description": "The frontier: open, unblocked, unclaimed work, most urgent first, scoped to one map's children when parent is given. Includes human-in-the-loop tickets, because whoever is working the map needs to see them. Use this when charting or working a map.",
        "method": "GET",
        "path": "/frontier",
        "input_schema": {
            "type": "object",
            "properties": {"parent": {"type": "string", "description": "uuid of a map"}},
        },
    },
    {
        "name": "get_queue",
        "description": "What this unit may run on its own: the frontier narrowed to work explicitly marked agent-runnable whose kind has a session type. Strictly narrower than the frontier -- a grilling or prototype ticket never appears here.",
        "method": "GET",
        "path": "/queue",
        "input_schema": {
            "type": "object",
            "properties": {"parent": {"type": "string", "description": "uuid of a map"}},
        },
    },
    {
        "name": "list_sops",
        "description": "The catalogue of procedures available as tags. Attaching one of these tags to a task makes that procedure mandatory for whoever works it. Consult this before creating a task so the tags you attach are real ones -- an invented tag carries no procedure.",
        "method": "GET",
        "path": "/sops",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "create_map",
        "description": "Create a wayfinder map: a record that holds a destination and has child tickets, and is never itself worked. Its body is the map markdown (Destination, Notes, Decisions so far, Not yet specified, Out of scope).",
        "method": "POST",
        "path": "/maps",
        "input_schema": {
            "type": "object",
            "properties": {
                "destination": {"type": "string", "description": "what reaching the end of this map looks like; becomes the map's title"},
                "project": {"type": "string"},
                "body": {"type": "string", "description": "the map markdown"},
            },
            "required": ["destination"],
        },
    },
    {
        "name": "create_ticket",
        "description": "Create a child ticket on a map. kind is one of research, prototype, grilling, task, execution. afk defaults to false and must be set explicitly for an agent to be allowed to run it -- grilling and prototype are human-in-the-loop and must never be marked afk.",
        "method": "POST",
        "path": "/tickets",
        "input_schema": {
            "type": "object",
            "properties": {
                "parent": {"type": "string", "description": "uuid of the map"},
                "title": {"type": "string"},
                "kind": {"type": "string", "enum": list(records.KINDS)},
                "body": {"type": "string", "description": "the question this ticket resolves"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "each tag selects a mandatory SOP by exact name"},
                "afk": {"type": "boolean", "description": "may an agent resolve this alone"},
                "priority": {"type": "string", "enum": ["high", "medium", "low"], "description": "pu runs high before medium before low, oldest first; absent means medium"},
                "project": {"type": "string"},
            },
            "required": ["parent", "title", "kind"],
        },
    },
    {
        "name": "wire_blocking",
        "description": "Declare that a task is blocked by others. Blocking is native, so a blocked task drops out of every frontier query until its blockers close.",
        "method": "POST",
        "path": "/tasks/{uuid}/blocking",
        "input_schema": {
            "type": "object",
            "properties": {
                "uuid": {"type": "string"},
                "blocked_by": {"type": "array", "items": {"type": "string"}, "description": "uuids that must close first"},
            },
            "required": ["uuid", "blocked_by"],
        },
    },
    {
        "name": "claim_task",
        "description": "Claim a task before working it, so a concurrent session skips it. This should be a session's first write, before any work.",
        "method": "POST",
        "path": "/tasks/{uuid}/claim",
        "input_schema": {
            "type": "object",
            "properties": {"uuid": {"type": "string"}},
            "required": ["uuid"],
        },
    },
    {
        "name": "resolve_task",
        "description": "Record a task's answer and close it. Does not touch the parent map's Decisions-so-far: choosing the one-line gist for that is judgement, and the caller writes it with set_body. Refused with 409 when the task is no longer pending, so a retry never overwrites an answer; get_task returns the recorded answer under annotations.",
        "method": "POST",
        "path": "/tasks/{uuid}/resolve",
        "input_schema": {
            "type": "object",
            "properties": {
                "uuid": {"type": "string"},
                "answer": {"type": "string", "description": "the resolution, in full"},
            },
            "required": ["uuid", "answer"],
        },
    },
    {
        "name": "get_body",
        "description": "A task's long-form markdown body as raw text, not wrapped in JSON. This is what a session outside this unit reads to load a wayfinder map or a ticket's question: `curl -s <pu>/tasks/<uuid>/body > map.md`. Returns 404 when the task has no body.",
        "method": "GET",
        "path": "/tasks/{uuid}/body",
        "input_schema": {
            "type": "object",
            "properties": {"uuid": {"type": "string"}},
            "required": ["uuid"],
        },
    },
    {
        "name": "set_body",
        "description": "Replace a task's long-form markdown body. Used to rewrite a map after a decision lands.",
        "method": "POST",
        "path": "/tasks/{uuid}/body",
        "input_schema": {
            "type": "object",
            "properties": {
                "uuid": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["uuid", "body"],
        },
    },
    {
        "name": "list_session_types",
        "description": "Every session type this unit holds, as its current record. A session type is what a session runs as: its instructions, its grant, and what fires it. Reading is open to every peer.",
        "method": "GET",
        "path": "/session-types",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_session_type",
        "description": "One session type's current record, by name. Names come from list_session_types.",
        "method": "GET",
        "path": "/session-types/{name}",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "write_session_type",
        "description": "Write a session type. One call for create and update: `name` is the identity and the store is append-only, so writing an existing name adds a revision rather than replacing one. `grant` is the permission bundle and is one of none, read, web, repo -- `repo` runs the session in a target repository. A type is **created inactive** whatever `enabled` says, so creating and activating are two calls. A type only runs once `enabled` is true. **Changing what a live type may do switches it off for new runs** -- grant, agent_role, mcp_servers, plugins or claims -- so activate it again after reviewing the change. A prompt or purpose edit keeps it on. A running session is never stopped by any edit. **Fields you leave out keep their current value**; send null to remove one. A new type needs purpose, prompt and grant. `{name, enabled: true}` alone is the activation write. `origin` is set by this unit and is refused if sent.",
        "method": "POST",
        "path": "/session-types",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "the identity, immutable; lowercase, and a dot namespaces a peer-declared type"},
                "purpose": {"type": "string", "description": "what this type is for, in one line, read by a person approving it"},
                "prompt": {"type": "string", "description": "the type's instructions; pu generates its CLAUDE.md from this on every write"},
                "grant": {"type": "string", "enum": sorted(session_types.GRANTS), "description": "the permission bundle: none, read, web or repo"},
                "model": {"type": "string", "description": "absent means whatever the CLI defaults to; set it only where the work differs in reasoning load"},
                "agent_role": {"type": "string", "description": "the agent this type acts for, e.g. finance or manager; absent means system. Not a display name. Changing it on a live type switches the type off, like any edit."},
                "mcp_servers": {"type": "array", "items": {"type": "string"}, "description": "names from the MCP registry (list_mcp_servers) to attach to this type's sessions; all of each server's tools are allowed. Holonic MCP is attached to every session already and is not listed."},
                "plugins": {"type": "array", "items": {"type": "string"}},
                "trigger": {"type": "object", "description": "what fires this type"},
                "enabled": {"type": "boolean", "description": "a type claims tasks and runs only while this is true. Ignored on the first write -- a new type is always created inactive. Activation is the owner's decision and nothing enforces that, so every flip notifies them."},
                "claims": {"type": "object", "description": "which tasks this type runs: {\"kind\": \"execution\", \"tags\": [\"digest\"]}. A claiming type wins over the kind's default session type, and the most specific claim wins. A claim cannot make a kind runnable that was not already."},
                "tools": {"type": "array", "items": {"type": "string"}, "description": "narrow the bridge and attached servers to these named tools, e.g. mcp__mcp-bridge__mu-spec_get_entry; absent means all of them, [] means none. Can only narrow: local tools come from the grant."},
                "deny": {"type": "array", "items": {"type": "string"}, "description": "tools refused even if otherwise allowed (--disallowedTools), e.g. Bash, WebFetch"},
                "read_dirs": {"type": "array", "items": {"type": "string"}, "description": "directories under the refs root (/refs) this type may Read, Grep and Glob, e.g. /refs/arcanum"},
                "max_budget_usd": {"type": "number", "description": "the most one run may spend (--max-budget-usd)"},
                "timeout_seconds": {"type": "number", "description": "a run is killed after this long; absent means the node default, an hour"},
                "on_failure": {"type": "string", "enum": ["retry", "close"], "description": "retry (default): retry once, then hand to a person. close: close the task on its first failure and let whoever filed it decide"},
                "notify": {"type": "boolean", "description": "false silences this type's failure and handover notices to the owner; default true"},
                "sub_role": {"type": "string", "description": "the sub-role under agent_role this type's runs count against for scoped limits, e.g. spec -> scope system.spec"},
                "cache_ttl": {"type": "string", "enum": ["5m", "1h"], "description": "prompt-cache lifetime for this type's sessions: 5m writes are cheaper but miss when turns are over 5 minutes apart; absent means the CLI default (1h on a subscription)"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "list_triggers",
        "description": "Every trigger this unit holds, as its current record. A trigger watches a source and decides that work exists; it never starts a session -- the gateway's heartbeat tick does that, through the gates. Reading is open to every peer.",
        "method": "GET",
        "path": "/triggers",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_trigger",
        "description": "One trigger's current record, by name. Names come from list_triggers.",
        "method": "GET",
        "path": "/triggers/{name}",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "get_trigger_cursor",
        "description": "Where a watch has got to: the item ids it has seen, when it last saw something new, how many matches are pending, and when it last fired. This is the evidence a watch is working -- a cursor that never moves means the source is not being read, and one that moves without firing means the predicate never holds.",
        "method": "GET",
        "path": "/triggers/{name}/cursor",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
    {
        "name": "write_trigger",
        "description": "Write a trigger. One call for create and update: `name` is the identity and the store is append-only, so writing an existing name adds a revision. **Fields you leave out keep their current value**; send null to remove one. A new trigger needs source; `{name, enabled: true}` alone is the activation write. A trigger is **created inactive** whatever `enabled` says, and **editing a live one switches it off** -- an edit can change what it watches or what it creates. A write touching only `enabled` is the activation path. `source.kind` is http-json, rss, or schedule; a schedule fetches nothing and takes no predicate, its interval is the whole condition. The predicate is a flat ANDed list of [field, operator, value]; fields are count_since_fire, age_since_last_seen, or a dotted path into one fetched item. `emits` is the task a firing creates, and `emits.afk` true means an agent may run it alone -- which is what makes a trigger spend money unattended. `emits.priority` (high, medium, low; default medium) orders pu's queue -- high for runs meant for a specific time, like a morning brief; low for work that may run any time in a window. `emits.stale_after_seconds` closes the task as expired, and tells the owner, if no session has started it by then; a started run is never cut off. `emits.per_item` true creates one task per matched new item, each carrying only its item, at most `emits.max_per_fire` (default 20) per firing; the rest wait for the next fetch. Every firing creates its own task, even while an earlier one from the same trigger is still open.",
        "method": "POST",
        "path": "/triggers",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "the identity, immutable"},
                "purpose": {"type": "string", "description": "what this watches and why, read by a person deciding whether to activate it"},
                "source": {
                    "type": "object",
                    "description": "what this trigger watches. http-json and rss need a url; schedule needs every_seconds and fetches nothing.",
                    "properties": {
                        "kind": {"type": "string", "enum": list(triggers.SOURCE_KINDS)},
                        "url": {"type": "string"},
                        "items_path": {"type": "string", "description": "dotted path to the list of items, when a json source does not return one at the top level"},
                        "id_path": {"type": "string", "description": "dotted path to an item's stable identity; defaults to guid, id, link or url"},
                        "every_seconds": {"type": "number", "description": "a schedule: the interval. A watch (http-json, rss): how often it may fetch, default 300, never faster than the heartbeat. A watch also backs off when its source answers 429 or 503."},
                    },
                    "required": ["kind"],
                },
                "predicate": {
                    "type": "array",
                    "description": "flat ANDed clauses, each [field, operator, value]. No OR, no nesting: anything richer should wake a session and decide in English.",
                    "items": {"type": "array"},
                },
                "emits": {
                    "type": "object",
                    "description": "the task a firing creates",
                    "properties": {
                        "kind": {"type": "string", "enum": list(records.KINDS)},
                        "tags": {"type": "array", "items": {"type": "string"}, "description": "a session type claims work by kind and tag, so this is how a firing reaches the type written for it"},
                        "project": {"type": "string"},
                        "afk": {"type": "boolean", "description": "may an agent run the created task alone. False means it waits for a person."},
                        "title": {"type": "string", "description": "the task's description; derived from the trigger name if absent"},
                    },
                    "required": ["kind"],
                },
                "enabled": {"type": "boolean", "description": "a trigger is evaluated only while this is true. Ignored on the first write -- a new trigger is always created inactive."},
            },
            "required": ["name"],
        },
    },
    {
        "name": "rename_session_type",
        "description": "Change a session type's name. Nothing routes by name -- a trigger reaches a session through the kind and tags it emits -- so a rename cannot unwire anything. It costs history: runs are recorded against the name, so this type's past runs stay under the old one. The old name is retired, not deleted, and stops appearing in listings. A rename does not switch the type off, because a name changes nothing about what it does.",
        "method": "POST",
        "path": "/session-types/{name}/rename",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "the name it has now"},
                "to": {"type": "string", "description": "the name it should have; refused if something already holds it"},
            },
            "required": ["name", "to"],
        },
    },
    {
        "name": "rename_trigger",
        "description": "Change a trigger's name, carrying its cursor across so it does not re-report everything its source is still serving. Nothing routes by name, so a rename cannot unwire anything. The old name is retired rather than deleted.",
        "method": "POST",
        "path": "/triggers/{name}/rename",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "the name it has now"},
                "to": {"type": "string", "description": "the name it should have"},
            },
            "required": ["name", "to"],
        },
    },
    {
        "name": "dry_run_session_type",
        "description": "Show exactly what a draft session type would run as, writing nothing and launching nothing: the generated CLAUDE.md, the tools it would be granted, where it would run, the model, the agent role and the claude argv. Pass `task` to also get the full prompt that task would produce. Takes the same body as write_session_type.",
        "method": "POST",
        "path": "/session-types/dry-run",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "purpose": {"type": "string"},
                "prompt": {"type": "string"},
                "grant": {"type": "string", "enum": sorted(session_types.GRANTS)},
                "model": {"type": "string"},
                "agent_role": {"type": "string"},
                "claims": {"type": "object"},
                "task": {"type": "string", "description": "optional task uuid, to preview the full prompt it would produce"},
            },
            "required": ["name", "purpose", "prompt", "grant"],
        },
    },
    {
        "name": "dry_run_trigger",
        "description": "Evaluate a draft trigger now and report what it would do, writing nothing: no record, no task, no cursor advance. Returns whether the fetch succeeded, how many items it returned, how many are new, which ones match the predicate, whether it would fire, and the exact task it would create. The only way to find out whether a predicate holds against what a source is actually serving, short of activating the trigger and waiting. Takes the same body as write_trigger; `enabled` is ignored.",
        "method": "POST",
        "path": "/triggers/dry-run",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "source": {"type": "object"},
                "predicate": {"type": "array", "items": {"type": "array"}},
                "emits": {"type": "object"},
            },
            "required": ["name", "source"],
        },
    },
    {
        "name": "list_mcp_servers",
        "description": "The MCP servers a session type can attach, by name. Holonic MCP is not listed: it is attached to every session.",
        "method": "GET",
        "path": "/mcp-servers",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "write_mcp_server",
        "description": "Add or revise a named MCP server in the registry (append-only; writing an existing name adds a revision). http only. A header value must be a ${ENV_VAR} placeholder filled from pu's environment at launch -- a literal token is refused, since the log is kept forever. Every write notifies the owner. A session type reaches a server only once it lists it in mcp_servers.",
        "method": "POST",
        "path": "/mcp-servers",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "lowercase letters, digits, - and _; no dot"},
                "url": {"type": "string"},
                "headers": {"type": "object", "description": "e.g. {\"Authorization\": \"Bearer ${GITHUB_TOKEN}\"}"},
                "purpose": {"type": "string"},
            },
            "required": ["name", "url"],
        },
    },
    {
        "name": "move_task",
        "description": "Move a task to another map, change its project, or retitle it -- body, annotations and blocking are kept, and the task is annotated with where it came from. The placement rule applies: a ticket's project must equal its map's project or be nested under it. Giving a new parent without a project takes the new map's project. A map can be retitled or moved to another project, but not if that would misplace its tickets.",
        "method": "POST",
        "path": "/tasks/{uuid}/move",
        "input_schema": {
            "type": "object",
            "properties": {
                "uuid": {"type": "string"},
                "parent": {"type": "string", "description": "uuid (or 8+ char prefix) of the map to move under"},
                "project": {"type": "string"},
                "title": {"type": "string"},
            },
            "required": ["uuid"],
        },
    },
    {
        "name": "audit_tasks",
        "description": "Every placement fault in the queue: tasks without a map, tickets whose project does not belong under their map's, tickets under a closed map, maps without a project. Read-only. The same check runs daily on its own and notifies the owner of new faults.",
        "method": "GET",
        "path": "/audit",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_running",
        "description": "The sessions running right now: task, session type, agent role, when it started and how long it has run.",
        "method": "GET",
        "path": "/running",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "needs_attention",
        "description": "Everything waiting on a person, in two groups. waiting_on_you: open grilling and prototype tickets on the frontier, tasks pu handed to a person (tagged needs_human), and session types or triggers written but never activated. faults: stale run claims and placement faults -- each was also notified when it appeared.",
        "method": "GET",
        "path": "/attention",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_spend",
        "description": "What sessions cost and how many ran, per day, ISO week (Monday start) or month, over any date range: each period has cost_usd, runs, and outcomes counted by outcome. Use these counts rather than counting run rows. Periods with no spend appear as zero. With no range: the last 14 days, 8 weeks or 6 months.",
        "method": "GET",
        "path": "/spend",
        "input_schema": {
            "type": "object",
            "properties": {
                "by": {"type": "string", "enum": ["day", "week", "month"]},
                "from": {"type": "string", "description": "YYYY-MM-DD, inclusive"},
                "to": {"type": "string", "description": "YYYY-MM-DD, inclusive; default today"},
            },
        },
    },
    {
        "name": "list_tick_log",
        "description": "Why something did or did not run: each tick's decision, most recent first -- a session ran, a gate refused (and which), the unit is paused, nothing was runnable, what triggers created. A decision identical to the previous one is not repeated, so a gate blocked for hours is one entry.",
        "method": "GET",
        "path": "/ticks",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "default 50, capped at 500"},
            },
        },
    },
    {
        "name": "list_scopes",
        "description": "Scoped limits: each scope (an agent role, then sub-roles, e.g. system.spec) with its limits, how many of its runs are in flight, and what it spent today. A session type's runs count against its scope (agent_role + sub_role) and every scope above it.",
        "method": "GET",
        "path": "/scopes",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "set_scope_limits",
        "description": "Set a scope's limits at runtime: max_concurrent runs at once, daily_budget_usd spent today, and five_hour / seven_day account-usage ceilings (a share, 0-1, below the node's own). Send only the fields to change; null removes one. A run in a scope over a limit waits and other scopes are untouched.",
        "method": "POST",
        "path": "/scopes/{scope}",
        "input_schema": {
            "type": "object",
            "properties": {
                "scope": {"type": "string", "description": "e.g. system.spec"},
                "max_concurrent": {"type": ["integer", "null"], "minimum": 0},
                "daily_budget_usd": {"type": ["number", "null"]},
                "five_hour": {"type": ["number", "null"]},
                "seven_day": {"type": ["number", "null"]},
            },
            "required": ["scope"],
        },
    },
    {
        "name": "set_max_concurrent",
        "description": "How many sessions may run at once, as a live setting kept across restarts (default from PU_MAX_CONCURRENT, else 1). Still only one session starts per tick, and never two in one repository. Within the runway of the daily cap or a usage ceiling the effective ceiling drops to one on its own. Set a daily cost cap before raising this.",
        "method": "POST",
        "path": "/concurrency",
        "input_schema": {
            "type": "object",
            "properties": {"max": {"type": "integer", "minimum": 1}},
            "required": ["max"],
        },
    },
    {
        "name": "set_paused",
        "description": "The kill switch. While paused, triggers are not evaluated and no session starts; on resume, schedules do not catch up on the paused windows. Pausing one session type is write_session_type with enabled false instead. A running session is left to finish.",
        "method": "POST",
        "path": "/pause",
        "input_schema": {
            "type": "object",
            "properties": {
                "paused": {"type": "boolean"},
                "reason": {"type": "string", "description": "shown wherever the pause is reported"},
            },
            "required": ["paused"],
        },
    },
    {
        "name": "list_session_runs",
        "description": "Recorded session runs, most recent first: which session type ran, against which task, what it cost, how long it took, how many turns, which tools it was refused, and what it concluded. This is the history of what this unit's agents have actually done. Filter by `task` for one task's runs, or by `agent_role` for everything one agent did.",
        "method": "GET",
        "path": "/sessions",
        "input_schema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "most recent first; default 50, capped at 500"},
                "task": {"type": "string", "description": "only runs against this task uuid"},
                "agent_role": {"type": "string", "description": "only runs under this agent role, e.g. system or finance"},
                "session_type": {"type": "string", "description": "only runs of this session type, e.g. limit 1 for its latest run"},
                "summary": {"type": "boolean", "description": "leave out each run's report, detail, tool calls and refusals. A full row can run to several thousand characters, so ask for this when reading many rows"},
            },
        },
    },
    {
        "name": "get_session_run",
        "description": "One recorded run, with the full prompt it was given. The raw stream is deliberately not returned -- it is the largest thing this unit keeps and nothing on the other end can render it.",
        "method": "GET",
        "path": "/sessions/{task_uuid}/{run_id}",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_uuid": {"type": "string"},
                "run_id": {"type": "string"},
            },
            "required": ["task_uuid", "run_id"],
        },
    },
    {
        "name": "list_docs",
        "description": "Index of this unit's own documentation: name, title, summary and size, so a caller can decide what not to fetch.",
        "method": "GET",
        "path": "/docs",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_doc",
        "description": "One of this unit's documents, as Markdown. Names come from list_docs.",
        "method": "GET",
        "path": "/docs/{name}",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    },
]


# What `GET /sessions?summary=true` drops: the fields that make a row
# thousands of characters. Twenty full rows overflow what a session can hold
# in one tool result, and a session without a shell cannot read the spill.
SUMMARY_LEAVES_OUT = ("report", "detail", "tool_calls", "permission_denials")


# What a person may press on the dashboard (UNIT_STANDARDS.md, "GET
# /actions"). The node's proxy forwards a POST only to a path declared here,
# and audits it; the MCP bridge never reads this list, so none of it is
# offered to an agent. Unadvertised and audited -- not enforced as
# human-only, since nothing authenticates a caller yet.
#
# The fewest paths that work: switching a session type or a trigger on or
# off, pausing every start, and editing one from its panel. An edit through
# here counts as the owner's (Andrey, 2026-11-01, option a), so it has its own
# path rather than reusing POST /session-types -- that one is an agent tool,
# and an agent's edit to a live record must still switch it off. The two dry
# runs write nothing; they are here because the framed page can only POST to
# a declared path.
ACTIONS = [
    {
        "name": "edit_session_type",
        "description": "Create or edit one session type as its owner: the fields sent are changed, everything else is kept, and a live type stays on.",
        "method": "POST",
        "path": "/session-types/{name}/edit",
        "input_schema": {"type": "object"},
    },
    {
        "name": "edit_trigger",
        "description": "Create or edit one trigger as its owner: the fields sent are changed, everything else is kept, and a live trigger stays on.",
        "method": "POST",
        "path": "/triggers/{name}/edit",
        "input_schema": {"type": "object"},
    },
    {
        "name": "dry_run_session_type",
        "description": "Show what a draft session type would run as. Writes nothing.",
        "method": "POST",
        "path": "/session-types/dry-run",
        "input_schema": {"type": "object"},
    },
    {
        "name": "dry_run_trigger",
        "description": "Evaluate a draft trigger now. Writes nothing.",
        "method": "POST",
        "path": "/triggers/dry-run",
        "input_schema": {"type": "object"},
    },
    {
        "name": "set_session_type_enabled",
        "description": "Switch one session type on or off. Nothing else about it changes; running sessions are not stopped.",
        "method": "POST",
        "path": "/session-types/{name}/enabled",
        "input_schema": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}},
            "required": ["enabled"],
        },
    },
    {
        "name": "set_trigger_enabled",
        "description": "Switch one trigger on or off. Nothing else about it changes.",
        "method": "POST",
        "path": "/triggers/{name}/enabled",
        "input_schema": {
            "type": "object",
            "properties": {"enabled": {"type": "boolean"}},
            "required": ["enabled"],
        },
    },
    {
        "name": "delete_session_type",
        "description": "Delete one authored session type. It leaves every listing and its tasks stop waiting on it; its past runs stay recorded. Built-in and declared types are refused.",
        "method": "POST",
        "path": "/session-types/{name}/delete",
        "input_schema": {"type": "object"},
    },
    {
        "name": "delete_trigger",
        "description": "Delete one trigger. It is never evaluated again and leaves every listing; the tasks it already created stay.",
        "method": "POST",
        "path": "/triggers/{name}/delete",
        "input_schema": {"type": "object"},
    },
    {
        "name": "set_scope_limits",
        "description": "Set one scope's limits: max_concurrent, daily_budget_usd, five_hour, seven_day; null removes one.",
        "method": "POST",
        "path": "/scopes/{scope}",
        "input_schema": {"type": "object"},
    },
    {
        "name": "set_paused",
        "description": "Pause or resume everything: triggers and new session starts. Running sessions finish.",
        "method": "POST",
        "path": "/pause",
        "input_schema": {
            "type": "object",
            "properties": {"paused": {"type": "boolean"}, "reason": {"type": "string"}},
            "required": ["paused"],
        },
    },
]


# ponytail: 30 s of staleness on the aggregates; in_flight is always live.
STATS_MAX_AGE = 30.0


def make_handler(
    store: taskstore.TaskStore,
    body_store: bodies.BodyStore,
    prompts_dir: Path,
    unit_root: Path,
    session_store=None,
    tick=None,
    type_store=None,
    trigger_store=None,
    state_dir=None,
):
    # The last computed /stats aggregates, shared by every request thread.
    stats_cache: dict = {"metrics": None, "at": 0.0, "computed_at": None,
                         "refreshing": False}
    stats_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        server_version = "pu/0.1"

        # BaseHTTPRequestHandler logs every request to stderr by default.
        def log_message(self, fmt, *args):  # noqa: A003
            pass

        # -- plumbing -------------------------------------------------

        def _json(self, status: int, payload) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _text(self, status: int, text: str,
                  content_type: str = "text/plain; charset=utf-8") -> None:
            raw = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _not_found(self) -> None:
            self._json(404, {"error": "not found"})

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise service.ServiceError("body is not valid JSON")
            if not isinstance(parsed, dict):
                raise service.ServiceError("body must be a JSON object")
            return parsed

        def _raw_if_text(self) -> str | None:
            """The request body as text when it was not sent as JSON.

            Returns None for a JSON request, which is what tells the
            handlers to parse it normally. Only `text/*` is accepted -- an
            absent or unrecognised content type falls through to JSON, so
            an existing caller cannot be silently reinterpreted."""
            content_type = (self.headers.get("Content-Type") or "").lower()
            if not content_type.startswith("text/"):
                return None
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return ""
            return self.rfile.read(length).decode("utf-8", errors="replace")

        def _gate(self) -> dict:
            """What the gates would decide right now. Degrades to an
            empty reading rather than taking /stats down with it: this is
            a diagnostic, and a diagnostic that can break the endpoint it
            is reported on is worse than an absent one."""
            if session_store is None:
                return {}
            try:
                return pipeline.gate_state(
                    session_store, unit_root, unit_root / "cost_policy.json",
                    state_dir=state_dir,
                )
            except OSError:
                return {}

        def _compute_stats(self) -> dict:
            metrics = service.stats(store, body_store)
            if session_store is not None:
                metrics["gate"] = self._gate()
                metrics["sessions"] = stats_mod.sessions(session_store)
                metrics["triggers"] = stats_mod.triggers(
                    trigger_store, store, session_store)
                metrics["unit"] = stats_mod.unit(state_dir, metrics["gate"])
            metrics["tasks"] = stats_mod.tasks(store)
            return metrics

        def _refresh_stats(self) -> None:
            try:
                metrics = self._compute_stats()
                with stats_lock:
                    stats_cache.update(
                        metrics=metrics, at=time.monotonic(),
                        computed_at=datetime.now(timezone.utc).isoformat())
            finally:
                stats_cache["refreshing"] = False

        def _cached_stats(self) -> tuple[str, dict]:
            """/stats must answer inside the proxy's 5 s (UNIT_STANDARDS,
            "Work in flight"); the aggregates took that long on their own.
            So it serves the last computed set and recomputes in the
            background once that set is older than STATS_MAX_AGE. Only the
            first call after a start computes inline."""
            if stats_cache["metrics"] is None:
                self._refresh_stats()
            else:
                with stats_lock:
                    stale = (time.monotonic() - stats_cache["at"] > STATS_MAX_AGE
                             and not stats_cache["refreshing"])
                    if stale:
                        stats_cache["refreshing"] = True
                if stale:
                    threading.Thread(target=self._refresh_stats,
                                     daemon=True).start()
            with stats_lock:
                return stats_cache["computed_at"], stats_cache["metrics"]

        def _path_parts(self) -> tuple[list[str], dict[str, list[str]]]:
            parsed = urlparse(self.path)
            # Percent-decode every segment. A uuid is safe, but a project
            # scope is not, and a path that is not decoded silently 404s
            # for every identifier containing a reserved character.
            parts = [unquote(p) for p in parsed.path.strip("/").split("/") if p]
            return parts, parse_qs(parsed.query)

        # -- routing --------------------------------------------------

        def do_GET(self):  # noqa: N802
            parts, query = self._path_parts()
            one = lambda k: (query.get(k) or [None])[0]  # noqa: E731

            try:
                if parts == ["health"]:
                    return self._json(200, {"status": "ok"})

                if parts[:1] == ["triggers"] and len(parts) <= 3:
                    if trigger_store is None:
                        return self._json(503, {"error": "no trigger store wired"})
                    if len(parts) == 1:
                        return self._json(200,
                                          service.list_triggers(trigger_store))
                    name = unquote(parts[1])
                    if len(parts) == 2:
                        record = service.get_trigger(trigger_store, name)
                    elif parts[2] == "cursor":
                        record = service.get_trigger_cursor(
                            trigger_store, name)
                    else:
                        return self._not_found()
                    if record is None:
                        return self._not_found()
                    return self._json(200, record)

                if parts[:1] == ["session-types"] and len(parts) <= 2:
                    if type_store is None:
                        return self._json(503, {"error": "no session-type store wired"})
                    if len(parts) == 1:
                        return self._json(200,
                                          service.list_session_types(type_store))
                    record = service.get_session_type(
                        type_store, unquote(parts[1]))
                    if record is None:
                        return self._not_found()
                    return self._json(200, record)

                if parts == ["stats"]:
                    computed_at, cached = self._cached_stats()
                    # Read fresh on every call: the deploy guard decides on
                    # in_flight, so it is never served from the cache.
                    metrics = dict(cached, in_flight=len(pipeline.running()),
                                   git_sha=os.environ.get("HOLONIC_GIT_SHA") or None,
                                   draining=bool(control.draining()))
                    return self._json(200, {
                        "unit": UNIT_NAME,
                        "computed_at": computed_at,
                        "metrics": metrics,
                    })

                if parts == ["dashboard"]:
                    # The page tier. The node reads the tier off this
                    # response -- text/html means "frame it below the
                    # chrome" -- so the content type is the whole of the
                    # declaration; see UNIT_STANDARDS.md, "Dashboards".
                    #
                    # pu is the escape-hatch case that section describes:
                    # its dashboard is a dependency graph, and a graph
                    # canvas is not expressible in the panel vocabulary.
                    # Everything else about the page tier is a cost we
                    # pay for that one thing.
                    try:
                        return self._text(
                            200, DASHBOARD_HTML.read_text(encoding="utf-8"),
                            "text/html; charset=utf-8",
                        )
                    except OSError:
                        # A missing file is "no dashboard", not a broken
                        # unit. 404 is a valid answer and the node lists
                        # us greyed rather than failing.
                        return self._not_found()

                if parts == ["gate"]:
                    return self._json(200, self._gate())

                if parts == ["mcp-servers"]:
                    if type_store is None:
                        return self._json(200, {"mcp_servers": []})
                    return self._json(200, service.list_mcp_servers(
                        mcpstore.McpStore(type_store.root)))

                if parts == ["audit"]:
                    return self._json(200, service.audit(store))

                if parts == ["ticks"]:
                    limit = int(one("limit") or 50)
                    return self._json(200, {"ticks": control.ticks(
                        state_dir, min(max(limit, 1), 500))})

                if parts == ["spend"]:
                    if session_store is None:
                        return self._json(200, {"days": []})
                    if one("by") or one("from") or one("to"):
                        try:
                            return self._json(200, session_store.cost_by_period(
                                one("by") or "day", one("from"), one("to")))
                        except ValueError as exc:
                            raise service.ServiceError(str(exc)) from None
                    # The dashboard's original call, kept working.
                    days = int(one("days") or 14)
                    return self._json(200, {
                        "days": session_store.cost_by_day(min(max(days, 1), 90))
                    })

                if parts == ["scopes"]:
                    running: dict[str, int] = {}
                    for r in pipeline.running():
                        key = r.get("scope") or r.get("agent_role") or "system"
                        running[key] = running.get(key, 0) + 1
                    spent = (pipeline.spend_by_scope(
                        session_store, datetime.now(timezone.utc).strftime("%Y-%m-%d"))
                        if session_store is not None else {})
                    return self._json(200, {
                        "scopes": (control.scope_limits(state_dir)
                                   if state_dir is not None else {}),
                        "running": running,
                        "spent_today_usd": {k: round(v, 4) for k, v in spent.items()}})

                if parts == ["running"]:
                    return self._json(200, {"running": pipeline.running()})

                if parts == ["attention"]:
                    return self._json(200, service.needs_attention(
                        store, type_store, trigger_store))

                if parts == ["sessions"]:
                    if session_store is None:
                        return self._json(200, {"sessions": []})
                    limit = int(one("limit") or 50)
                    runs = session_store.runs(
                        limit=min(max(limit, 1), 500),
                        task=one("task") or None,
                        agent_role=one("agent_role") or None,
                        session_type=one("session_type") or None,
                    )
                    if (one("summary") or "").lower() in ("1", "true"):
                        runs = [{k: v for k, v in r.items()
                                 if k not in SUMMARY_LEAVES_OUT} for r in runs]
                    return self._json(200, {"sessions": runs})

                if len(parts) == 3 and parts[0] == "sessions":
                    if session_store is None:
                        return self._not_found()
                    found = session_store.run(parts[1], parts[2])
                    return self._json(200, found) if found else self._not_found()

                # The raw stream, for analysis tooling only: HTTP and never a
                # tool, since it is the largest thing pu keeps and would land
                # whole in an agent's context (ticket 35ce8ae0).
                if (len(parts) == 4 and parts[0] == "sessions"
                        and parts[3] == "stream"):
                    raw = (session_store.stream(parts[1], parts[2])
                           if session_store is not None else None)
                    return (self._text(200, raw, "application/x-ndjson")
                            if raw is not None else self._not_found())

                if parts == ["tools"]:
                    return self._json(200, {"unit": UNIT_NAME, "tools": TOOLS})

                if parts == ["actions"]:
                    return self._json(200, {"unit": UNIT_NAME, "actions": ACTIONS})

                if parts == ["docs"]:
                    return self._json(
                        200, {"unit": UNIT_NAME, "docs": docs.build_index()}
                    )

                if len(parts) == 2 and parts[0] == "docs":
                    # Looked up in the derived index, never joined onto a
                    # path -- so "../../units.yaml" is simply not a key.
                    text = docs.read_doc(parts[1])
                    if text is None:
                        return self._not_found()
                    return self._text(200, text, "text/markdown; charset=utf-8")

                if len(parts) == 2 and parts[0] == "prompts":
                    tier = parts[1]
                    if tier not in PROMPT_TIERS:
                        return self._not_found()
                    try:
                        return self._text(
                            200, (prompts_dir / f"{tier}.md").read_text(encoding="utf-8")
                        )
                    except OSError:
                        return self._not_found()

                if parts == ["tasks"]:
                    return self._json(200, {"tasks": service.list_tasks(
                        store,
                        project=one("project"),
                        kind=one("kind"),
                        status=one("status") or "pending",
                        parent=one("parent"),
                    )})

                if len(parts) == 2 and parts[0] == "tasks":
                    found = service.get_task(store, body_store, parts[1])
                    return self._json(200, found) if found else self._not_found()

                if len(parts) == 3 and parts[0] == "tasks" and parts[2] == "body":
                    # Raw markdown, not JSON. A caller outside this unit
                    # reads a map with one curl and no jq -- which is not
                    # a nicety: jq is not present by default on Windows,
                    # and piping JSON through a shell to extract a field
                    # is where the quoting bugs live.
                    uuid = service.full_uuid(store, parts[1])
                    body = body_store.get(uuid) if uuid else None
                    if body is None:
                        return self._not_found()
                    return self._text(200, body, "text/markdown; charset=utf-8")

                if parts == ["sops"]:
                    return self._json(200, {
                        "sops": sops.catalogue(unit_root),
                        "broken": sops.validate(unit_root),
                    })

                if parts == ["projects"]:
                    return self._json(200, {"projects": service.list_projects(store)})

                if parts == ["frontier"]:
                    return self._json(200, {
                        "tasks": service.frontier(store, parent=one("parent"))
                    })

                if parts == ["queue"]:
                    return self._json(200, {
                        "tasks": service.queue(store, parent=one("parent"))
                    })

                return self._not_found()

            except (service.ServiceError, records.RecordError,
                    bodies.BodyError) as exc:
                return self._json(400, {"error": str(exc)})
            except (typestore.TypeStoreError, triggers.TriggerError) as exc:
                # Not the caller's mistake: the store itself is unreadable,
                # and the message says which line. 500 rather than 400 so a
                # client does not retry a request that was fine.
                return self._json(500, {"error": str(exc)})
            except taskstore.TaskError as exc:
                return self._json(502, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001
                # Anything uncaught kills the handler before it writes a
                # status, and the caller sees a dropped connection -- which
                # reads as "pu is down" rather than "pu refused this".
                return self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

        def do_POST(self):  # noqa: N802
            parts, _ = self._path_parts()

            try:
                # A body posted as raw markdown skips JSON entirely, so a
                # 5KB map with quotes and backticks in it needs no escaping
                # from whoever is sending it:
                #   curl -X POST --data-binary @map.md                 #        -H "Content-Type: text/markdown" <pu>/tasks/<id>/body
                raw_body = self._raw_if_text()
                payload = {} if raw_body is not None else self._body()

                if parts == ["maps"]:
                    return self._json(201, service.create_map(
                        store, body_store,
                        destination=payload.get("destination"),
                        project=payload.get("project"),
                        body=payload.get("body"),
                    ))

                if parts == ["tickets"]:
                    return self._json(201, service.create_ticket(
                        store, body_store,
                        parent=payload.get("parent"),
                        title=payload.get("title"),
                        kind=payload.get("kind"),
                        body=payload.get("body"),
                        tags=payload.get("tags") or (),
                        afk=bool(payload.get("afk")),
                        project=payload.get("project"),
                        priority=payload.get("priority"),
                    ))

                if len(parts) == 2 and parts[0] == "scopes":
                    if state_dir is None:
                        return self._json(503, {"error": "no state dir wired"})
                    try:
                        return self._json(200, {"scopes": control.set_scope_limits(
                            state_dir, parts[1],
                            {k: v for k, v in payload.items() if k != "scope"})})
                    except ValueError as exc:
                        raise service.ServiceError(str(exc)) from None

                if parts == ["concurrency"]:
                    if state_dir is None:
                        return self._json(503, {"error": "no state dir wired"})
                    try:
                        return self._json(200, control.set_max_concurrent(
                            state_dir, payload.get("max")))
                    except ValueError as exc:
                        raise service.ServiceError(str(exc)) from None

                if parts == ["drain"]:
                    if not isinstance(payload.get("drain"), bool):
                        raise service.ServiceError("drain must be true or false")
                    ttl = payload.get("ttl_s")
                    if ttl is not None and (isinstance(ttl, bool)
                                            or not isinstance(ttl, (int, float))
                                            or ttl <= 0):
                        raise service.ServiceError("ttl_s must be a positive number")
                    return self._json(200, control.set_drain(
                        payload["drain"], str(payload.get("by") or ""), ttl))

                if parts == ["pause"]:
                    if state_dir is None:
                        return self._json(503, {"error": "no state dir wired"})
                    if not isinstance(payload.get("paused"), bool):
                        raise service.ServiceError("paused must be true or false")
                    was = bool(control.paused(state_dir))
                    record = control.set_paused(
                        state_dir, payload["paused"],
                        str(payload.get("reason") or ""))
                    if was != payload["paused"]:
                        logs_client.record_event(
                            "sessions_off" if payload["paused"] else "sessions_on",
                            "unit", "pu",
                            record["reason"] or ("sessions switched off"
                                                 if payload["paused"] else
                                                 "sessions switched on"))
                    return self._json(200, record)

                if parts == ["trigger"]:
                    # The gateway pokes an already-running unit here rather
                    # than restarting it. One tick, synchronously: the cost
                    # gate runs inside it, so there is no path in that can
                    # route around the gate.
                    if tick is None:
                        return self._json(200, {"ran": False,
                                                "reason": "no pipeline wired"})
                    return self._json(200, tick())

                if (len(parts) == 3 and parts[2] == "edit"
                        and parts[0] in ("triggers", "session-types")):
                    if parts[0] == "triggers":
                        if trigger_store is None:
                            return self._json(503, {"error": "no trigger store wired"})
                        return self._json(200, service.edit_trigger(
                            trigger_store, parts[1], payload))
                    if type_store is None:
                        return self._json(503, {"error": "no session-type store wired"})
                    return self._json(200, service.edit_session_type(
                        type_store, parts[1], payload))

                if (len(parts) == 3 and parts[2] == "enabled"
                        and parts[0] in ("triggers", "session-types")):
                    if parts[0] == "triggers":
                        if trigger_store is None:
                            return self._json(503, {"error": "no trigger store wired"})
                        return self._json(200, service.set_trigger_enabled(
                            trigger_store, parts[1], payload.get("enabled")))
                    if type_store is None:
                        return self._json(503, {"error": "no session-type store wired"})
                    return self._json(200, service.set_session_type_enabled(
                        type_store, parts[1], payload.get("enabled")))

                if (len(parts) == 3 and parts[2] == "rename"
                        and parts[0] in ("triggers", "session-types")):
                    target = (trigger_store if parts[0] == "triggers"
                              else type_store)
                    if target is None:
                        return self._json(503, {"error": "no store wired"})
                    rename = (service.rename_trigger if parts[0] == "triggers"
                              else service.rename_session_type)
                    return self._json(200, rename(
                        target, parts[1], payload.get("to") or ""))

                if (len(parts) == 3 and parts[2] == "delete"
                        and parts[0] in ("triggers", "session-types")):
                    target = (trigger_store if parts[0] == "triggers"
                              else type_store)
                    if target is None:
                        return self._json(503, {"error": "no store wired"})
                    delete = (service.delete_trigger if parts[0] == "triggers"
                              else service.delete_session_type)
                    return self._json(200, delete(target, parts[1]))

                if parts == ["mcp-servers"]:
                    if type_store is None:
                        return self._json(503, {"error": "no state wired"})
                    return self._json(201, service.write_mcp_server(
                        mcpstore.McpStore(type_store.root), payload))

                if parts == ["session-types", "dry-run"]:
                    if type_store is None:
                        return self._json(503, {"error": "no session-type store wired"})
                    return self._json(200, service.dry_run_session_type(
                        type_store, payload, store, body_store, unit_root))

                if parts == ["triggers", "dry-run"]:
                    # Before the bare `triggers` branch is irrelevant --
                    # the patterns are disjoint -- but it is a read
                    # dressed as a POST, and keeping it adjacent to the
                    # write it previews is how a reader finds it.
                    return self._json(200, service.dry_run_trigger(
                        trigger_store, payload))

                if parts == ["triggers"]:
                    if trigger_store is None:
                        return self._json(503, {"error": "no trigger store wired"})
                    return self._json(201, service.write_trigger(
                        trigger_store, payload))

                if parts == ["session-types"]:
                    if type_store is None:
                        return self._json(503, {"error": "no session-type store wired"})
                    return self._json(201, service.write_session_type(
                        type_store, payload))

                if len(parts) == 3 and parts[0] == "tasks":
                    uuid, action = parts[1], parts[2]
                    if action == "blocking":
                        return self._json(200, service.wire_blocking(
                            store, uuid, payload.get("blocked_by") or ()
                        ))
                    if action == "claim":
                        return self._json(200, service.claim(store, uuid))
                    if action == "move":
                        return self._json(200, service.move_task(
                            store, uuid, parent=payload.get("parent"),
                            project=payload.get("project"),
                            title=payload.get("title")))
                    if action == "resolve":
                        return self._json(200, service.resolve(
                            store, uuid, payload.get("answer")
                        ))
                    if action == "body":
                        return self._json(200, service.set_body(
                            store, body_store, uuid,
                            raw_body if raw_body is not None
                            else (payload.get("body") or ""),
                        ))

                return self._not_found()

            except service.ConflictError as exc:
                return self._json(409, {"error": str(exc)})
            except (service.ServiceError, records.RecordError,
                    bodies.BodyError, typestore.TypeStoreError,
                    triggers.TriggerError) as exc:
                return self._json(400, {"error": str(exc)})
            except taskstore.TaskError as exc:
                return self._json(502, {"error": str(exc)})
            except Exception as exc:  # noqa: BLE001 -- see do_GET
                return self._json(500, {"error": f"{type(exc).__name__}: {exc}"})

    return Handler


def build_server(
    host: str,
    port: int,
    store: taskstore.TaskStore,
    body_store: bodies.BodyStore,
    prompts_dir: Path,
    unit_root: Path | None = None,
    session_store=None,
    tick=None,
    type_store=None,
    trigger_store=None,
    state_dir=None,
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(
        (host, port),
        make_handler(
            store, body_store, prompts_dir,
            Path(unit_root) if unit_root else Path("."),
            session_store, tick, type_store, trigger_store,
            Path(state_dir) if state_dir else None,
        ),
    )
