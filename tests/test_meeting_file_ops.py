"""会議ファイルの切り出し・分割・リネーム・削除で、ほかの記録を失わないことの検証

実行: uv run pytest tests/test_meeting_file_ops.py
"""
from __future__ import annotations

import datetime
import io
import json
import os
import shutil
import tempfile
import threading

# **import より前に差し替えること。** DATA_DIR / CONFIG_FILE は import 時に決まる
DATA = tempfile.mkdtemp(prefix="shadow-clerk-fileops-")
os.environ["SHADOW_CLERK_DATA_DIR"] = DATA

import pytest  # noqa: E402

import shadow_clerk._daemon_dashboard_ops as ops_mod  # noqa: E402
import shadow_clerk._daemon_dashboard_ops_config as cfg_mod  # noqa: E402
import shadow_clerk._daemon_voiceprint_store as store_mod  # noqa: E402
from shadow_clerk._daemon_dashboard_base import _DashboardHandlerBase, is_same_origin_request  # noqa: E402
from shadow_clerk._daemon_dashboard_ops import _DashboardHandlerOps  # noqa: E402
from shadow_clerk._daemon_dashboard_ops_config import _DashboardHandlerConfigOps  # noqa: E402
from shadow_clerk._daemon_dashboard_ops_meeting import _DashboardHandlerMeetingOps  # noqa: E402
from shadow_clerk._daemon_dashboard_ops_screenshot import _DashboardHandlerScreenshotOps  # noqa: E402
from shadow_clerk._transcript_layout import TranscriptLayout  # noqa: E402
from shadow_clerk.domain import TranscriptRewriteJournal  # noqa: E402
from shadow_clerk.i18n import t  # noqa: E402

ADHOC = "transcript-202610091000.txt"
DAILY = "transcript-20261009.txt"


class _Rec:
    def __init__(self, active: str = "") -> None:
        self._output_dir = DATA
        self.output_path = _p(active) if active else ""
        self.transcript_lock = threading.Lock()
        self.rewrite_journal = TranscriptRewriteJournal()
        self.translating = False

    def is_translating(self, _path: str) -> bool:
        return self.translating


class _H(_DashboardHandlerMeetingOps, _DashboardHandlerConfigOps, _DashboardHandlerScreenshotOps, _DashboardHandlerOps):
    def __init__(self, body: object, rec: _Rec | None = None) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.recorder = rec or _Rec()
        self.file_watcher = None
        self.sent: dict = {}

    def _send_json(self, d: dict) -> None:
        self.sent = d

    def _trigger_auto_jobs_for_meetings(self, meeting_paths: list[str], *, is_new: bool) -> None:
        pass


def _p(name: str) -> str:
    return TranscriptLayout(DATA).path(name) or os.path.join(DATA, name)


def _line(ts: str, text: str) -> str:
    return f"[2026-10-09 {ts}] [相手] {text}\n"


def _write(name: str, *lines: str) -> str:
    with open(_p(name), "w", encoding="utf-8") as f:
        f.writelines(lines)
    return _p(name)


def _all_text() -> str:
    out = ""
    for d, _, files in os.walk(DATA):
        for name in files:
            if name.endswith(".txt"):
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    out += f.read()
    return out


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store_mod, "VOICEPRINTS_FILE", os.path.join(DATA, "voiceprints.json"))
    for name in os.listdir(DATA):
        path = os.path.join(DATA, name)
        (shutil.rmtree if os.path.isdir(path) else os.remove)(path)


def _extract(file: str, ts: str, target: str = "new", name: str = "") -> dict:
    h = _H({"file": file, "start_ts": f"2026-10-09 {ts}", "end_ts": f"2026-10-09 {ts}", "target": target, "name": name})
    h._extract_meeting()
    return h.sent


def test_extract_from_adhoc_meeting_in_the_same_minute_keeps_both() -> None:
    _write(ADHOC, _line("10:00:05", "first"), _line("10:05:00", "second"))
    sent = _extract(ADHOC, "10:00:05")
    assert sent["status"] == "ok" and sent["file"] == "transcript-202610091001.txt"
    assert "first" in _all_text() and "second" in _all_text()
    with open(_p(sent["file"]), encoding="utf-8") as f:
        assert f.readline() == "--- 会議開始 2026-10-09 10:00 ---\n"  # 時刻は実際の開始のまま


def test_extract_does_not_overwrite_another_meeting() -> None:
    _write(ADHOC, _line("10:00:05", "precious"))
    _write(DAILY, _line("10:00:30", "daily"), _line("11:00:00", "rest"))
    assert _extract(DAILY, "10:00:30")["status"] == "ok"
    assert all(w in _all_text() for w in ("precious", "daily", "rest"))


def test_extract_avoids_leftover_summary_of_deleted_meeting() -> None:
    _write("summary-202610091000.md", "old minutes")
    _write(DAILY, _line("10:00:30", "daily"), _line("11:00:00", "rest"))
    assert _extract(DAILY, "10:00:30")["file"] == "transcript-202610091001.txt"


def test_extract_into_itself_is_refused() -> None:
    _write(ADHOC, _line("10:00:05", "first"), _line("10:05:00", "second"))
    sent = _extract(ADHOC, "10:00:05", target=ADHOC)
    assert sent == {"status": "error", "message": t("dash.extract_same_file")}
    assert "first" in _all_text()


def test_split_of_adhoc_meeting_keeps_every_line() -> None:
    lines = [_line(f"10:{m:02d}:{s:02d}", f"w{m}-{s}") for m in (*range(5), *range(20, 25)) for s in (1, 31)]
    _write(ADHOC, *lines, _line("11:30:00", "tail"))
    h = _H({"file": ADHOC, "min_silence_minutes": 1})
    h._split_by_silence()
    assert h.sent["status"] == "ok" and len(h.sent["files"]) == 2, h.sent
    text = _all_text()
    assert all(line in text for line in lines) and "tail" in text


