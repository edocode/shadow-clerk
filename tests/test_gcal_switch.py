"""gcal 連携の「切り替え待ち」（次の予定へ黙って切り替えず、直近の発話量で判断する）の検証

実行: uv run python tests/test_gcal_switch.py
"""
from __future__ import annotations
import datetime
import os
import sys
import tempfile
import threading
import time

_TMP = tempfile.mkdtemp()
os.environ["SHADOW_CLERK_DATA_DIR"] = _TMP

from shadow_clerk import gcal_monitor as gm  # noqa: E402
from shadow_clerk.domain.meeting_switch import PendingSwitch  # noqa: E402

results: list[bool] = []
SESSION = os.path.join(_TMP, ".clerk_session")
TRANSCRIPT = os.path.join(_TMP, "transcript-202612161000@別会議.txt")
gm.SESSION_FILE = SESSION
gm.PROCESSED_FILE = os.path.join(_TMP, "gcal_processed.json")


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


def _event(eid: str, start_off: int, end_off: int, summary: str = "週次定例") -> dict:
    now = datetime.datetime.utcnow()
    fmt = lambda off: (now + datetime.timedelta(minutes=off)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": eid, "summary": summary, "start": {"dateTime": fmt(start_off)},
            "end": {"dateTime": fmt(end_off)}}


def _speak(chars: int) -> None:
    """現在の会議の transcript に、いまの時刻で chars 文字の発話を書く（既定の判定は 3 分・30 文字）"""
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(TRANSCRIPT, "w", encoding="utf-8") as f:
        f.write(f"[{ts}] [相手] {'あ' * chars}\n")


class _Rec:
    """recorder の代役。gcal が呼ぶ口だけを真似る（本物と同じく event_id 付きの開始は claim を呼ぶ）"""

    def __init__(self, mon: gm.GCalMonitor, sent: list[str]) -> None:
        self.gcal_monitor, self.sent, self.event_ids = mon, sent, []

    def _execute_command(self, cmd: str) -> None:
        self.sent.append(cmd)

    def start_meeting(self, meeting_name: str, analyze: bool | None = None, event_id: str | None = None,
                      verb: str = "start_meeting") -> None:
        self.sent.append(f"{verb} {meeting_name}")
        self.event_ids.append(event_id)
        if event_id:
            self.gcal_monitor.claim(event_id)

    def switch_meeting(self, meeting_name: str, event_id: str | None = None) -> None:
        self.start_meeting(meeting_name, event_id=event_id, verb="switch_meeting")


def _setup(session: bool, chars: int = 0) -> tuple[gm.GCalMonitor, list[str], list[PendingSwitch | None]]:
    for p in (SESSION, gm.PROCESSED_FILE):
        if os.path.exists(p):
            os.remove(p)
    if session:
        with open(SESSION, "w", encoding="utf-8") as f:
            f.write(TRANSCRIPT)
        _speak(chars)
    changes: list[PendingSwitch | None] = []
    mon = gm.GCalMonitor({}, on_switch_change=changes.append)
    sent: list[str] = []
    mon._recorder = _Rec(mon, sent)
    return mon, sent, changes


def _poll(mon: gm.GCalMonitor, events: list[dict]) -> None:
    gm._fetch_events = lambda *a, **k: events
    mon._poll(None, "primary", 2, 1)


