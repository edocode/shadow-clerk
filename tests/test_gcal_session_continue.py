"""デーモン再起動後、継続中の会議セッションに対して start_meeting を重複送信しない検証と、
別の会議の最中に予定が来たときの切り替え待ち／切り替えの検証

実行: uv run python tests/test_gcal_session_continue.py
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


def _event(start_off: int, end_off: int) -> dict:
    now = datetime.datetime.utcnow()
    fmt = lambda off: (now + datetime.timedelta(minutes=off)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": "ev1", "summary": "週次定例", "start": {"dateTime": fmt(start_off)},
            "end": {"dateTime": fmt(end_off)}}


def _run(session_name: str | None, events: list[dict], chars: int = 0) -> tuple[list[str], gm.GCalMonitor]:
    """chars: 現在の会議の transcript に、いまの時刻で書く発話の文字数（既定の判定は 3 分・30 文字）"""
    path = os.path.join(_TMP, ".clerk_session")
    gm.SESSION_FILE = path
    if os.path.exists(path):
        os.remove(path)
    if session_name:
        transcript = os.path.join(_TMP, f"transcript-202610151100@{session_name}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(transcript)
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(transcript, "w", encoding="utf-8") as f:
            f.write(f"[{ts}] [相手] {'あ' * chars}\n")
    sent: list[str] = []
    gm.PROCESSED_FILE = os.path.join(_TMP, "gcal_processed.json")
    if os.path.exists(gm.PROCESSED_FILE):
        os.remove(gm.PROCESSED_FILE)  # 各ケースを「初回起動」として扱う
    mon = gm.GCalMonitor({})
    mon._send_command = sent.append  # type: ignore[method-assign]
    gm._fetch_events = lambda *a, **k: events
    mon._poll(None, "primary", 2, 1)
    return sent, mon


def main() -> int:
    sent, mon = _run("週次定例", [_event(-5, 30)])
    check("同一会議のセッション継続中は start_meeting 送信なし", sent == [], str(sent))
    check("started 扱いになる", mon._processed.get("ev1") == "started")
    gm._fetch_events = lambda *a, **k: [_event(-60, -10)]
    mon._poll(None, "primary", 2, 1)
    check("終了時刻後は end_meeting が送られる", sent == ["end_meeting"], str(sent))

    sent, _ = _run(None, [_event(-5, 30)])
    check("セッションなしなら start_meeting 送信", sent == ["start_meeting 週次定例"], str(sent))

    sent, mon = _run("別会議", [_event(-5, 30)], chars=100)
    check("別会議のセッションで直近の発話が多ければ切り替え待ちに入る",
          sent == [] and mon.pending_switch() is not None, str(sent))

    sent, mon = _run("別会議", [_event(-5, 30)], chars=10)
    check("別会議のセッションで直近の発話が少なければ switch_meeting 送信",
          sent == ["switch_meeting 週次定例"] and mon.pending_switch() is None, str(sent))

    sent, mon = _run(None, [_event(-5, 30)])
    gm._fetch_events = lambda *a, **k: []
    mon._poll(None, "primary", 2, 1)
    check("開始済みの予定がカレンダーから消えたら end_meeting を送る",
          sent == ["start_meeting 週次定例", "end_meeting"], str(sent))
    mon._poll(None, "primary", 2, 1)
    check("二度は送らない", sent == ["start_meeting 週次定例", "end_meeting"], str(sent))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