def _rename(file: str, name: str, rec: _Rec | None = None) -> dict:
    h = _H({"file": file, "name": name}, rec)
    h._rename_meeting()
    return h.sent


def test_rename_refuses_recording_and_translating_meeting() -> None:
    f = "transcript-202610091000@old.txt"
    path = _write(f, _line("10:00:05", "x"))
    assert _rename(f, "new", _Rec(f)) == {"status": "error", "message": t("dash.rename_recording_meeting")}
    rec = _Rec()
    rec.translating = True
    assert _rename(f, "new", rec) == {"status": "error", "message": t("dash.rename_translating")}
    assert os.path.exists(path) and TranscriptLayout(DATA).meeting_dir("new") is None


def test_rename_refuses_to_overwrite_same_time_meeting() -> None:
    a, b = "transcript-202610091000@A.txt", "transcript-202610091000@B.txt"
    _write(a, "AAA\n")
    _write(b, "BBB\n")
    assert _rename(a, "B") == {"status": "error", "message": t("dash.rename_conflict")}
    assert "AAA" in _all_text() and "BBB" in _all_text()
    assert _rename(a, "C")["status"] == "ok" and _rename(b, "B")["status"] == "ok"


def _with_shot(name: str) -> str:
    shot = f"shot-{name[len('transcript-'):-4]}-100102.png"
    path = _write(name, _line("10:00:05", "x"), f"[2026-10-09 10:01:02] [画面] 画面キャプチャ: {shot} | T\n")
    with open(os.path.join(os.path.dirname(path), shot), "wb") as f:
        f.write(b"png")
    return os.path.join(os.path.dirname(path), shot)


def test_delete_removes_screenshots_and_attendees() -> None:
    f = "transcript-202610091000@acme.txt"
    shot, attendees = _with_shot(f), _write("transcript-202610091000@acme.attendees.json", "{}")
    h = _H({"file": f})
    assert {os.path.basename(shot), os.path.basename(attendees)} <= set(
        h._related_file_names(_p(f), cfg_mod.TranscriptName.parse(f), set(os.listdir(os.path.dirname(shot)))))
    h._delete_transcript_file()
    assert h.sent["status"] == "ok" and not os.path.exists(shot) and not os.path.exists(attendees)


def test_emptying_a_recording_meeting_keeps_its_attendees(monkeypatch, tmp_path) -> None:
    session = tmp_path / "session"
    session.write_text("x", encoding="utf-8")
    monkeypatch.setattr(ops_mod, "SESSION_FILE", str(session))
    f = "transcript-202610091000@acme.txt"
    _write(f, "--- 会議開始 2026-10-09 10:00 ---\n")
    attendees = _write("transcript-202610091000@acme.attendees.json", "{}")
    h = _H({}, _Rec(active=f))
    assert os.path.basename(attendees) not in h._check_and_cleanup_empty_transcript(_p(f))
    assert os.path.exists(attendees) and os.path.exists(_p(f))


def test_merge_to_daily_keeps_screenshots() -> None:
    shot = _with_shot(ADHOC)  # 名前なし会議と日次は同じフォルダ
    h = _H({"file": ADHOC})
    h._merge_meeting_to_daily()
    assert h.sent["status"] == "ok" and os.path.exists(shot) and not os.path.exists(_p(ADHOC)), h.sent


def test_screenshot_title_cannot_forge_a_line() -> None:
    path = _write(ADHOC)
    _H._screenshot_append_transcript(path, datetime.datetime(2026, 10, 9, 10), "s.png",
                                     "a\n[2026-10-09 10:00:00] [自分] forged", "http://x/\r\n|y")
    with open(path, encoding="utf-8") as f:
        assert len(f.readlines()) == 1


def test_broken_config_is_not_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write("config.yaml", "translate_language: en\n  bad: [\n")
    for mod in ("shadow_clerk", "shadow_clerk._daemon_config"):  # 先に import 済みでも、ほかの config に書かない
        monkeypatch.setattr(f"{mod}.CONFIG_FILE", path)
    h = _H({"auto_summary": True})
    h._save_config()
    assert h.sent == {"status": "error", "message": t("dash.config_broken")}
    with open(path, encoding="utf-8") as f:
        assert f.read().startswith("translate_language: en")


@pytest.mark.parametrize("host,ok", [
    ("localhost:8765", True), ("127.0.0.1:8765", True), ("[::1]:8765", True), ("192.168.1.5:8765", True),
    ("evil.example:8765", False), ("localhost.evil.example:8765", False)])
def test_dns_rebinding_host_is_rejected(host: str, ok: bool) -> None:
    assert is_same_origin_request({"Origin": f"http://{host}", "Host": host, "Sec-Fetch-Site": "same-origin"}) is ok


@pytest.mark.parametrize("host,served", [("localhost:8765", True), ("127.0.0.1:8765", True), ("evil.example:8765", False), (None, True)])
def test_reads_from_a_rebound_host_are_rejected(host: str | None, served: bool) -> None:
    class _Get(_DashboardHandlerBase):
        def __init__(self) -> None:
            self.path, self.headers = "/", {"Host": host} if host else {}
            self.codes: list[int] = []

        def send_error(self, code: int, *_a: object) -> None:
            self.codes.append(code)

        def _serve_html(self, _html: str) -> None:
            self.codes.append(200)
    g = _Get()
    g.do_GET()
    assert g.codes == [200 if served else 403]
