"""The per-type knobs the spec migration needs (ticket 35ce8ae0, Andrey
2026-12-16): tool allow and deny lists, reading /refs, a per-run budget, a
timeout, the failure policy, and the scope a type runs under."""

from __future__ import annotations

import pytest

from pu import runner, session_types, typestore

BASE = {"name": "spec.auditor", "purpose": "p", "prompt": "x", "grant": "none",
        "origin": "authored"}


def a_type(**fields):
    record = typestore.validate(dict(BASE, **fields))
    return session_types.SessionType(name=record["name"], dir=None, record=record)


def argv_of(stype, bridge="http://bridge"):
    return runner.build_argv(
        allowed_tools=stype.allowed_tools, model=stype.model,
        mcp_bridge_url=bridge, tools=stype.bridge_tools, deny=stype.deny,
        add_dirs=stype.read_dirs, max_budget_usd=stype.max_budget_usd)


def flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


def test_without_new_fields_the_argv_is_unchanged():
    argv = argv_of(a_type())
    assert flag(argv, "--allowedTools") == "mcp__mcp-bridge__*"
    for absent in ("--disallowedTools", "--add-dir", "--max-budget-usd"):
        assert absent not in argv


def test_a_tool_list_replaces_the_bridge_wildcard():
    argv = argv_of(a_type(tools=["mcp__mcp-bridge__mu-spec_get_entry"],
                          deny=["Bash", "WebFetch"]))
    assert flag(argv, "--allowedTools") == "mcp__mcp-bridge__mu-spec_get_entry"
    assert flag(argv, "--disallowedTools") == "Bash,WebFetch"


def test_an_empty_tool_list_grants_no_bridge_tool():
    assert "--allowedTools" not in argv_of(a_type(tools=[]))


def test_a_tool_list_may_only_narrow():
    with pytest.raises(typestore.TypeStoreError):
        a_type(tools=["Bash"])
    with pytest.raises(typestore.TypeStoreError):
        a_type(tools=["mcp__other__x"])
    a_type(tools=["mcp__ext__x"], mcp_servers=["ext"])


def test_read_dirs_live_under_refs_and_grant_reading_there(monkeypatch):
    monkeypatch.setenv("PU_REFS_ROOT", "/refs")
    argv = argv_of(a_type(read_dirs=["/refs/arcanum"]))
    assert flag(argv, "--add-dir") == "/refs/arcanum"
    assert "Read,Grep,Glob" in flag(argv, "--allowedTools")
    for bad in ("/etc", "/refs/../etc", "refs/x", "/refsx"):
        with pytest.raises(typestore.TypeStoreError):
            a_type(read_dirs=[bad])


def test_budget_timeout_failure_policy_and_scope():
    t = a_type(max_budget_usd=10, timeout_seconds=5400, on_failure="close",
               notify=False, sub_role="spec")
    assert flag(argv_of(t), "--max-budget-usd") == "10"
    assert (t.timeout_seconds, t.on_failure, t.notify) == (5400, "close", False)
    assert t.scope == "system.spec"
    plain = a_type()
    assert (plain.timeout_seconds, plain.on_failure, plain.notify) == (None, "retry", True)
    assert plain.scope == "system"
    for bad in ({"on_failure": "maybe"}, {"timeout_seconds": 0},
                {"max_budget_usd": -1}, {"notify": "no"}, {"sub_role": "Bad Role"}):
        with pytest.raises(typestore.TypeStoreError):
            a_type(**bad)


def test_a_run_past_its_timeout_is_killed_and_says_so(tmp_path):
    import sys
    done = runner.subprocess_runner(
        [sys.executable, "-c", "import time; print('started', flush=True); time.sleep(30)"],
        tmp_path, "", timeout=1)
    assert done.timed_out is True and "started" in done.stdout


def _tick_with(tmp_path, store, body_store, monkeypatch, record, result):
    from pu import pipeline, sessions
    told, seen = [], {}
    monkeypatch.setattr(pipeline.notify, "notify_owner",
                        lambda *a, **k: told.append(a))
    types = typestore.TypeStore(tmp_path / "types")
    types.append(dict(BASE, enabled=True, claims={"kind": "research", "tags": ["spec"]},
                      **record))
    uuid = store.add("audit", tags=["afk", "spec"], kind="research")

    def fake(**kw):
        seen.update(kw)
        return result
    pipeline.tick(store, body_store, sessions.SessionStore(tmp_path / "s"),
                  pipeline.Path(__file__).resolve().parent.parent,
                  tmp_path / "peers.json", tmp_path / "cost.json",
                  session_runner=fake, type_store=types,
                  tracker_path=tmp_path / "tracker.json")
    return store.get(uuid), told, seen


