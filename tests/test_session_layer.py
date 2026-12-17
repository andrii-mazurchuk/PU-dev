"""The session layer: SOPs, discovery, argv, the tick."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pu import (
    guards,
    logs_client,
    notify,
    pipeline,
    records,
    repo_setup,
    runner,
    session_types,
    sessions,
    sops,
)

UNIT_ROOT = Path(__file__).resolve().parent.parent


# -- SOPs ------------------------------------------------------------------


def test_catalogue_is_empty_and_that_is_fine():
    """Zero SOPs is a supported state, not a broken install."""
    assert sops.catalogue(UNIT_ROOT) == []
    assert sops.validate(UNIT_ROOT) == []
    assert sops.resolve(UNIT_ROOT, "anything") is None


def _write_sop(root: Path, tag: str, description: str, kinds: str = "") -> None:
    d = root / "sops" / f"sop-{tag}"
    d.mkdir(parents=True)
    front = f"---\nname: sop-{tag}\ndescription: {description}\n"
    if kinds:
        front += f"kinds: {kinds}\n"
    (d / "SKILL.md").write_text(front + "---\n\n# procedure\n", encoding="utf-8")


def test_a_tag_resolves_to_its_procedure(tmp_path):
    _write_sop(tmp_path, "integration", "How to integrate a thing.", "execution")
    assert sops.resolve(tmp_path, "integration") is not None
    entry = sops.catalogue(tmp_path)[0]
    assert entry == {
        "tag": "integration",
        "description": "How to integrate a thing.",
        "kinds": ["execution"],
    }


def test_unmatched_tags_are_reported_not_rejected(tmp_path):
    """A misspelled tag means a procedure silently does not apply. It stays
    legal -- free-form labelling is useful -- but it is visible."""
    _write_sop(tmp_path, "integration", "d")
    matched, unmatched = sops.match(tmp_path, ["integration", "integraton", "afk"])
    assert matched == ["integration"]
    assert unmatched == ["integraton", "afk"]


def test_a_sop_without_a_description_is_broken(tmp_path):
    d = tmp_path / "sops" / "sop-bad"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("no frontmatter here\n", encoding="utf-8")
    assert sops.validate(tmp_path) == ["sop-bad (SKILL.md has no parseable description)"]


# -- session types ---------------------------------------------------------


def test_the_session_types_are_discovered():
    found = session_types.discover(UNIT_ROOT / "session_types")
    assert set(found) == {"research", "execution"}


def test_every_selectable_type_has_a_tool_grant():
    """A type with no grant stalls silently: every tool call sits behind a
    permission prompt nobody is there to answer."""
    for name, stype in session_types.discover(UNIT_ROOT / "session_types").items():
        if name not in records.SESSION_TYPE_FOR_KIND.values():
            continue
        assert stype.allowed_tools, name


def test_research_may_not_write_files():
    research = session_types.discover(UNIT_ROOT / "session_types")["research"]
    assert "Write" not in research.allowed_tools
    assert "Edit" not in research.allowed_tools


def test_a_directory_without_claude_md_is_not_a_session_type(tmp_path):
    (tmp_path / "notatype").mkdir()
    (tmp_path / "atype").mkdir()
    (tmp_path / "atype" / "CLAUDE.md").write_text("x", encoding="utf-8")
    assert set(session_types.discover(tmp_path)) == {"atype"}


# -- the runner ------------------------------------------------------------


def test_argv_always_asks_for_the_stream():
    argv = runner.build_argv(allowed_tools="Read")
    assert argv[:2] == ["claude", "-p"]
    # --verbose is not optional: the CLI refuses stream-json without it.
    assert argv[-3:] == ["--output-format", "stream-json", "--verbose"]
    assert "--allowedTools" in argv and "Read" in argv


def test_nothing_multi_line_ever_reaches_argv():
    """A newline in a command line is truncated by the npm batch shim on
    Windows -- silently, taking every flag after it too. Measured: the
    model saw only line one AND the output-format flags were lost, so the
    session both misunderstood its task and reported in plain text."""
    argv = runner.build_argv(allowed_tools="Read", model="m",
                             mcp_bridge_url="http://h/mcp")
    assert not any("\n" in part for part in argv), argv


def test_the_prompt_goes_on_stdin_not_argv():
    seen = {}
    multi_line = "line one\n\nline two"

    def fake(argv, cwd, stdin):
        seen.update(argv=argv, stdin=stdin)
        return runner.CompletedRun(0, "", "")

    runner.run_session(multi_line, cwd=None, runner=fake)
    assert seen["stdin"] == multi_line
    assert "line one" not in " ".join(seen["argv"])


def test_argv_carries_the_model():
    argv = runner.build_argv(model="m")
    assert argv[argv.index("--model") + 1] == "m"


def test_bridge_grant_is_added_only_with_a_bridge():
    plain = runner.build_argv(allowed_tools="Read")
    assert "--mcp-config" not in plain
    bridged = runner.build_argv(allowed_tools="Read", mcp_bridge_url="http://h/mcp")
    assert "mcp__mcp-bridge__*" in bridged[bridged.index("--allowedTools") + 1]


def test_parse_stream_folds_tool_calls_in_order():
    stream = "\n".join([
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Read"}]}}),
        "not json at all",
        json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Bash"},
            {"type": "tool_use", "name": "Read"}]}}),
        json.dumps({"type": "result", "result": "done", "total_cost_usd": 0.4,
                    "duration_ms": 1200, "is_error": False,
                    "modelUsage": {"claude-x": {}}}),
    ])
    parsed = runner.parse_stream(stream)
    assert parsed.tool_calls == ("Read", "Bash", "Read")
    assert parsed.text == "done"
    assert parsed.cost_usd == 0.4
    assert parsed.models_used == ("claude-x",)
    assert parsed.raw_stream == stream


def test_parse_stream_of_a_killed_process_degrades():
    """No final result line is missing data, not an error."""
    parsed = runner.parse_stream(json.dumps(
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}}
    ))
    assert parsed.tool_calls == ("Read",)
    assert parsed.cost_usd is None and parsed.text == ""


def test_the_claude_command_resolves_to_something_that_can_start():
    """On Windows the CLI is an npm shim whose real name is `claude.cmd`;
    CreateProcess cannot run the bare name, so a plain ["claude", ...]
    fails with "the system cannot find the file specified". Resolved
    rather than assumed."""
    import os
    import shutil
    resolved = runner.claude_command()
    assert resolved
    if shutil.which("claude"):
        assert os.path.exists(resolved[0]), resolved
    assert runner.claude_command({"PU_CLAUDE_CMD": "wsl -e claude"}) == (
        "wsl", "-e", "claude",
    )


def test_exit_code_comes_from_the_process_not_the_stream():
    result = runner.run_session(
        "x", cwd=None,
        runner=lambda argv, cwd, stdin: runner.CompletedRun(2, "", "boom"),
    )
    assert result.exit_code == 2 and result.ok is False


# -- repo setup ------------------------------------------------------------


def test_a_non_git_directory_is_refused(tmp_path):
    with pytest.raises(repo_setup.RepoError):
        repo_setup.check_repo(tmp_path)


def test_prepare_copies_skills_but_never_overwrites(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    stype = tmp_path / "execution"
    (stype / ".claude" / "skills" / "adversarial").mkdir(parents=True)
    (stype / ".claude" / "skills" / "adversarial" / "SKILL.md").write_text(
        "ours", encoding="utf-8")
    (stype / ".claude" / "skills" / "keep").mkdir(parents=True)
    (stype / ".claude" / "skills" / "keep" / "SKILL.md").write_text(
        "ours", encoding="utf-8")

    existing = repo / ".claude" / "skills" / "keep"
    existing.mkdir(parents=True)
    (existing / "SKILL.md").write_text("theirs", encoding="utf-8")

    report = repo_setup.prepare(repo, stype)
    assert report.copied == ("adversarial/SKILL.md",)
    assert report.skipped_existing == ("keep/SKILL.md",)
    # The repo's own version always wins. This unit is a guest.
    assert (existing / "SKILL.md").read_text(encoding="utf-8") == "theirs"


def test_the_skills_this_unit_actually_ships_reach_a_target_repo(tmp_path):
    """The other two tests here check the copy's semantics against synthetic
    files. This one checks what really ships: an execution session runs in
    the target repo, so a skill that is not copied there does not load at
    all, and the failure is silent -- the session simply builds without it.

    Its licence is asserted on too, because that copy is a redistribution
    and MIT asks for the notice to travel with it."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    stype = Path(__file__).resolve().parent.parent / "session_types" / "execution"

    report = repo_setup.prepare(repo, stype)

    assert "ponytail/SKILL.md" in report.copied
    assert "ponytail/LICENSE" in report.copied
    assert (repo / ".claude" / "skills" / "ponytail" / "SKILL.md").exists()

    # NOTICE.md sits outside `.claude/skills/` on purpose: it is this unit's
    # own reasoning, and a repo pu works in has no business knowing pu exists.
    assert not (repo / ".claude" / "NOTICE.md").exists()
    assert not (repo / ".claude" / "skills" / "NOTICE.md").exists()


