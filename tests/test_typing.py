"""The "typing…" indicator: shown while a session that read the owner's message is busy."""
from __future__ import annotations

import json

from claude_tg.typing_indicator import IDLE_GRACE, MAX_WATCH, TypingIndicator, session_status


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


def make(statuses):
    sent = []
    clock = Clock()
    ti = TypingIndicator(lambda: sent.append(clock.t), status=lambda k: statuses.get(k), now=clock)
    return ti, sent, clock


def test_shows_typing_while_busy_and_stops_when_idle():
    st = {"claude:1:1": "busy"}
    ti, sent, clock = make(st)
    ti.watch("claude:1:1", "my-app")
    assert ti.tick() and sent == [0.0]
    clock.t = 4
    ti.tick()
    st["claude:1:1"] = "idle"
    clock.t = 8
    assert ti.tick()  # just gone idle: within the grace period
    clock.t = 4 + IDLE_GRACE + 1
    assert not ti.tick()
    assert sent == [0.0, 4.0]


def test_waits_for_a_session_that_hasnt_got_busy_yet():
    st = {"claude:1:1": "idle"}
    ti, sent, clock = make(st)
    ti.watch("claude:1:1", "my-app")
    assert ti.tick() and sent == []
    clock.t = 5
    st["claude:1:1"] = "busy"
    ti.tick()
    assert sent == [5.0]


def test_stops_when_the_session_sends_its_answer():
    ti, sent, clock = make({"claude:1:1": "busy"})
    ti.watch("claude:1:1", "my-app")
    ti.stop("my-app")
    assert not ti.tick() and sent == []


def test_gives_up_after_the_time_limit():
    ti, sent, clock = make({"claude:1:1": "busy"})
    ti.watch("claude:1:1", "my-app")
    clock.t = MAX_WATCH + 1
    assert not ti.tick()


def test_unknown_status_shows_nothing_and_ends():
    ti, sent, clock = make({})
    ti.watch("claude:1:1", "my-app")
    clock.t = IDLE_GRACE + 1
    assert not ti.tick() and sent == []


def test_one_typing_per_tick_for_several_busy_sessions():
    ti, sent, clock = make({"claude:1:1": "busy", "claude:2:2": "busy"})
    ti.watch("claude:1:1", "a")
    ti.watch("claude:2:2", "b")
    ti.tick()
    assert sent == [0.0] and ti.watching() == ["a", "b"]


def test_not_for_commands_run_outside_claude():
    ti, sent, clock = make({})
    ti.watch("sid:123", "my-app")
    assert ti.watching() == []


def test_a_failing_send_is_ignored():
    def boom():
        raise RuntimeError("network")
    ti = TypingIndicator(boom, status=lambda k: "busy", now=lambda: 0.0)
    ti.watch("claude:1:1", "x")
    assert ti.tick()


def test_session_status_reads_claudes_file(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "11.json").write_text(json.dumps({"status": "busy"}))
    (tmp_path / "sessions" / "12.json").write_text("garbage")
    assert session_status("claude:11:5") == "busy"
    assert session_status("claude:12:5") is None
    assert session_status("claude:13:5") is None
    assert session_status("sid:11") is None