def test_close_on_failure_closes_at_once_and_quietly(
        tmp_path, store, body_store, monkeypatch):
    task, told, seen = _tick_with(
        tmp_path, store, body_store, monkeypatch,
        {"on_failure": "close", "notify": False, "timeout_seconds": 90,
         "tools": [], "deny": ["Bash"]},
        runner.SessionResult(1, text=""))
    assert task.status == "completed"
    assert not [t for t in told if "failed" in str(t)]
    assert any(a.startswith("run failed:") for a in task.annotations)
    assert seen["timeout"] == 90 and seen["tools"] == () and seen["deny"] == ("Bash",)


def test_a_timed_out_run_has_its_own_failure_class(
        tmp_path, store, body_store, monkeypatch):
    task, _, seen = _tick_with(
        tmp_path, store, body_store, monkeypatch, {},
        runner.SessionResult(-9, text="", timed_out=True))
    assert task.status == "pending"  # default policy: retried once
    assert any("timed out" in a for a in task.annotations)
    from pu import sessions
    [run] = sessions.SessionStore(tmp_path / "s").runs()
    assert run["failure_class"] == "timeout"
    assert seen["timeout"] == 3600


# -- scoped limits (ticket 29efb26b) ----------------------------------------


def test_scope_limits_are_set_cleared_and_validated(tmp_path):
    from pu import control
    control.set_scope_limits(tmp_path, "system.spec",
                             {"max_concurrent": 3, "five_hour": 0.5})
    assert control.scope_limits(tmp_path)["system.spec"]["max_concurrent"] == 3
    control.set_scope_limits(tmp_path, "system.spec", {"max_concurrent": None})
    assert "max_concurrent" not in control.scope_limits(tmp_path)["system.spec"]
    control.set_scope_limits(tmp_path, "system.spec", {"five_hour": None})
    assert "system.spec" not in control.scope_limits(tmp_path)
    for bad in ({"max_concurrent": -1}, {"five_hour": 1.5},
                {"daily_budget_usd": 0}, {"colour": 1}):
        with pytest.raises(ValueError):
            control.set_scope_limits(tmp_path, "system.spec", bad)
    with pytest.raises(ValueError):
        control.set_scope_limits(tmp_path, "Bad Scope", {"max_concurrent": 1})


def test_a_scope_over_its_limits_is_held_and_others_are_not():
    from pu import pipeline
    limits = {"system.spec": {"max_concurrent": 1, "daily_budget_usd": 5,
                              "five_hour": 0.5},
              "system": {"max_concurrent": 3}}
    usage = {"five_hour": {"utilization": 0.4}}
    hold = lambda scope, running, spend, u=usage: pipeline.scope_hold(
        scope, running, spend, limits, u)
    assert hold("system.spec", [], {}) is None
    assert "system.spec" in hold("system.spec", ["system.spec"], {})
    assert hold("system", ["system.spec"], {}) is None
    assert "system" in hold("system.review", ["system.spec", "system", "system"], {})
    assert "budget" in hold("system.spec", [], {"system.spec": 5.2})
    assert "five_hour" in hold("system.spec", [], {},
                               {"five_hour": {"utilization": 0.55}})
    assert hold("manager", ["system.spec"] * 5, {"system.spec": 99}) is None


def test_a_held_scope_skips_its_task_and_the_next_one_runs(
        tmp_path, store, body_store, monkeypatch):
    from pu import control, pipeline, sessions
    monkeypatch.setattr(pipeline.notify, "notify_owner", lambda *a, **k: None)
    types = typestore.TypeStore(tmp_path / "types")
    types.append(dict(BASE, enabled=True, sub_role="spec",
                      claims={"kind": "research", "tags": ["spec"]}))
    types.append(dict(BASE, name="lookup", enabled=True,
                      claims={"kind": "research"}))
    held = store.add("audit", tags=["afk", "spec"], kind="research", priority="H")
    free = store.add("look something up", tags=["afk"], kind="research")
    control.set_scope_limits(tmp_path, "system.spec", {"max_concurrent": 0})
    ran = []
    result = pipeline.tick(
        store, body_store, sessions.SessionStore(tmp_path / "s"),
        pipeline.Path(__file__).resolve().parent.parent,
        tmp_path / "peers.json", tmp_path / "cost.json",
        session_runner=lambda **k: ran.append(k["prompt"]) or runner.SessionResult(
            0, text=pipeline_report()),
        type_store=types, tracker_path=tmp_path / "tracker.json")
    assert result.task_uuid == free
    assert store.get(held).status == "pending" and len(ran) == 1


def pipeline_report():
    return ("OUTCOME: done\nGOAL: g\nACTIONS: a\nREASONING: r\n"
            "EVIDENCE: e\nNEEDS HUMAN: none")