def test_prepare_never_writes_a_settings_file(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    stype = tmp_path / "execution"
    stype.mkdir()
    report = repo_setup.prepare(repo, stype)
    assert report.settings_present is False
    assert not (repo / ".claude" / "settings.json").exists()


# -- the logs client -------------------------------------------------------


def test_logs_peer_is_found_by_capability_never_by_name(tmp_path):
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps({"units": [
        {"name": "cu", "base_url": "http://127.0.0.1:9002", "capabilities": []},
        {"name": "anything-at-all", "base_url": "http://127.0.0.1:9004",
         "capabilities": ["log_write", "log_query"]},
    ]}), encoding="utf-8")
    peer = logs_client.find_logs_peer(peers)
    assert peer["base_url"] == "http://127.0.0.1:9004"


def test_no_peers_file_is_a_normal_state(tmp_path):
    assert logs_client.find_logs_peer(tmp_path / "absent.json") is None
    assert logs_client.record_session_run(
        tmp_path / "absent.json", "pu", "ok", 1.0, 0.1) is False


def test_an_unreachable_logs_unit_never_raises(tmp_path):
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps({"units": [
        {"name": "x", "base_url": "http://127.0.0.1:1", "capabilities": ["log_write"]},
    ]}), encoding="utf-8")

    def explode(*a, **k):
        raise OSError("refused")

    assert logs_client.record_session_run(
        peers, "pu", "ok", 1.0, 0.1, opener=explode) is False


