"""開始バッファ（gcal_buffer_seconds）の検証

- start_meeting は開始 buffer 秒前を過ぎてから送る（それより前のポーリングでは送らない）
- 開始トリガーが次回ポーリングより前なら、_poll はその時刻までの秒数を返す
- 開始 buffer 秒前に始めた会議でも、進行中のイベントとして参加予定者を返す
- back-to-back で前の会議が続いていれば、これから始まる会議の参加予定者を返す

実行: uv run python tests/test_gcal_start_lead.py
"""
from __future__ import annotations
import datetime
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp()
os.environ["SHADOW_CLERK_DATA_DIR"] = _TMP

from shadow_clerk import gcal_monitor as gm  # noqa: E402

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


def _event(eid: str, start_sec: int, end_sec: int, attendees: list[str]) -> dict:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    fmt = lambda sec: (now + datetime.timedelta(seconds=sec)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": eid, "summary": f"週次定例{eid}", "start": {"dateTime": fmt(start_sec)},
            "end": {"dateTime": fmt(end_sec)}, "attendees": [{"displayName": a} for a in attendees]}


def _monitor(events: list[dict], buffer_sec: int = 30) -> tuple[gm.GCalMonitor, list[str]]:
    gm.SESSION_FILE = os.path.join(_TMP, ".clerk_session")
    gm.PROCESSED_FILE = os.path.join(_TMP, "gcal_processed.json")
    if os.path.exists(gm.PROCESSED_FILE):
        os.remove(gm.PROCESSED_FILE)
    mon = gm.GCalMonitor({"gcal_buffer_seconds": buffer_sec})
    sent: list[str] = []
    mon._send_command = sent.append  # type: ignore[method-assign]
    # 会議の開始は recorder を直接呼ぶ（_open_meeting）。送った会議名だけを記録する
    mon._open_meeting = lambda meeting, event_id, switch=False: sent.append(f"start_meeting {meeting}")  # type: ignore[method-assign]
    gm._fetch_events = lambda *a, **k: events
    return mon, sent


def main() -> int:
    mon, sent = _monitor([_event("a", 50, 1800, ["alice"])])
    wait = mon._poll(None, "primary", 1)
    check("開始 buffer 秒前より前なら start_meeting を送らない", sent == [], str(sent))
    check("次回ポーリングより前の開始トリガーに合わせて起きる", 18 <= wait <= 21, f"{wait:.1f}")

    mon, sent = _monitor([_event("a", 20, 1800, ["alice"])])
    mon._poll(None, "primary", 1)
    check("開始 buffer 秒前を過ぎたら start_meeting を送る", sent == ["start_meeting 週次定例a"], str(sent))
    check("開始前でも進行中の会議として参加予定者を返す", mon.get_ongoing_event_attendees() == ["alice"],
          str(mon.get_ongoing_event_attendees()))

    mon, _ = _monitor([_event("a", 200, 1800, ["alice"])])
    mon._poll(None, "primary", 1)
    check("開始 buffer 秒より前は進行中とみなさない", mon.get_ongoing_event_attendees() == [],
          str(mon.get_ongoing_event_attendees()))

    mon, _ = _monitor([_event("prev", -1800, 60, ["bob"]), _event("next", 20, 1800, ["alice"])])
    mon._poll(None, "primary", 1)
    check("back-to-back ではこれから始まる会議の参加予定者を返す", mon.get_ongoing_event_attendees() == ["alice"],
          str(mon.get_ongoing_event_attendees()))

    mon, sent = _monitor([_event("a", 20, 1800, ["alice"])], buffer_sec=0)
    wait = mon._poll(None, "primary", 1)
    check("buffer 0 なら開始時刻まで送らない", sent == [] and 18 <= wait <= 21, f"{sent} {wait:.1f}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
