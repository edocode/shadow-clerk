"""カレンダーの予定と、いま開いている会議の結び付き（本物の Recorder と GCalMonitor をつないで見る）

実行: uv run pytest tests/test_gcal_session_owner.py
"""
from __future__ import annotations

import datetime
import json
import os
import tempfile
import threading
from pathlib import Path

os.environ.setdefault("SHADOW_CLERK_DATA_DIR", tempfile.mkdtemp(prefix="shadow-clerk-owner-"))

import pytest  # noqa: E402

import shadow_clerk._daemon_recorder_command as rc  # noqa: E402
from shadow_clerk import gcal_monitor as gm  # noqa: E402
from shadow_clerk._daemon_recorder import Recorder  # noqa: E402
from shadow_clerk.domain import meeting_start_marker  # noqa: E402
from shadow_clerk.domain.meeting_switch import QuietRule  # noqa: E402


def _event(eid: str, start: float, end: float, summary: str = "週次定例") -> dict:
    now = datetime.datetime.utcnow()

    def at(minutes: float) -> dict:
        return {"dateTime": (now + datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {"id": eid, "summary": summary, "start": at(start), "end": at(end)}


class _Env:
    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        session = str(tmp / "session")
        monkeypatch.setattr(rc, "SESSION_FILE", session)
        monkeypatch.setattr(gm, "SESSION_FILE", session)
        monkeypatch.setattr(gm, "PROCESSED_FILE", str(tmp / "processed.json"))
        monkeypatch.setattr(gm, "load_config", dict)
        monkeypatch.setattr(gm, "_fetch_events", lambda *a, **k: self.events)
        self.events: list[dict] = []
        r = self.rec = Recorder.__new__(Recorder)
        r.transcript_lock = threading.Lock()
        r.output_switch_offset = {}
        r._explicit_output = False
        r._get_default_output = lambda: str(tmp / "daily.txt")  # type: ignore[method-assign]
        r._transcript_path = lambda name: str(tmp / name)  # type: ignore[method-assign]
        r.current_session = None
        r.output_path = str(tmp / "daily.txt")
        r._maybe_start_analysis = lambda path: False  # type: ignore[method-assign]
        r._spawn_finish = lambda path: None  # type: ignore[method-assign]
        self.mon = r.gcal_monitor = gm.GCalMonitor({}, recorder=r)

    def poll(self, *events: dict) -> None:
        self.events = list(events)
        self.mon._poll(None, "primary", 1)

    @property
    def meeting(self) -> str | None:
        """いま開いている会議の名前。会議中でなければ None"""
        s = self.rec.current_session
        return None if s is None else (s.transcript_name.meeting_name or "")

    def age(self) -> None:
        """開いている会議を 1 時間前に始まったことにする"""
        with open(self.rec.output_path, "w", encoding="utf-8") as f:
            f.write(meeting_start_marker(datetime.datetime.now() - datetime.timedelta(hours=1)))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Env:
    return _Env(tmp_path, monkeypatch)


def test_two_events_starting_together_do_not_close_the_first(env: _Env) -> None:
    env.poll(_event("a", 0.3, 30, "A"), _event("b", 0.3, 30, "B"))  # 開始の少し前に起きて始める
    assert env.meeting == "A" and env.mon.pending_switch() is not None
    env.age()
    env.poll(*env.events)
    assert env.meeting == "B"  # 始まってしばらく静かなら、これまでどおり切り替える


def test_manual_meeting_is_not_ended_by_an_earlier_event(env: _Env) -> None:
    env.poll(_event("a", -30, 1, "A"))
    env.rec._execute_command("end_meeting")
    assert env.mon._processed["a"] == "ended"
    env.rec._execute_command("start_meeting 雑談")
    env.age()
    env.poll(_event("a", -40, -5, "A"))
    assert env.meeting == "雑談"
    env.poll()
    assert env.meeting == "雑談"


def test_manual_switch_releases_the_event(env: _Env) -> None:
    env.poll(_event("a", -30, 1, "A"))
    env.rec._execute_command("switch_meeting 雑談")
    env.age()
    env.poll(_event("a", -40, -5, "A"))
    assert env.meeting == "雑談"


def test_manual_start_with_the_events_name_is_still_ended_by_it(env: _Env) -> None:
    env.poll(_event("a", -5, 10, "A"))
    env.rec._execute_command("end_meeting")
    env.rec._execute_command("start_meeting A")
    assert env.mon._processed["a"] == "started"
    env.age()
    env.poll(_event("a", -40, -5, "A"))
    assert env.meeting is None


def test_vanished_event_waits_until_the_talk_stops(env: _Env) -> None:
    env.poll(_event("a", -5, 10, "A"))
    env.age()
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(env.rec.output_path, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] [相手] {'あ' * 100}\n")
    env.poll()
    assert env.meeting == "A"
    env.age()
    env.poll()
    assert env.meeting is None


def test_back_to_back_events_with_the_same_name_are_separate(env: _Env) -> None:
    a, b = _event("a", -60, 0.3), _event("b", 0.3, 60)
    b["start"] = a["end"]
    env.poll(a)
    first = env.rec.output_path
    env.age()
    env.poll(a, b)
    assert env.mon._processed == {"a": "ended", "b": "started"}
    with open(first, encoding="utf-8") as f:
        assert "会議終了" in f.read()


def test_session_file_changes_inside_the_lock(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    held: list[bool] = []
    real = os.remove
    monkeypatch.setattr(rc.os, "remove", lambda p: (held.append(env.rec.transcript_lock.locked()), real(p))[1])
    env.rec.start_meeting("A")
    env.rec._execute_command("end_meeting")
    assert held == [True] and not os.path.exists(rc.SESSION_FILE)


def test_new_meeting_is_not_quiet_yet(tmp_path: Path) -> None:
    now = datetime.datetime(2026, 12, 16, 10, 2, 30)
    p = tmp_path / "t.txt"
    p.write_text(meeting_start_marker(datetime.datetime(2026, 12, 16, 10, 0)), encoding="utf-8")
    rule = QuietRule(3, 30)
    assert not rule.is_quiet(str(p), now) and rule.is_quiet(str(p), now + datetime.timedelta(minutes=1))


def _saved_attendees(env: _Env) -> list[str]:
    with open(env.rec.output_path.removesuffix(".txt") + ".attendees.json", encoding="utf-8") as f:
        return json.load(f)["attendees"]


def test_unnamed_start_takes_name_and_attendees_from_the_same_event(env: _Env) -> None:
    a, b = _event("a", -30, 0.3, "A"), _event("b", 0.3, 30, "B")
    a["attendees"], b["attendees"] = [{"displayName": "alice"}], [{"displayName": "bob"}]
    env.mon._last_events = [gm._event_view(e, "") for e in (a, b)]
    env.rec._execute_command("start_meeting")
    assert env.meeting == "A" and _saved_attendees(env) == ["alice"]


def test_attendees_come_from_the_later_event_even_without_a_buffer(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gm, "_buffer_seconds", lambda: 0)
    a, b = _event("a", -60, 30, "A"), _event("b", -5, 30, "B")
    a["attendees"], b["attendees"] = [{"displayName": "alice"}], [{"displayName": "bob"}]
    env.mon._last_events = [gm._event_view(e, "") for e in (a, b)]
    env.rec._execute_command("start_meeting 雑談")
    assert _saved_attendees(env) == ["bob"]