def test_a_spec_ticket_carries_a_megabyte_pack_and_never_expires(store, body_store):
    """Checks for the spec driver: packs run to 60k chars, so 1 MB is ample
    headroom, and a ticket (unlike trigger work) never gets an expiry."""
    from pu import pipeline, service
    parent = service.create_map(store, body_store, "spec run", project="spec.demo")["uuid"]
    pack = ("x" * 1023 + "\n") * 1024
    uuid = service.create_ticket(store, body_store, parent, "audit L2", "execution",
                                 body=pack, tags=["spec-auditor"], afk=True,
                                 project="spec.demo")["uuid"]
    assert body_store.get(uuid) == pack
    assert not store.get(uuid).expires
    assert pack in pipeline.build_prompt(store.get(uuid), body_store.get(uuid),
                                         pipeline.Path(__file__).resolve().parent.parent)


def test_a_budget_stop_is_its_own_failure_class(tmp_path, store, body_store, monkeypatch):
    """Measured on the node: --max-budget-usd ends the run with result
    subtype error_max_budget_usd. Not infrastructure, which a filer refiles."""
    import json as _json
    from pu import sessions
    line = _json.dumps({"type": "result", "subtype": "error_max_budget_usd",
                        "is_error": True, "total_cost_usd": 0.002, "num_turns": 2})
    result = runner.parse_stream(line + "\n")
    assert result.over_budget
    task, _, _ = _tick_with(tmp_path, store, body_store, monkeypatch,
                            {"on_failure": "close", "max_budget_usd": 0.001},
                            __import__("dataclasses").replace(result, exit_code=1))
    [run] = sessions.SessionStore(tmp_path / "s").runs()
    assert run["failure_class"] == "budget" and task.status == "completed"


# -- per-type prompt-cache lifetime (ticket 9caa26fa) ---------------------


def test_cache_ttl_is_validated_and_reaches_the_session_env(tmp_path):
    import sys
    assert a_type(cache_ttl="5m").cache_ttl == "5m"
    assert a_type().cache_ttl is None
    with pytest.raises(typestore.TypeStoreError):
        a_type(cache_ttl="10m")
    seen = {}

    def fake(argv, cwd, stdin, timeout=None, env=None):
        seen["env"] = env
        return runner.CompletedRun(0, "", "")
    runner.run_session("p", None, runner=fake, cache_ttl="5m")
    assert seen["env"] == {"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"}

    done = runner.subprocess_runner(
        [sys.executable, "-c",
         "import os; print(os.environ.get('CLAUDE_CODE_PROMPT_CACHE_TTL'))"],
        tmp_path, "", env={"CLAUDE_CODE_PROMPT_CACHE_TTL": "5m"})
    assert done.stdout.strip() == "5m"


def test_a_type_s_cache_ttl_is_passed_at_launch(tmp_path, store, body_store, monkeypatch):
    _, _, seen = _tick_with(tmp_path, store, body_store, monkeypatch,
                            {"cache_ttl": "5m"},
                            runner.SessionResult(0, text=pipeline_report()))
    assert seen["cache_ttl"] == "5m"


# -- a ticket's system prefix (PU 15739a55) --------------------------------


def test_the_body_above_the_marker_becomes_the_system_prefix(
        tmp_path, store, body_store, monkeypatch):
    """Measured on the node 2026-12-25: a stable prefix passed with
    --append-system-prompt-file is read back from cache across runs; inline
    in the prompt it never is."""
    from pu import pipeline, sessions
    monkeypatch.setattr(pipeline.notify, "notify_owner", lambda *a, **k: None)
    types = typestore.TypeStore(tmp_path / "types")
    types.append(dict(BASE, enabled=True, claims={"kind": "research", "tags": ["px"]}))
    uuid = store.add("audit", tags=["afk", "px"], kind="research")
    body_store.set(uuid, "STABLE BRIEF\n" + pipeline.PREFIX_MARKER + "\nunit content\n")
    seen = {}

    def fake(**kw):
        path = kw.get("append_system_prompt_file")
        seen.update(kw, prefix=open(path, encoding="utf-8").read() if path else None)
        return runner.SessionResult(0, text=pipeline_report())
    session_store = sessions.SessionStore(tmp_path / "s")
    pipeline.tick(store, body_store, session_store,
                  pipeline.Path(__file__).resolve().parent.parent,
                  tmp_path / "peers.json", tmp_path / "cost.json",
                  session_runner=fake, type_store=types,
                  tracker_path=tmp_path / "tracker.json")
    assert seen["prefix"] == "STABLE BRIEF\n"
    assert "unit content" in seen["prompt"] and "STABLE BRIEF" not in seen["prompt"]
    assert not list((tmp_path / "prefixes").glob("*"))  # removed after the run
    [run] = session_store.runs()
    recorded = session_store.run(run["task_uuid"], run["run_id"])["prompt"]
    assert "STABLE BRIEF" in recorded and "unit content" in recorded


def test_a_body_without_the_marker_is_unchanged():
    from pu import pipeline
    assert pipeline.split_prefix("plain body") == (None, "plain body")
    assert pipeline.split_prefix(None) == (None, None)
    argv = runner.build_argv(append_system_prompt_file="/x/p.md")
    assert argv[argv.index("--append-system-prompt-file") + 1] == "/x/p.md"