def main() -> int:
    ev1 = [_event("ev1", -1, 30)]

    mon, sent, _ = _setup(session=False)
    _poll(mon, ev1)
    check("セッションなしなら start_meeting", sent == ["start_meeting 週次定例"], str(sent))
    check("start_meeting に予定の ID を渡す", mon._recorder.event_ids == ["ev1"], str(mon._recorder.event_ids))

    mon, sent, changes = _setup(session=True, chars=100)
    _poll(mon, ev1)
    p = mon.pending_switch()
    check("別の会議中で直近の発話が多ければ何も送らない", sent == [], str(sent))
    check("切り替え待ちに入る", p is not None and p.event_id == "ev1" and p.meeting == "週次定例", str(p))
    check("on_switch_change が 1 回", len(changes) == 1 and changes[0] == p, str(changes))
    _poll(mon, ev1)
    check("待ちが変わらなければ通知しない", len(changes) == 1, str(changes))
    _speak(10)
    _poll(mon, ev1)
    check("発話が減れば switch_meeting", sent == ["switch_meeting 週次定例"], str(sent))
    check("switch_meeting に予定の ID を渡す（参加予定者を新しい予定から取る）",
          mon._recorder.event_ids == ["ev1"], str(mon._recorder.event_ids))
    check("切り替えたら待ちは None", mon.pending_switch() is None and changes[-1] is None, str(changes))
    check("切り替えの通知は 1 回だけ（claim の再入で重ねない）", len(changes) == 2, str(changes))
    check("ev1 は started", mon._processed.get("ev1") == "started", str(mon._processed))

    mon, sent, changes = _setup(session=True, chars=100)
    _poll(mon, ev1)
    locked: list[bool] = []
    mon._on_switch_change = lambda p: (changes.append(p), locked.append(mon._lock._is_owned()))
    check("accept_switch は待ちがあれば True", mon.accept_switch() is True)
    check("accept_switch の通知は 1 回、ロックの外で", changes[-1] is None and locked == [False], f"{changes} {locked}")
    check("accept_switch も予定の ID を渡す", mon._recorder.event_ids == ["ev1"], str(mon._recorder.event_ids))
    check("accept_switch で switch_meeting", sent == ["switch_meeting 週次定例"], str(sent))
    _poll(mon, ev1)
    check("続く _poll で増えない", sent == ["switch_meeting 週次定例"], str(sent))
    check("待ちが無ければ accept_switch は False", mon.accept_switch() is False)
    check("待ちが無ければ defer_switch は False", mon.defer_switch() is False)

    mon, sent, _ = _setup(session=True, chars=100)
    _poll(mon, ev1)
    _speak(10)

    rec, fast = mon._recorder, mon._recorder.switch_meeting

    def slow_switch(meeting_name: str, event_id: str | None = None) -> None:
        time.sleep(0.2)
        fast(meeting_name, event_id=event_id)
    rec.switch_meeting = slow_switch  # type: ignore[method-assign]
    gm._fetch_events = lambda *a, **k: ev1
    threads = [threading.Thread(target=mon.accept_switch),
               threading.Thread(target=mon._poll, args=(None, "primary", 2, 1))]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    check("accept_switch と _poll が同時でも switch_meeting は 1 回",
          sent == ["switch_meeting 週次定例"], str(sent))

    mon, sent, changes = _setup(session=True, chars=100)
    _poll(mon, ev1)
    check("defer_switch は True", mon.defer_switch() is True)
    p = mon.pending_switch()
    check("deferred になる", p is not None and p.deferred is True, str(p))
    check("defer も通知する", len(changes) == 2 and changes[-1] == p, str(changes))
    _poll(mon, ev1)
    check("deferred のまま待つ", sent == [] and mon.pending_switch() == p, str(sent))
    _speak(10)
    _poll(mon, ev1)
    check("deferred でも発話が減れば自動で切り替える", sent == ["switch_meeting 週次定例"], str(sent))

    mon, sent, _ = _setup(session=True, chars=100)
    _poll(mon, ev1)
    os.remove(SESSION)  # 手で会議を終えた
    _poll(mon, ev1)
    check("手で終えたら次のポーリングで start_meeting", sent == ["start_meeting 週次定例"], str(sent))
    check("手で終えたら待ちは None", mon.pending_switch() is None)

    mon, sent, _ = _setup(session=True, chars=100)
    _poll(mon, ev1)
    _poll(mon, [_event("ev1", -60, -1)])
    check("予定の終了時刻を過ぎたら待ちは None", mon.pending_switch() is None)
    check("始めずに終わった予定は ended", mon._processed.get("ev1") == "ended", str(mon._processed))
    check("終了時刻を過ぎても何も送らない", sent == [], str(sent))

    mon, sent, _ = _setup(session=True, chars=100)
    _poll(mon, ev1)
    _poll(mon, [])
    check("予定がカレンダーから消えたら待ちは None", mon.pending_switch() is None and sent == [], str(sent))

    mon, sent, _ = _setup(session=True, chars=100)
    _poll(mon, [_event("ev1", -10, 30)])
    _poll(mon, [_event("ev1", -10, 30), _event("ev2", -1, 30, "設計レビュー")])
    p = mon.pending_switch()
    check("後に始まる予定がトリガーされたら待ちを置き換える", p is not None and p.event_id == "ev2", str(p))
    check("置き換えられた予定は skipped", mon._processed.get("ev1") == "skipped", str(mon._processed))
    check("置き換えでも何も送らない", sent == [], str(sent))

    mon, sent, _ = _setup(session=False)
    three = [_event("ev1", -20, 30), _event("ev2", -10, 30, "設計レビュー"), _event("ev3", 30, 60, "雑談")]
    three[1]["attendees"] = [{"displayName": "alice"}]
    mon._last_events = [gm._event_view(e, "pending") for e in three]
    check("claim は予定があれば True", mon.claim("ev2") is True)
    check("claim した予定は started", mon._processed.get("ev2") == "started", str(mon._processed))
    check("開始時刻を過ぎた未処理の予定は skipped", mon._processed.get("ev1") == "skipped", str(mon._processed))
    check("これから始まる予定は未処理のまま", "ev3" not in mon._processed, str(mon._processed))
    check("ダッシュボード向けの status にも skipped が出る",
          [e["status"] for e in mon.get_upcoming_events()] == ["skipped", "started", "pending"],
          str(mon.get_upcoming_events()))
    check("知らない予定の claim は False", mon.claim("nope") is False)
    _poll(mon, three)
    check("claim した予定の開始は送らない", sent == [], str(sent))
    check("参加予定者は予定から取る", mon.get_event_attendees("ev2") == ["alice"] and mon.get_event_attendees("nope") == [])
    mon2 = gm.GCalMonitor({})
    check("skipped は再起動後も残る", mon2._processed.get("ev1") == "skipped", str(mon2._processed))

    mon, sent, _ = _setup(session=False)
    _poll(mon, ev1)
    with open(SESSION, "w", encoding="utf-8") as f:
        f.write(TRANSCRIPT)
    _speak(100)
    ended = [_event("ev1", -60, -10)]
    _poll(mon, ended)
    check("後続のない終了: 発話が多ければ end_meeting を送らない", sent == ["start_meeting 週次定例"], str(sent))
    _speak(10)
    _poll(mon, ended)
    check("後続のない終了: 発話が減れば end_meeting", sent == ["start_meeting 週次定例", "end_meeting"], str(sent))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