def test_the_entry_matches_the_logs_unit_contract(tmp_path):
    peers = tmp_path / "peers.json"
    peers.write_text(json.dumps({"units": [
        {"name": "x", "base_url": "http://h", "capabilities": ["log_write"]},
    ]}), encoding="utf-8")
    captured = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def opener(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return Resp()

    assert logs_client.record_session_run(
        peers, "pu", "resolved", 4.2, 0.31,
        extra={"session_type": "research"}, opener=opener) is True
    assert captured["url"] == "http://h/entries"
    assert captured["body"]["entry_type"] == "session_run"
    assert captured["body"]["source_unit"] == "pu"
    assert captured["body"]["payload"]["outcome"] == "resolved"
    assert captured["body"]["payload"]["duration_seconds"] == 4.2
    assert captured["body"]["payload"]["cost"] == 0.31


# -- notifying the owner ---------------------------------------------------


def _route_opener(payload, captured):
    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(payload).encode("utf-8")

    def opener(request, timeout=None):
        captured["url"] = request.full_url
        captured["body"] = json.loads(request.data.decode("utf-8"))
        return Resp()
    return opener


def test_the_owner_is_addressed_by_role_never_by_unit_name():
    """Which unit is the owner, and which thread within it, is resolved at
    the bridge from delivery_policy.json. A unit name here would make that
    unit un-swappable -- the same rule logs_client follows by capability."""
    captured = {}
    assert notify.notify_owner(
        "http://bridge:9005/", "a task needs you", source_unit="pu",
        opener=_route_opener({"delivered": True}, captured)) is True

    assert captured["url"] == "http://bridge:9005/route"
    assert captured["body"]["to"] == "owner"
    assert captured["body"]["from"] == "pu"
    assert captured["body"]["tool"] == notify.DEFAULT_TOOL
    assert captured["body"]["args"]["text"] == "a task needs you"
    # No unit name anywhere in what we send.
    assert "cu" not in json.dumps(captured["body"])


def test_no_bridge_configured_is_a_normal_state():
    """The ordinary condition before registration: nobody is told, and
    nothing fails."""
    assert notify.bridge_url({}) is None
    assert notify.notify_owner(
        None, "nobody hears this", source_unit="pu",
        opener=lambda *a, **k: pytest.fail("must not call without a bridge"),
    ) is False


def test_an_undeliverable_notification_is_false_not_an_exception():
    """`delivered: false` is a documented answer from /route -- an
    unconfigured owner is valid, a system can genuinely have no owner. So
    is an unreachable bridge. Neither may reach the caller as an error."""
    captured = {}
    assert notify.notify_owner(
        "http://bridge:9005", "x", source_unit="pu",
        opener=_route_opener({"delivered": False, "reason": "no owner configured"},
                             captured)) is False

    def explode(*a, **k):
        raise OSError("refused")

    assert notify.notify_owner(
        "http://bridge:9005", "x", source_unit="pu", opener=explode) is False


def test_the_notify_tool_is_configurable_because_pu_cannot_know_it():
    """/route requires a tool name, and the unit behind `owner` is the
    deployment's choice. Config, for the same reason PU_TASK_CMD is."""
    assert notify.notify_tool({}) == notify.DEFAULT_TOOL
    assert notify.notify_tool({"PU_NOTIFY_TOOL": "post_to_thread"}) == "post_to_thread"


def test_blocking_a_task_tells_a_person(store, body_store, tmp_path):
    """Blocking *means* "this needs a person". Saying so only on the task
    makes that true and unheard."""
    store.add("cannot be resolved", tags=["afk"], kind="research")
    sent = []

    def fake_notify(url, text, source_unit, **kw):
        # The daily placement audit reports these bare test tasks as
        # mapless, correctly; this test is about failure notices.
        if not text.startswith("pu's daily audit"):
            sent.append((url, text))
        return True

    original = pipeline.notify.notify_owner
    pipeline.notify.notify_owner = fake_notify
    try:
        for _ in range(pipeline.MAX_FAILURES):
            result = pipeline.tick(
                store, body_store, _session_store(tmp_path), UNIT_ROOT,
                tmp_path / "peers.json", tmp_path / "cost_policy.json",
                session_runner=lambda **k: runner.SessionResult(1, text=""),
                tracker_path=tmp_path / "tracker.json",
                mcp_bridge_url="http://bridge:9005",
            )
    finally:
        pipeline.notify.notify_owner = original

    assert result.outcome == "failed_twice"
    # Every failure is told, and the last one says a person is needed.
    assert len(sent) == pipeline.MAX_FAILURES
    assert all(url == "http://bridge:9005" for url, _ in sent)
    assert "will be retried once" in sent[0][1]
    assert "needs a person" in sent[-1][1]
    assert "cannot be resolved" in sent[-1][1]


def _tick_with(store, body_store, tmp_path, text, sent):
    original = pipeline.notify.notify_owner
    pipeline.notify.notify_owner = lambda url, t, source_unit, **kw: (
        t.startswith("pu's daily audit") or sent.append(t)) or True
    try:
        return pipeline.tick(
            store, body_store, _session_store(tmp_path), UNIT_ROOT,
            tmp_path / "peers.json", tmp_path / "cost_policy.json",
            session_runner=lambda **k: runner.SessionResult(
                0, text=text, is_error=False),
            tracker_path=tmp_path / "tracker.json",
        )
    finally:
        pipeline.notify.notify_owner = original


REPORT = ("OUTCOME: {outcome}\nGOAL: g\nACTIONS: a\nREASONING: r\n"
          "EVIDENCE: e\nNEEDS HUMAN: {needs}\n\nbody")


def test_an_agent_failure_is_retried_with_its_report_in_hand(
        store, body_store, tmp_path):
    uuid = store.add("try it", tags=["afk"], kind="research")
    sent = []
    first = _tick_with(store, body_store, tmp_path,
                       REPORT.format(outcome="failed", needs="none"), sent)
    assert first.outcome == "failed"
    task = store.get(uuid)
    assert task.status == "pending" and task.runnable, "left for one retry"
    # The report is an annotation, and annotations go into the next prompt.
    prompt = pipeline.build_prompt(task, None, UNIT_ROOT)
    assert "the agent reported failure" in prompt
    assert len(sent) == 1


def test_needs_human_keeps_the_answer_and_hands_the_task_over(
        store, body_store, tmp_path):
    uuid = store.add("decide it", tags=["afk"], kind="research")
    sent = []
    result = _tick_with(store, body_store, tmp_path,
                        REPORT.format(outcome="done",
                                      needs="approve the spend"), sent)
    assert result.outcome == "needs_human"
    task = store.get(uuid)
    assert task.status == "pending" and task.afk is False
    assert any("approve the spend" in a for a in task.annotations)
    assert "approve the spend" in sent[0]
    # Handed over means no session holds it any more. Live 2026-11-03: the
    # claim was kept, so a day later each handed-over run was reported a
    # second time, as a stale run claim.
    assert not task.active


def test_a_clean_report_resolves_without_telling_anyone(
        store, body_store, tmp_path):
    uuid = store.add("easy", tags=["afk"], kind="research")
    sent = []
    result = _tick_with(store, body_store, tmp_path,
                        REPORT.format(outcome="done", needs="none"), sent)
    assert result.outcome == "resolved"
    assert store.get(uuid).status == "completed"
    assert sent == []


# -- session artifacts and aggregates --------------------------------------


def test_run_artifacts_keep_the_raw_stream(tmp_path):
    store = sessions.SessionStore(tmp_path)
    result = runner.SessionResult(
        exit_code=0, text="done", cost_usd=0.5, duration_ms=1000,
        tool_calls=("Read",), raw_stream='{"type":"result"}')
    run_dir = store.record("11111111-2222-3333-4444-555555555555",
                           "research", "the prompt", result, "resolved")
    assert (run_dir / "prompt.txt").read_text(encoding="utf-8") == "the prompt"
    assert (run_dir / "stream.jsonl").read_text(encoding="utf-8") == '{"type":"result"}'
    assert json.loads((run_dir / "result.json").read_text(encoding="utf-8"))["outcome"] == "resolved"


def test_aggregates_are_numbers_not_verdicts(tmp_path):
    store = sessions.SessionStore(tmp_path)
    uuid = "11111111-2222-3333-4444-555555555555"
    store.record(uuid, "research", "p",
                 runner.SessionResult(0, cost_usd=1.0, duration_ms=1000), "resolved")
    store.record(uuid, "research", "p",
                 runner.SessionResult(1, cost_usd=0.5, duration_ms=3000), "failed")
    agg = store.aggregates()
    assert agg["runs"] == 2
    assert agg["cost_usd_total"] == 1.5
    assert agg["by_session_type"]["research"]["failures"] == 1
    assert agg["by_session_type"]["research"]["avg_duration_ms"] == 2000
    assert agg["by_outcome"] == {"resolved": 1, "failed": 1}


def test_empty_history_aggregates_to_zero(tmp_path):
    assert sessions.SessionStore(tmp_path / "nope").aggregates()["runs"] == 0


# -- the tick --------------------------------------------------------------


def _session_store(tmp_path):
    return sessions.SessionStore(tmp_path / "sessions")


def test_tick_with_nothing_runnable(store, body_store, tmp_path):
    result = pipeline.tick(
        store, body_store, _session_store(tmp_path), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost_policy.json",
        session_runner=lambda **k: pytest.fail("must not run a session"),
    )
    assert result.ran is False and result.reason == "nothing runnable"


def test_the_cost_gate_runs_before_selection(store, body_store, tmp_path):
    """A gate that runs after selection can be routed around by whatever
    selected differently."""
    store.add("work", tags=["afk"], kind="research")
    session_store = _session_store(tmp_path)
    session_store.record("11111111-2222-3333-4444-555555555555", "research", "p",
                         runner.SessionResult(0, cost_usd=9.0), "resolved")
    policy = tmp_path / "cost_policy.json"
    policy.write_text(json.dumps({"daily_cost_cap_usd": 1.0}), encoding="utf-8")

    result = pipeline.tick(
        store, body_store, session_store, UNIT_ROOT,
        tmp_path / "peers.json", policy,
        session_runner=lambda **k: pytest.fail("gate must block before selection"),
    )
    assert result.ran is False and "daily cost cap" in result.reason


def test_an_absent_cost_policy_enforces_nothing(tmp_path):
    assert pipeline.read_cost_policy(tmp_path / "absent.json") == {}
    assert pipeline.check_cost_gate({}, _session_store(tmp_path), "2026-09-08") is None


def test_a_research_tick_claims_runs_and_resolves(store, body_store, tmp_path):
    uuid = store.add("what does it cost", tags=["afk"], kind="research")
    seen = {}

    def fake_session(prompt, cwd, allowed_tools, model, mcp_bridge_url, **_):
        seen.update(prompt=prompt, cwd=cwd, allowed_tools=allowed_tools,
                    mcp_bridge_url=mcp_bridge_url)
        # The claim must already be in place before any work happens.
        assert store.get(uuid).active is True
        return runner.SessionResult(
            0, text=REPORT.format(outcome="done", needs="none")
            + "\nIt costs nothing.",
            cost_usd=0.2, duration_ms=1000, is_error=False)

    result = pipeline.tick(
        store, body_store, _session_store(tmp_path), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost_policy.json",
        session_runner=fake_session, mcp_bridge_url="http://bridge:9005",
    )
    assert result.ran and result.outcome == "resolved"
    assert seen["cwd"].name == "research"
    assert "what does it cost" in seen["prompt"]
    # A committed type is system work, and the session is told so.
    assert "- agent role: `system`" in seen["prompt"]
    [run] = _session_store(tmp_path).runs(agent_role="system")
    assert run["task_uuid"] == uuid
    assert _session_store(tmp_path).runs(agent_role="finance") == []

    done = store.get(uuid)
    assert done.status == "completed"
    assert any(a.endswith("It costs nothing.") for a in done.annotations)


def test_a_failed_session_releases_the_claim(store, body_store, tmp_path):
    """A task must never be left claimed forever by a session that died."""
    uuid = store.add("work", tags=["afk"], kind="research")
    result = pipeline.tick(
        store, body_store, _session_store(tmp_path), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost_policy.json",
        session_runner=lambda **k: runner.SessionResult(1, text=""),
    )
    assert result.outcome == "failed"
    task = store.get(uuid)
    assert task.active is False and task.status == "pending"


def test_a_launch_failure_releases_the_claim(store, body_store, tmp_path):
    uuid = store.add("work", tags=["afk"], kind="research")

    def explode(**k):
        raise FileNotFoundError("claude not installed")

    result = pipeline.tick(
        store, body_store, _session_store(tmp_path), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost_policy.json",
        session_runner=explode,
    )
    assert result.outcome == "launch_failed"
    assert store.get(uuid).active is False


def test_an_execution_task_without_a_repo_is_skipped_with_a_reason(
    store, body_store, tmp_path
):
    uuid = store.add("build it", tags=["afk"], kind="execution")
    result = pipeline.tick(
        store, body_store, _session_store(tmp_path), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost_policy.json",
        session_runner=lambda **k: pytest.fail("must not run without a repo"),
    )
    assert result.ran is False
    task = store.get(uuid)
    assert any("needs a `repo`" in a for a in task.annotations)
    # Handed over at once with the real reason -- not skipped every tick
    # until the repeat breaker blocks it as "not resolving" (live, 10-25).
    assert task.afk is False and "needs_human" in task.tags
    assert not any("selected" in a for a in task.annotations)


def test_an_execution_tick_runs_in_the_repo_with_injected_instructions(
    store, body_store, tmp_path
):
    repo = tmp_path / "target"
    (repo / ".git").mkdir(parents=True)
    store.add("build it", tags=["afk"], kind="execution", repo=str(repo))
    seen = {}

    def fake_session(prompt, cwd, allowed_tools, model, mcp_bridge_url, **_):
        seen.update(cwd=cwd, prompt=prompt, allowed_tools=allowed_tools,
                    mcp_bridge_url=mcp_bridge_url)
        return runner.SessionResult(0, text="changed one file", is_error=False)

    result = pipeline.tick(
        store, body_store, _session_store(tmp_path), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost_policy.json",
        session_runner=fake_session, mcp_bridge_url="http://bridge:9005",
    )
    assert result.ran
    # cwd is the repo, so its own CLAUDE.md and hooks apply...
    assert seen["cwd"] == repo
    # ...which is exactly why ours is folded into the prompt instead.
    assert "Execution session" in seen["prompt"]
    assert "Write" in seen["allowed_tools"]


def test_the_prompt_names_mandatory_procedures(store, body_store, tmp_path):
    """A tag that resolves to an SOP must reach the session as binding."""
    task = records.Task(
        uuid="11111111-2222-3333-4444-555555555555",
        description="do it", status="pending", kind="execution",
        tags=("afk", "integration"),
    )
    _write_sop(tmp_path, "integration", "How to integrate.")
    prompt = pipeline.build_prompt(task, "the detail", tmp_path)
    assert "Mandatory procedures" in prompt
    assert "--tag integration" in prompt
    # the afk marker is not a procedure and must not be presented as one
    assert "--tag afk" not in prompt


def test_the_prompt_names_an_interpreter_the_grant_actually_allows():
    """`python3` does not exist on Windows and `python` often does not on
    Linux. A session told to run one it has no permission for hits a
    permission prompt with nobody there to answer it."""
    task = records.Task(
        uuid="11111111-2222-3333-4444-555555555555",
        description="do it", status="pending", kind="execution",
        tags=("afk", "integration"),
    )
    import tempfile
    root = Path(tempfile.mkdtemp())
    _write_sop(root, "integration", "How to integrate.")
    prompt = pipeline.build_prompt(task, None, root)
    grant = session_types.ALLOWED_TOOLS["execution"]
    assert session_types.LOOKUP_COMMAND in prompt
    assert f"Bash({session_types.LOOKUP_COMMAND}:*)" in grant


def test_tokens_are_read_from_the_result_line():
    line = json.dumps({"type": "result", "result": "ok", "usage": {
        "input_tokens": 4, "output_tokens": 672,
        "cache_creation_input_tokens": 26091, "cache_read_input_tokens": 56596,
        "output_tokens_details": {"thinking_tokens": 183}}})
    assert runner.parse_stream(line).tokens == {
        "input_tokens": 4, "output_tokens": 672,
        "cache_creation_input_tokens": 26091, "cache_read_input_tokens": 56596,
        "thinking_tokens": 183}


# -- pushes say who they are from, verbatim (ticket c47a8ac9) --------------


def test_a_push_through_cu_is_verbatim_and_names_its_role(monkeypatch):
    """cu's push_notification composes through an agent turn unless told
    verbatim, which paraphrased pu's notices (and could drop a task uuid).
    A notice about a session type's run goes through that role's bot."""
    monkeypatch.setenv("PU_NOTIFY_TOOL", "push_notification")
    monkeypatch.setenv("PU_NOTIFY_ARG", "content")
    captured = {}
    assert notify.notify_owner(
        "http://bridge", "task abc needs you", source_unit="pu",
        agent_role="manager",
        opener=_route_opener({"delivered": True}, captured)) is True
    args = captured["body"]["args"]
    assert args == {"content": "task abc needs you", "verbatim": True,
                    "source": "pu", "agent_role": "manager"}
    assert "thread_id" not in args
    notify.notify_owner("http://bridge", "x", source_unit="pu",
                        opener=_route_opener({"delivered": True}, captured))
    assert "agent_role" not in captured["body"]["args"]


def test_an_unknown_agent_role_falls_back_to_system(monkeypatch):
    monkeypatch.setenv("PU_NOTIFY_TOOL", "push_notification")
    monkeypatch.setenv("PU_NOTIFY_ARG", "content")
    sent = []

    class Resp:
        def __init__(self, payload): self.payload = payload
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return json.dumps(self.payload).encode("utf-8")

    def opener(request, timeout=None):
        body = json.loads(request.data.decode("utf-8"))
        sent.append(body["args"])
        if "agent_role" in body["args"]:
            return Resp({"delivered": False, "error": "400", "code": "unknown_agent_role"})
        return Resp({"delivered": True})

    assert notify.notify_owner("http://bridge", "x", source_unit="pu",
                               agent_role="ghost", opener=opener) is True
    assert [("agent_role" in a) for a in sent] == [True, False]
