"""会議の切り替え（前の会議を閉じてから次を始める）の検証

実行: uv run python tests/test_switch_meeting.py
"""
from __future__ import annotations
import json
import os
import sys
import tempfile
import threading
from unittest import mock

import shadow_clerk._daemon_recorder_command as rc
from shadow_clerk._daemon_recorder import Recorder
from shadow_clerk.domain import MEETING_END_MARKER

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


def make_recorder(tmp: str, calls: list[str]) -> Recorder:
    r = Recorder.__new__(Recorder)
    r.transcript_lock = threading.Lock()
    r.output_switch_offset = {}
    r._explicit_output = False
    r._get_default_output = lambda: os.path.join(tmp, "daily.txt")  # type: ignore[method-assign]
    r._transcript_path = lambda name: os.path.join(tmp, name)  # type: ignore[method-assign]
    r.current_session = None
    r.output_path = os.path.join(tmp, "daily.txt")
    r._maybe_start_analysis = lambda path: calls.append(f"analysis:{os.path.basename(path)}") or False  # type: ignore[method-assign]
    r._finish_meeting = lambda path: calls.append(f"finish:{path}")  # type: ignore[method-assign]
    return r


def join_finish() -> None:
    for th in threading.enumerate():
        if th.name == "finish-meeting":
            th.join(timeout=5)


def main() -> None:
    with tempfile.TemporaryDirectory() as tmp, mock.patch.object(rc, "SESSION_FILE", os.path.join(tmp, "session")):
        session_file = rc.SESSION_FILE
        calls: list[str] = []
        r = make_recorder(tmp, calls)
        r.start_meeting("週次定例")
        prev = r.output_path
        calls.clear()
        r.switch_meeting("設計レビュー")
        join_finish()
        with open(prev, encoding="utf-8") as f:
            check("前の transcript の末尾が会議終了", f.read().endswith(MEETING_END_MARKER))
        check("新しい transcript に切り替わる", r.output_path != prev and "設計レビュー" in r.output_path, r.output_path)
        with open(session_file, encoding="utf-8") as f:
            check("SESSION_FILE は新しい transcript", f.read() == r.output_path)
        check("current_session は新しい transcript", r.current_session.file_path == r.output_path)
        check("始めてから終了処理", [c for c in calls if not c.startswith("analysis")] == [f"finish:{prev}"] and
              calls.index(f"finish:{prev}") > calls.index(f"analysis:{os.path.basename(r.output_path)}"), repr(calls))

        # 会議中でない
        r2_calls: list[str] = []
        r2 = make_recorder(tmp, r2_calls)
        os.remove(session_file)  # 前の会議の SESSION_FILE を残さない（残っていれば復元された会議になる）
        r2.switch_meeting("単発")
        join_finish()
        check("会議中でなければ start だけ", not any(c.startswith("finish:") for c in r2_calls) and
              r2.current_session is not None, repr(r2_calls))

        # event_id
        r3_calls: list[str] = []
        r3 = make_recorder(tmp, r3_calls)
        gcal = mock.Mock()
        gcal.get_event_attendees.return_value = ["alice", "bob"]
        r3.gcal_monitor = gcal
        r3.start_meeting("設計レビュー2", event_id="ev2")
        gcal.claim.assert_called_once_with("ev2")
        gcal.get_event_attendees.assert_called_once_with("ev2")
        files = [f for f in os.listdir(tmp) if f.endswith(".json")]
        data = json.load(open(os.path.join(tmp, files[0]), encoding="utf-8")) if files else {}
        check("claim が event_id で呼ばれ、参加予定者が書かれる", data.get("attendees") == ["alice", "bob"], repr(files))

        # end_meeting は従来どおり
        r4_calls: list[str] = []
        r4 = make_recorder(tmp, r4_calls)
        r4.start_meeting("終了確認")
        path = r4.output_path
        r4._execute_command("end_meeting")
        join_finish()
        with open(path, encoding="utf-8") as f:
            check("end_meeting でマーカー", f.read().endswith(MEETING_END_MARKER))
        check("end_meeting で finish が 1 回", r4_calls.count(f"finish:{path}") == 1, repr(r4_calls))
        check("end_meeting 後は会議なし", r4.current_session is None)

        # コマンド文字列
        r5_calls: list[str] = []
        r5 = make_recorder(tmp, r5_calls)
        r5.start_meeting("前")
        r5._execute_command("switch_meeting 次の会議")
        join_finish()
        check("switch_meeting コマンド", "次の会議" in r5.output_path and any(c.startswith("finish:") for c in r5_calls),
              repr(r5_calls))

        # 再起動で復元された会議（SESSION_FILE だけあって current_session が無い）
        for cmd in ("end_meeting", "switch_meeting 次"):
            r6_calls: list[str] = []
            r6 = make_recorder(tmp, r6_calls)
            restored = os.path.join(tmp, "transcript-202612160900@復元.txt")
            with open(restored, "w", encoding="utf-8") as f:
                f.write("x\n")
            with open(session_file, "w", encoding="utf-8") as f:
                f.write(restored)
            r6.output_path = restored
            r6._execute_command(cmd)
            join_finish()
            with open(restored, encoding="utf-8") as f:
                check(f"復元後の {cmd}: マーカー", f.read().endswith(MEETING_END_MARKER))
            check(f"復元後の {cmd}: finish", f"finish:{restored}" in r6_calls, repr(r6_calls))
            check(f"復元後の {cmd}: 録音先と SESSION_FILE",
                  r6.output_path != restored and (os.path.exists(session_file) is (cmd != "end_meeting")))
        # 何も無いときの end_meeting は何もしない
        r7_calls: list[str] = []
        r7 = make_recorder(tmp, r7_calls)
        if os.path.exists(session_file):
            os.remove(session_file)
        r7._execute_command("end_meeting")
        join_finish()
        check("会議なしの end_meeting は no-op", r7_calls == [] and not os.path.exists(r7.output_path))


if __name__ == "__main__":
    main()
    sys.exit(0 if all(results) else 1)
