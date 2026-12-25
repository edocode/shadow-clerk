"""開始バッファ（gcal_buffer_seconds）の検証

- start_meeting は開始 buffer 秒前を過ぎてから送る（それより前のポーリングでは送らない）
- 開始トリガーが次回ポーリングより前なら、_poll はその時刻までの秒数を返す
- 開始 buffer 秒前に始めた会議でも、進行中のイベントとして参加予定者を返す
- back-to-back で前の会議が続いていれば、これから始まる会議の参加予定者を返す（会議名は従来どおり進行中の会議）
- buffer はポーリングごとに設定から読む（ダッシュボードで変えたら再起動なしで効く）
- 開始トリガーの時刻より少し早く起きても（1 秒以内）送る。取得に失敗したら少し待って取り直す
- 旧設定 gcal_buffer_minutes は起動時に gcal_buffer_seconds へ移す

実行: uv run python tests/test_gcal_start_lead.py
"""
from __future__ import annotations
import datetime
import os
import sys
import tempfile

_TMP = tempfile.mkdtemp()
os.environ["SHADOW_CLERK_DATA_DIR"] = _TMP

import yaml  # noqa: E402

from shadow_clerk import CONFIG_FILE  # noqa: E402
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


def _write_config(values: dict) -> None:
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        yaml.safe_dump(values, f)
    st = os.stat(CONFIG_FILE)
    os.utime(CONFIG_FILE, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))  # load_config の mtime キャッシュを確実に外す


def _monitor(events: list[dict], buffer_sec: int = 30) -> tuple[gm.GCalMonitor, list[str]]:
    gm.SESSION_FILE = os.path.join(_TMP, ".clerk_session")
    gm.PROCESSED_FILE = os.path.join(_TMP, "gcal_processed.json")
    if os.path.exists(gm.PROCESSED_FILE):
        os.remove(gm.PROCESSED_FILE)
    _write_config({"gcal_buffer_seconds": buffer_sec})
    mon = gm.GCalMonitor({})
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
    check("会議名は進行中の会議のまま（開始前の予定の名前にしない）", mon.get_ongoing_event_name() == "週次定例prev",
          str(mon.get_ongoing_event_name()))

    mon, sent = _monitor([_event("a", 100, 1800, ["alice"])])
    mon._poll(None, "primary", 1)
    _write_config({"gcal_buffer_seconds": 120})
    mon._poll(None, "primary", 1)
    check("buffer は設定から読み直す（再起動なしで効く）", sent == ["start_meeting 週次定例a"], str(sent))

    # 予定の時刻は秒単位なので、いまの時刻を固定して境界を見る
    ev = _event("a", 60, 1800, ["alice"])
    start = gm._parse_event_time(ev["start"])
    mon, sent = _monitor([ev], buffer_sec=0)
    today = datetime.datetime(start.year, start.month, start.day)
    mon._process([ev], start - datetime.timedelta(seconds=0.5), today, 1)
    check("開始トリガーの 0.5 秒前に起きても送る", sent == ["start_meeting 週次定例a"], str(sent))
    mon, sent = _monitor([ev], buffer_sec=0)
    mon._process([ev], start - datetime.timedelta(seconds=5), today, 1)
    check("5 秒前なら送らない", sent == [], str(sent))

    check("取得に失敗したら最初の 3 回は 10 秒で取り直し、続けば 60 秒",
          [gm._retry_wait(n) for n in (1, 3, 4)] == [10, 10, 60], str([gm._retry_wait(n) for n in (1, 3, 4)]))

    _write_config({"gcal_buffer_minutes": 5, "gcal_integration": True})
    migrated = gm.migrate_buffer_minutes()
    with open(CONFIG_FILE, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    check("旧設定 gcal_buffer_minutes を秒に移す", migrated and raw == {"gcal_buffer_seconds": 300, "gcal_integration": True},
          str(raw))
    check("書き直した config.yaml はほかのユーザーが読めない（API キーが入ることがある）",
          os.name == "nt" or os.stat(CONFIG_FILE).st_mode & 0o077 == 0, oct(os.stat(CONFIG_FILE).st_mode))
    _write_config({"gcal_buffer_minutes": 5, "gcal_buffer_seconds": 60})
    migrated = gm.migrate_buffer_minutes()
    with open(CONFIG_FILE, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    check("新しい設定があればそちらを残し、旧設定だけ消す", migrated and raw == {"gcal_buffer_seconds": 60}, str(raw))
    _write_config({"gcal_buffer_seconds": 60})
    check("旧設定が無ければ何もしない", gm.migrate_buffer_minutes() is False)

    mon, sent = _monitor([_event("a", 20, 1800, ["alice"])], buffer_sec=0)
    wait = mon._poll(None, "primary", 1)
    check("buffer 0 なら開始時刻まで送らない", sent == [] and 18 <= wait <= 21, f"{sent} {wait:.1f}")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
