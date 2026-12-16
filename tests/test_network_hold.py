"""When the API is unreachable, a run is held rather than spending its two
attempts on a dead network (ticket dc392e86): it is not counted, starts stop
until a cheap probe gets through, and a held task does not expire meanwhile."""

from __future__ import annotations

from pathlib import Path

from pu import control, pipeline, runner, sessions

UNIT_ROOT = Path(__file__).resolve().parent.parent
OFFLINE = runner.SessionResult(
    1, text="API Error: Can't reach the API server - check your internet or DNS (EAI_AGAIN)")


def tick(store, body_store, tmp_path, result, monkeypatch, probe=False):
    calls = []
    monkeypatch.setattr(pipeline.notify, "notify_owner", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "network_ok", lambda: probe)
    out = pipeline.tick(
        store, body_store, sessions.SessionStore(tmp_path / "s"), UNIT_ROOT,
        tmp_path / "peers.json", tmp_path / "cost.json",
        session_runner=lambda **k: calls.append(k) or result,
        tracker_path=tmp_path / "tracker.json")
    return out, calls


def test_an_offline_run_is_held_not_counted(store, body_store, tmp_path, monkeypatch):
    uuid = store.add("look it up", tags=["afk"], kind="research",
                     expires="2099-01-01T00:00:00+00:00")
    tick(store, body_store, tmp_path, OFFLINE, monkeypatch)
    task = store.get(uuid)
    assert task.status == "pending" and not task.active
    assert pipeline._failures(store, uuid) == 0
    assert not task.expires
    assert control.network_down(tmp_path)


def test_nothing_starts_until_the_probe_gets_through(store, body_store, tmp_path, monkeypatch):
    store.add("look it up", tags=["afk"], kind="research")
    control.set_network_down(tmp_path, "EAI_AGAIN")
    out, calls = tick(store, body_store, tmp_path, OFFLINE, monkeypatch, probe=False)
    assert calls == [] and "network" in out.reason
    out, calls = tick(store, body_store, tmp_path,
                      runner.SessionResult(0, text="OUTCOME: done\nNEEDS HUMAN: none"),
                      monkeypatch, probe=True)
    assert len(calls) == 1 and not control.network_down(tmp_path)


def test_an_ordinary_failure_is_still_counted(store, body_store, tmp_path, monkeypatch):
    uuid = store.add("look it up", tags=["afk"], kind="research")
    tick(store, body_store, tmp_path, runner.SessionResult(1, text="boom"), monkeypatch)
    assert pipeline._failures(store, uuid) == 1
    assert not control.network_down(tmp_path)
