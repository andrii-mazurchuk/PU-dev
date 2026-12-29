"""Drain before a deploy (UNIT_STANDARDS.md, ticket f8b57a50): while it
holds no session starts, running ones are untouched, it expires on its own,
and it lives only in memory."""

from __future__ import annotations

import importlib

import pytest

from pu import control, pipeline, runner
from test_network_hold import tick

DONE = runner.SessionResult(0, text="OUTCOME: done\nNEEDS HUMAN: none")


@pytest.fixture(autouse=True)
def _undrain():
    yield
    control.set_drain(False)


def test_drain_stops_launches_and_undrain_resumes(store, body_store, tmp_path, monkeypatch):
    uuid = store.add("look it up", tags=["afk"], kind="research")
    control.set_drain(True, by="deploy", ttl_s=60)
    out, calls = tick(store, body_store, tmp_path, DONE, monkeypatch)
    assert calls == [] and "draining" in out.reason
    assert store.get(uuid).status == "pending"  # the queue stays
    control.set_drain(False)
    out, calls = tick(store, body_store, tmp_path, DONE, monkeypatch)
    assert len(calls) == 1


def test_drain_expires_after_ttl(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(control.time, "monotonic", lambda: now[0])
    control.set_drain(True, ttl_s=10)
    assert control.draining()
    now[0] += 11
    assert control.draining() is None


def test_drain_is_not_persisted(tmp_path):
    control.set_drain(True, ttl_s=60)
    assert not any(tmp_path.iterdir())  # nothing written anywhere it could survive
    importlib.reload(control)  # a fresh process
    assert control.draining() is None
