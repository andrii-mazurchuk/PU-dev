"""The account-usage ceilings, pu side.

Standard: holonic-node/docs/UNIT_STANDARDS.md, "Account-usage ceilings".
Most of these pin the two rules that read like bugs and are the opposite
-- absence allows, staleness allows -- because both are what stop the
gate latching shut, and both are exactly what a later "tightening" would
remove.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pu import usage_gate

LIVE_EVENT = {
    "type": "rate_limit_event",
    "rate_limit_info": {
        "status": "allowed",
        "unifiedWindows": {
            "five_hour": {"utilization": 0.02, "resetsAt": 1788985800},
            "seven_day": {"utilization": 0.22, "resetsAt": 1789185600},
        },
    },
}
CEILINGS = {"five_hour": 0.70, "seven_day": 0.80}
FUTURE = 9_999_999_999


def test_parses_a_real_event():
    assert usage_gate.parse_rate_limit_event(LIVE_EVENT) == {
        "five_hour": {"utilization": 0.02, "resets_at": 1788985800},
        "seven_day": {"utilization": 0.22, "resets_at": 1789185600},
    }


def test_an_unfamiliar_payload_contributes_nothing_rather_than_raising():
    """Parsed while handling a session that already succeeded."""
    assert usage_gate.parse_rate_limit_event({"rate_limit_info": {}}) == {}


def test_under_both_ceilings_proceeds():
    windows = {"five_hour": {"utilization": 0.02, "resets_at": FUTURE},
               "seven_day": {"utilization": 0.22, "resets_at": FUTURE}}
    assert usage_gate.check_usage_gate(windows, CEILINGS, now=0) is None


@pytest.mark.parametrize("window,value", [("five_hour", 0.71), ("seven_day", 0.81)])
def test_either_window_alone_blocks(window, value):
    """Two separate limits, not an average."""
    windows = {window: {"utilization": value, "resets_at": FUTURE}}
    reason = usage_gate.check_usage_gate(windows, CEILINGS, now=0)
    assert reason and window in reason


def test_no_reading_allows():
    """A node that has never run a session knows nothing. Blocking on
    absence would mean it could never run the first one."""
    assert usage_gate.check_usage_gate({}, CEILINGS, now=0) is None


def test_a_reading_past_its_reset_allows():
    """A blocked node runs no sessions, so nothing refreshes the reading.
    Without expiry it would stay blocked permanently."""
    windows = {"five_hour": {"utilization": 0.99, "resets_at": 1000}}
    assert usage_gate.check_usage_gate(windows, CEILINGS, now=1001) is None
    assert usage_gate.check_usage_gate(windows, CEILINGS, now=999) is not None


def test_ceilings_come_from_the_injected_environment():
    assert usage_gate.ceilings_from_env(
        {"HOLONIC_CONTEXT_CEILING_FIVE_HOUR": "0.5",
         "HOLONIC_CONTEXT_CEILING_SEVEN_DAY": "0.6"}
    ) == {"five_hour": 0.5, "seven_day": 0.6}


def test_a_missing_or_unparseable_ceiling_falls_back_to_the_default():
    """Never to "no limit": a typo must not remove the ceiling."""
    assert usage_gate.ceilings_from_env({}) == usage_gate.DEFAULT_CEILINGS
    assert usage_gate.ceilings_from_env(
        {"HOLONIC_CONTEXT_CEILING_FIVE_HOUR": "soon"}
    ) == usage_gate.DEFAULT_CEILINGS


def test_reading_a_missing_usage_file_is_not_an_error(tmp_path: Path):
    assert usage_gate.read_usage(tmp_path / "absent.json") == {}


def test_reads_what_the_gateway_wrote(tmp_path: Path):
    path = tmp_path / "usage.json"
    windows = usage_gate.parse_rate_limit_event(LIVE_EVENT)
    path.write_text(json.dumps({"windows": windows}), encoding="utf-8")
    assert usage_gate.read_usage(path) == windows


# --- notify once, not every tick ---------------------------------------


def test_blocked_state_round_trips(tmp_path: Path):
    path = tmp_path / "state" / "usage_gate.json"
    usage_gate.save_blocked_state(path, "five_hour usage at 71%")
    assert usage_gate.load_blocked_state(path) == "five_hour usage at 71%"
    usage_gate.save_blocked_state(path, None)
    assert usage_gate.load_blocked_state(path) is None


def test_missing_state_reads_as_not_blocked(tmp_path: Path):
    """At worst one extra notification, never silence."""
    assert usage_gate.load_blocked_state(tmp_path / "absent.json") is None


# --- reporting back -----------------------------------------------------


def test_reporting_with_no_bridge_or_no_windows_is_a_no_op():
    assert usage_gate.report_usage(None, {"five_hour": {"utilization": 0.1}}) is False
    assert usage_gate.report_usage("http://127.0.0.1:9005", {}) is False


def test_an_unreachable_bridge_does_not_raise():
    """The session that produced this reading already succeeded."""
    assert usage_gate.report_usage(
        "http://127.0.0.1:1", {"five_hour": {"utilization": 0.1}}, timeout=0.2
    ) is False


# --- the notification's argument name -----------------------------------


def test_the_notify_argument_name_is_configurable():
    """The tool name and its argument are one contract, and only the tool
    name used to be configurable. Getting the tool right and the argument
    wrong is the worse failure: /route answers delivered:true, the
    receiving unit reads the key it expects, finds nothing, and queues an
    empty message. Measured live against cu, whose push_notification
    takes `content` while this defaulted to `text`."""
    from pu import notify

    assert notify.notify_arg({"PU_NOTIFY_ARG": "content"}) == "content"
    assert notify.notify_arg({}) == notify.DEFAULT_ARG


def test_the_message_travels_under_the_configured_argument():
    from pu import notify

    captured = {}

    class _Response:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"delivered": true}'

    def opener(request, timeout=None):
        captured["body"] = json.loads(request.data.decode())
        return _Response()

    assert notify.notify_owner(
        "http://bridge", "sessions paused", source_unit="pu",
        tool="push_notification", arg="content", opener=opener,
    ) is True
    assert captured["body"]["args"] == {"content": "sessions paused",
                                        "verbatim": True, "source": "pu"}
    assert captured["body"]["tool"] == "push_notification"


# -- at most one notice per window cycle (ticket a40c0ba8) -----------------
#
# Measured 2026-11-28: pu's usage notices were ~50 of Lain's ~80 weekly
# pushes. Each reason carried the live percentage, so every point of change
# re-notified, and flapping across a ceiling paused and resumed on repeat.


def _gate_tick(tmp_path, monkeypatch, utilization, resets_at):
    from pu import pipeline
    sent = []
    monkeypatch.setattr(pipeline.notify, "notify_owner",
                        lambda url, text, **k: sent.append(text) or True)
    windows = {"five_hour": {"utilization": utilization, "resets_at": resets_at}}
    pipeline.usage_notice(tmp_path, None, windows, {"five_hour": 0.70})
    return sent


def test_one_pause_and_one_resume_per_window_cycle(tmp_path, monkeypatch):
    later = 4_000_000_000
    sent = []
    for u in (0.71, 0.72, 0.69, 0.71, 0.73, 0.68):
        sent += _gate_tick(tmp_path, monkeypatch, u, later)
    assert [("paused" in m.lower(), "resumed" in m.lower()) for m in sent] == \
        [(True, False), (False, True)]


def test_a_new_window_cycle_may_notify_again(tmp_path, monkeypatch):
    assert _gate_tick(tmp_path, monkeypatch, 0.71, 4_000_000_000)
    assert _gate_tick(tmp_path, monkeypatch, 0.71, 4_000_018_000)


def test_running_low_is_one_message_per_window_and_recovery_is_silent(
        tmp_path, monkeypatch):
    from pu import pipeline, sessions
    monkeypatch.setenv("PU_MAX_CONCURRENT", "3")
    sent = []
    monkeypatch.setattr(pipeline.notify, "notify_owner",
                        lambda url, text, **k: sent.append(text) or True)
    store = sessions.SessionStore(tmp_path / "s")
    for u in (0.62, 0.63, 0.64, 0.30, 0.62, 0.65):
        pipeline._ceiling({}, store, "2026-12-21", tmp_path, None,
                          {"five_hour": {"utilization": u, "resets_at": 4_000_000_000}},
                          {"five_hour": 0.70})
    assert len(sent) == 1 and "running low" in sent[0]
