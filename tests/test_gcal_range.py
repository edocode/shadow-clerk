"""Google Calendar の範囲取得（今後の予定モーダル）の検証

- parse_range: from / days の解析（両方なし → None、不正 → ValueError、days は 1〜31）
- GCalMonitor.fetch_range: [from, from+days) を問い合わせ、終日を除き、会議名 meeting を付ける。認証前は RuntimeError
- ポーリングのキャッシュにも meeting が付く
- GET /api/gcal-events の from / days

実行: uv run python tests/test_gcal_range.py
"""
from __future__ import annotations
import datetime
import os
import sys
import tempfile
import types
from typing import Any

_TMP = tempfile.mkdtemp()
os.environ["SHADOW_CLERK_DATA_DIR"] = _TMP

from shadow_clerk import gcal_monitor as gm  # noqa: E402
from shadow_clerk._transcript_name import sanitize_meeting_name  # noqa: E402

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


def _raises(fn: Any, exc: type[BaseException]) -> bool:
    try:
        fn()
    except exc:
        return True
    return False


class _FakeService:
    """events().list(**kw).execute() の引数を記録して items を返す"""

    def __init__(self, items: list[dict]) -> None:
        self.items = items
        self.kw: dict = {}

    def events(self) -> "_FakeService":
        return self

    def list(self, **kw: Any) -> "_FakeService":
        self.kw = kw
        return self

    def execute(self) -> dict:
        return {"items": self.items}


def _timed(eid: str, summary: str, start: str, end: str) -> dict:
    return {"id": eid, "summary": summary, "start": {"dateTime": start}, "end": {"dateTime": end}}


def test_parse_range() -> None:
    check("parse_range_none", gm.parse_range({}) is None)
    got = gm.parse_range({"from": ["2026-12-01T15:00:00.000Z"], "days": ["7"]})
    check("parse_range_ok", got == (datetime.datetime(2026, 12, 1, 15, 0), 7), str(got))
    got = gm.parse_range({"from": ["2026-12-02T00:00:00+09:00"], "days": ["1"]})
    check("parse_range_offset_to_utc", got == (datetime.datetime(2026, 12, 1, 15, 0), 1), str(got))
    for label, q in [("days=0", {"from": ["2026-12-01T00:00:00Z"], "days": ["0"]}),
                     ("days=32", {"from": ["2026-12-01T00:00:00Z"], "days": ["32"]}),
                     ("days=x", {"from": ["2026-12-01T00:00:00Z"], "days": ["x"]}),
                     ("from=garbage", {"from": ["garbage"], "days": ["7"]}),
                     ("from only", {"from": ["2026-12-01T00:00:00Z"]}),
                     ("days only", {"days": ["7"]})]:
        check(f"parse_range_bad {label}", _raises(lambda q=q: gm.parse_range(q), ValueError))


def test_fetch_range() -> None:
    svc = _FakeService([
        _timed("a", "acme/週次 定例", "2026-12-02T10:00:00+09:00", "2026-12-02T11:00:00+09:00"),
        {"id": "b", "summary": "休暇", "start": {"date": "2026-12-03"}, "end": {"date": "2026-12-04"}},
    ])
    gm._build_service = lambda creds: svc
    mon = gm.GCalMonitor({})
    check("fetch_range_no_creds",
          _raises(lambda: mon.fetch_range(datetime.datetime(2026, 12, 1, 15), 7), RuntimeError))
    mon._creds = object()
    mon._calendar_id = "primary"
    got = mon.fetch_range(datetime.datetime(2026, 12, 1, 15), 7)
    check("fetch_range_window",
          svc.kw.get("timeMin") == "2026-12-01T15:00:00Z" and svc.kw.get("timeMax") == "2026-12-08T15:00:00Z"
          and svc.kw.get("singleEvents") is True and svc.kw.get("calendarId") == "primary", str(svc.kw))
    check("fetch_range_skip_allday", [e["id"] for e in got] == ["a"], str(got))
    check("meeting_field", got[0]["meeting"] == sanitize_meeting_name("acme/週次 定例"), str(got[0]))
    check("fetch_range_status_pending", got[0]["status"] == "pending", str(got[0]))


def test_poll_cache_has_meeting() -> None:
    gm.PROCESSED_FILE = os.path.join(_TMP, "gcal_processed.json")
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    fmt = lambda off: (now + datetime.timedelta(minutes=off)).strftime("%Y-%m-%dT%H:%M:%SZ")
    gm._fetch_events = lambda *a, **k: [_timed("ev1", "週次定例", fmt(300), fmt(330))]
    mon = gm.GCalMonitor({})
    mon._poll(None, "primary", 2, 1)
    ev = mon.get_upcoming_events()
    check("poll_cache_has_meeting", len(ev) == 1 and ev[0]["meeting"] == "週次定例", str(ev))


def _serve(path: str, monitor: Any) -> dict:
    from shadow_clerk._daemon_dashboard_ops_config import _DashboardHandlerConfigOps
    sent: list[dict] = []
    cls = type("H", (), {"gcal_monitor": monitor, "_serve_gcal_events": _DashboardHandlerConfigOps._serve_gcal_events})
    h = cls()
    h.path = path
    h._send_json = sent.append
    h._serve_gcal_events()
    return sent[0]


def test_api() -> None:
    calls: list[tuple] = []

    def fetch_range(start: datetime.datetime, days: int) -> list[dict]:
        calls.append((start, days))
        return [{"id": "r"}]

    mon = types.SimpleNamespace(get_upcoming_events=lambda: [{"id": "c"}], fetch_range=fetch_range)
    got = _serve("/api/gcal-events", mon)
    check("api_no_params_cache", got == {"enabled": True, "events": [{"id": "c"}]}, str(got))
    got = _serve("/api/gcal-events?from=2026-12-01T15%3A00%3A00.000Z&days=7", mon)
    check("api_range", got == {"enabled": True, "events": [{"id": "r"}]}
          and calls == [(datetime.datetime(2026, 12, 1, 15), 7)], str(got))
    got = _serve("/api/gcal-events?from=2026-12-01T15%3A00%3A00Z&days=40", mon)
    check("api_bad_days", got.get("status") == "error", str(got))

    def boom(start: datetime.datetime, days: int) -> list[dict]:
        raise RuntimeError("not authenticated")

    got = _serve("/api/gcal-events?from=2026-12-01T15%3A00%3A00Z&days=7", types.SimpleNamespace(fetch_range=boom))
    check("api_fetch_error", got.get("status") == "error", str(got))
    got = _serve("/api/gcal-events?from=2026-12-01T15%3A00%3A00Z&days=7", None)
    check("api_disabled", got == {"enabled": False, "events": []}, str(got))


def main() -> int:
    test_parse_range()
    test_fetch_range()
    test_poll_cache_has_meeting()
    test_api()
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
