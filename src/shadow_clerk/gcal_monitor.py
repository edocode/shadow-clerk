"""Shadow-clerk: Google Calendar 連携モニター

設定が有効な場合、Google Calendar のイベントを定期ポーリングし、
開始・終了時刻に応じて start_meeting / end_meeting コマンドを自動送信する。

依存: google-auth-oauthlib, google-api-python-client
  uv sync --extra gcal
"""
from __future__ import annotations
import datetime
import json
import logging
import os
import threading
from typing import Any, Callable, TypeVar

from shadow_clerk import DATA_DIR
from shadow_clerk._daemon_config import load_config, read_config_file, write_config_file
from shadow_clerk._daemon_constants import SESSION_FILE
from shadow_clerk._atomic_file import atomic_write_json
from shadow_clerk._transcript_name import TranscriptName, sanitize_meeting_name as _sanitize_name
from shadow_clerk.domain.meeting_switch import PendingSwitch, QuietRule

logger = logging.getLogger("shadow-clerk.gcal")

# Google Calendar API スコープ (読み取り専用)
_SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

# ポーリング間隔 (秒)
_POLL_INTERVAL = 60
# 取得に失敗したら、続けて _ERROR_RETRIES 回までは _ERROR_RETRY_SEC 秒で取り直す（開始トリガーを取りこぼさない）。
# それ以上続けば通常の間隔に戻す
_ERROR_RETRY_SEC = 10
_ERROR_RETRIES = 3
# 開始トリガーの判定の余裕。ポーリングは開始トリガーの時刻に起きるが、少し早く起きても送る
_TRIGGER_SLACK = datetime.timedelta(seconds=1)


def _retry_wait(failures: int) -> float:
    """取得に続けて failures 回失敗したあと、次に取りに行くまでの秒数"""
    return _ERROR_RETRY_SEC if failures <= _ERROR_RETRIES else _POLL_INTERVAL


def _buffer_seconds() -> int:
    """開始の何秒前に会議を始めるか。ダッシュボードで変えたら次のポーリングから効くよう毎回読む"""
    return max(int(load_config().get("gcal_buffer_seconds", 30)), 0)


def migrate_buffer_minutes() -> bool:
    """旧設定 gcal_buffer_minutes（分）を gcal_buffer_seconds（秒）へ移す。

    利用者が書いた値なので、黙って既定の 30 秒にしない。新しい設定が既にあればそちらを残し、旧設定だけ消す
    """
    config = read_config_file()
    if not config or "gcal_buffer_minutes" not in config:
        return False
    minutes = config.pop("gcal_buffer_minutes")
    if "gcal_buffer_seconds" not in config:
        try:
            config["gcal_buffer_seconds"] = max(int(minutes), 0) * 60
        except (TypeError, ValueError):
            logger.warning("gcal_buffer_minutes が数値でないため捨てます: %r", minutes)
    write_config_file(config)
    logger.info("gcal_buffer_minutes=%r を gcal_buffer_seconds=%r へ移しました", minutes, config.get("gcal_buffer_seconds"))
    return True

_T = TypeVar("_T")


def _get_credentials(credentials_file: str, token_file: str) -> Any:
    """OAuth2 認証情報を取得する。トークンがなければブラウザ認証フローを起動。"""
    try:
        from google.oauth2.credentials import Credentials
        from google_auth_oauthlib.flow import InstalledAppFlow
        from google.auth.transport.requests import Request
    except ImportError as e:
        raise ImportError(
            "Google Calendar 連携には google-auth-oauthlib と google-api-python-client が必要です。\n"
            "  uv sync --extra gcal"
        ) from e

    creds = None
    if os.path.exists(token_file):
        creds = Credentials.from_authorized_user_file(token_file, _SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(credentials_file, _SCOPES)
            creds = flow.run_local_server(port=0)
        with open(token_file, "w", encoding="utf-8") as f:
            f.write(creds.to_json())

    return creds


def _session_transcript() -> str | None:
    """SESSION_FILE にある現在の会議の transcript のパス。会議中でなければ None"""
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _session_is_meeting(path: str, meeting_name: str) -> bool:
    """会議セッションの transcript path が meeting_name（サニタイズ済み）の会議か"""
    parsed = TranscriptName.parse(os.path.basename(path))
    return parsed is not None and parsed.meeting_name == meeting_name


def _build_service(creds: Any) -> Any:
    from googleapiclient.discovery import build
    return build("calendar", "v3", credentials=creds)


def _list_events(service: Any, calendar_id: str, time_min: datetime.datetime,
                 time_max: datetime.datetime) -> list[dict]:
    """[time_min, time_max)（UTC naive）のイベントを繰り返しを展開して開始順に取得する"""
    result = service.events().list(
        calendarId=calendar_id,
        timeMin=time_min.isoformat() + "Z",
        timeMax=time_max.isoformat() + "Z",
        singleEvents=True,
        orderBy="startTime",
    ).execute()
    return result.get("items", [])


def _fetch_events(service: Any, calendar_id: str, now: datetime.datetime, lookahead_minutes: int = 120) -> list[dict]:
    """進行中〜今後 lookahead_minutes 分以内のイベントを取得する。
    進行中イベントを確実に含めるため time_min を 24 時間前に設定する。"""
    return _list_events(service, calendar_id, now - datetime.timedelta(hours=24),
                        now + datetime.timedelta(minutes=lookahead_minutes))


_RANGE_MAX_DAYS = 31


def parse_range(query: dict[str, list[str]]) -> tuple[datetime.datetime, int] | None:
    """/api/gcal-events の from（ISO 日時）/ days を UTC naive の開始と日数にする。両方なければ None。

    片方だけ・読めない・days が 1〜31 の外なら ValueError
    """
    if "from" not in query and "days" not in query:
        return None
    try:
        start = datetime.datetime.fromisoformat(query["from"][0])
        days = int(query["days"][0])
    except (KeyError, IndexError) as e:
        raise ValueError("from and days are both required") from e
    if not 1 <= days <= _RANGE_MAX_DAYS:
        raise ValueError(f"days must be 1-{_RANGE_MAX_DAYS}")
    if start.tzinfo is not None:
        start = start.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return start, days


def _extract_attendees(event: dict) -> list[str]:
    """イベントから参加予定者（表示名）を抽出する。

    - responseStatus == 'declined' は除外（明示的に辞退した人のみ）
    - resource（会議室など）は除外
    - 表示名優先、なければメールのローカル部のみ使用（@以降は記録しない）
    - 重複は除去、元の順序を保持
    """
    result: list[str] = []
    seen: set[str] = set()
    for a in event.get("attendees", []) or []:
        if a.get("responseStatus") == "declined":
            continue
        if a.get("resource"):
            continue
        name = (a.get("displayName") or "").strip()
        if not name:
            email = a.get("email") or ""
            name = email.split("@", 1)[0] if "@" in email else email
            name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        result.append(name)
    return result


def _parse_event_time(event_time: dict) -> datetime.datetime | None:
    """イベントの start/end 時刻を UTC-naive datetime に変換する"""
    if "dateTime" in event_time:
        dt_str = event_time["dateTime"]
        # タイムゾーンオフセットを除去して UTC naive にする
        try:
            dt = datetime.datetime.fromisoformat(dt_str)
            # offset-aware → UTC naive
            if dt.tzinfo is not None:
                st = dt.utctimetuple()
                dt = datetime.datetime(st[0], st[1], st[2], st[3], st[4], st[5])
            return dt
        except ValueError:
            return None
    return None  # 終日イベントはスキップ


def _view_times(view: dict) -> tuple[datetime.datetime | None, datetime.datetime | None]:
    """_event_view の start / end を UTC-naive にする（終日なら None）"""
    def parse(key: str) -> datetime.datetime | None:
        return _parse_event_time({"dateTime": view[key]}) if "T" in view.get(key, "") else None
    return parse("start"), parse("end")


def _event_view(event: dict, status: str) -> dict:
    """ダッシュボード向けのイベント表現。meeting は start_meeting が使う会議名"""
    start, end = event.get("start", {}), event.get("end", {})
    return {
        "id": event.get("id", ""),
        "summary": event.get("summary", ""),
        "start": start.get("dateTime", start.get("date", "")),
        "end": end.get("dateTime", end.get("date", "")),
        "status": status,
        "attendees": _extract_attendees(event),
        "meeting": _sanitize_name(event.get("summary") or "meeting"),
    }


PROCESSED_FILE = os.path.join(DATA_DIR, "gcal_processed.json")
_PROCESSED_VERSION = 1
_PROCESSED_KEEP = datetime.timedelta(days=1)


class GCalMonitor:
    """Google Calendar を定期ポーリングして meeting コマンドを自動送信するスレッド"""

    def __init__(self, config: dict[str, Any], recorder: Any = None,
                 on_switch_change: Callable[[PendingSwitch | None], None] | None = None) -> None:
        self._config = config
        self._recorder = recorder
        self._on_switch_change = on_switch_change
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # _processed・切り替え待ち・_mark を守る。recorder の transcript_lock より先に取る
        self._lock = threading.RLock()
        # 次の予定へ切り替える確認待ち（1 つだけ）
        self._pending: PendingSwitch | None = None
        # 処理済みイベント ID のセット {event_id: "started" | "ended" | "skipped"}
        self._processed: dict[str, str] = {}
        # event_id -> イベント終了時刻 (UTC naive ISO)。掃除用に processed と一緒に永続化する
        self._ends: dict[str, str] = {}
        self._load_processed()
        # 直近ポーリング結果キャッシュ (ダッシュボード表示用)
        self._last_events: list[dict] = []
        # 範囲取得（今後の予定）用。_run の認証成功で入る
        self._creds: Any = None
        self._calendar_id = "primary"

    def _load_processed(self) -> None:
        """再起動後に終了済み会議へ start_meeting を再送しないよう、処理済み状態を読み戻す。

        ファイル破損時は警告して空で始める。壊れたファイルは最初の状態変更で
        上書きされるまで触らない（リネーム退避はしない）。
        """
        try:
            with open(PROCESSED_FILE, encoding="utf-8") as f:
                events = json.load(f)["events"]
            loaded = {k: (v["state"], v["end"]) for k, v in events.items()
                      if v["state"] in ("started", "ended", "skipped")}
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning("処理済みイベントファイルを読めないため空で開始: %s (%s)", PROCESSED_FILE, e)
            return
        self._processed = {k: st for k, (st, _) in loaded.items()}
        self._ends = {k: end for k, (_, end) in loaded.items()}
        # 旧版は連続した会議で前の予定を started のまま残した。進行中の会議は 1 つなので、終了が最も遅いものだけ残す
        if len(started := [k for k, st in self._processed.items() if st == "started"]) > 1:
            latest = max(started, key=lambda k: self._ends[k])
            self._processed.update({k: "ended" for k in started if k != latest})
        self._prune_processed(datetime.datetime.utcnow())

    def _prune_processed(self, now_utc: datetime.datetime) -> None:
        """終了から1日以上経ったエントリを捨てる（終了時刻不明のものも捨てる）"""
        def fresh(eid: str) -> bool:
            try:
                return datetime.datetime.fromisoformat(self._ends[eid]) > now_utc - _PROCESSED_KEEP
            except (KeyError, ValueError):
                return False
        self._processed = {k: v for k, v in self._processed.items() if fresh(k)}
        self._ends = {k: v for k, v in self._ends.items() if k in self._processed}

    def _mark(self, event_id: str, state: str, end_dt: datetime.datetime) -> None:
        """イベントの処理状態を記録し、変更をファイルへ保存する"""
        self._processed[event_id] = state
        self._ends[event_id] = end_dt.isoformat()
        self._last_events = [{**v, "status": state} if v.get("id") == event_id else v
                             for v in self._last_events]
        self._prune_processed(datetime.datetime.utcnow())
        body = {"version": _PROCESSED_VERSION, "events": {
            k: {"state": v, "end": self._ends[k]} for k, v in self._processed.items()}}
        try:
            atomic_write_json(PROCESSED_FILE, body, ".gcal_processed-")
        except OSError as e:
            logger.warning("処理済みイベントを保存できません: %s", e)

    def get_upcoming_events(self) -> list[dict]:
        """ダッシュボード向けに直近イベント情報を返す"""
        return self._last_events

    def fetch_range(self, start_utc: datetime.datetime, days: int) -> list[dict]:
        """[start_utc, start_utc+days) の時刻付きイベントをその場で取得する（終日は除く）。

        ポーリングスレッドの service は共有しない（スレッド安全でないため毎回作る）。認証前は RuntimeError
        """
        if self._creds is None:
            raise RuntimeError("Google Calendar is not authenticated yet")
        events = _list_events(_build_service(self._creds), self._calendar_id,
                              start_utc, start_utc + datetime.timedelta(days=days))
        return [_event_view(e, self._processed.get(e.get("id", ""), "pending"))
                for e in events if "dateTime" in e.get("start", {})]

    def _find_ongoing_event(self, lead_sec: int | None = None) -> dict | None:
        """現在時刻に進行中のイベントを返す（_last_events から）。

        lead_sec を渡すのは参加予定者用: 会議は開始 buffer 秒前に始まるので、その時点から進行中とみなし、
        前の会議と重なれば開始の遅いほう（これから始まる会議）を返す。
        渡さないのは会議名用: 実際に始まっている予定の最初のもの（開始前の予定の名前を付けない）
        """
        now_utc = datetime.datetime.utcnow()
        lead = datetime.timedelta(seconds=lead_sec or 0)
        found: tuple[datetime.datetime, dict] | None = None
        for event in self._last_events:
            start_dt, end_dt = _view_times(event)
            if not (start_dt and end_dt and start_dt - lead <= now_utc < end_dt):
                continue
            if lead_sec is None:
                return event
            if found is None or start_dt > found[0]:
                found = (start_dt, event)
        return found[1] if found else None

    def _find_event(self, event_id: str) -> dict | None:
        return next((e for e in self._last_events if e.get("id") == event_id), None)

    def get_event_attendees(self, event_id: str) -> list[str]:
        """予定 event_id の参加予定者。予定が無ければ空リスト"""
        event = self._find_event(event_id)
        return list(event.get("attendees") or []) if event else []

    def pending_switch(self) -> PendingSwitch | None:
        return self._pending

    def _notifying(self, fn: Callable[[], _T]) -> _T:
        """fn を _lock の中で実行し、切り替え待ちが変わったらロックの外で on_switch_change に知らせる"""
        with self._lock:
            before = self._pending
            result = fn()
            after = self._pending
        if after != before and self._on_switch_change:
            self._on_switch_change(after)
        return result

    def accept_switch(self) -> bool:
        """切り替え待ちがあれば今すぐ切り替えて True"""
        def run() -> bool:
            if self._pending is None:
                return False
            self._switch(self._pending, datetime.datetime.utcnow())
            return True
        return self._notifying(run)

    def defer_switch(self) -> bool:
        """切り替え待ちがあれば deferred（確認を止める。文字数判定の自動切り替えは続く）にして True"""
        def run() -> bool:
            if self._pending is None:
                return False
            self._pending = self._pending.defer()
            return True
        return self._notifying(run)

    def claim(self, event_id: str) -> bool:
        """予定から会議を始めたとき、その予定を開始済みにする（予定の開始時刻に二重に始めない）。知らない予定なら False。

        開始済みの予定なら何もしない——gcal 自身が始めた会議（_open_meeting）は記録を済ませてから
        recorder を呼び、recorder がここへ戻ってくる
        """
        def run() -> bool:
            if self._processed.get(event_id) == "started":
                return True
            if (event := self._find_event(event_id)) is None:
                return False
            now_utc = datetime.datetime.utcnow()
            self._begin(event_id, _view_times(event)[1] or now_utc, now_utc)
            logger.info("会議開始 (予定を選んで開始): %s (%s)", event.get("summary", ""), event_id)
            return True
        return self._notifying(run)

    def release(self, meeting: str | None = None) -> str | None:
        """利用者が会議を終えた（meeting=None）・予定を選ばずに meeting を始めた: 前の予定と今の会議の結び付きを切る。

        切らないと、予定の終了時刻（やカレンダーからの削除）で、関係のない今の会議を終えてしまう。
        meeting が進行中の予定と同じ名前なら、その予定の会議とみなして結び直し、
        その ID を返す（参加予定者もその予定から取らせるため）。gcal 自身の end_meeting でも通る
        """
        def run() -> str | None:
            now_utc = datetime.datetime.utcnow()
            for event in self._last_events if meeting else []:
                start_dt, end_dt = _view_times(event)
                if start_dt and end_dt and start_dt <= now_utc < end_dt \
                        and event["meeting"] == meeting:
                    self._begin(event["id"], end_dt, now_utc)
                    return event["id"]
            self._end_started(now_utc)
            return None
        return self._notifying(run)

    def _end_started(self, now_utc: datetime.datetime, keep: str = "") -> None:
        """開始済みの予定（keep を除く）を ended にする"""
        for eid in [k for k, v in self._processed.items() if v == "started" and k != keep]:
            self._mark(eid, "ended", self._end_of(eid) or now_utc)

    def _end_of(self, event_id: str) -> datetime.datetime | None:
        try:
            return datetime.datetime.fromisoformat(self._ends[event_id])
        except (KeyError, ValueError):
            return None

    def _begin(self, event_id: str, end_dt: datetime.datetime, now_utc: datetime.datetime) -> None:
        """予定 event_id の会議が始まったと記録する。

        前の会議の予定（started）は ended、開始時刻を過ぎた未処理の別の予定は skipped にし
        （あとで元の予定へ戻す確認を出さない）、切り替え待ちを捨てる。これから始まる予定はそのまま
        """
        self._end_started(now_utc, keep=event_id)
        for view in list(self._last_events):
            eid = view.get("id", "")
            start_dt, view_end = _view_times(view)
            if (eid != event_id and eid not in self._processed and start_dt and view_end
                    and start_dt <= now_utc):
                self._mark(eid, "skipped", view_end)
                logger.info("重なる予定をスキップ: %s (%s)", view.get("summary", ""), eid)
        self._mark(event_id, "started", end_dt)
        self._pending = None

    def _switch(self, pending: PendingSwitch, now_utc: datetime.datetime) -> None:
        self._begin(pending.event_id, _parse_event_time({"dateTime": pending.end}) or now_utc, now_utc)
        self._open_meeting(pending.meeting, pending.event_id, switch=True)
        logger.info("次の会議へ切り替え: %s (%s)", pending.summary, pending.event_id)

    @staticmethod
    def _is_quiet(path: str | None) -> bool:
        """現在の会議の直近の発話が少ないか（会議中でなければ True）。transcript の時刻はローカル"""
        return path is None or QuietRule.from_config(load_config()).is_quiet(path, datetime.datetime.now())

    def get_ongoing_event_name(self) -> str | None:
        """現在時刻に進行中のイベントがあればサニタイズ済みの名前を返す。なければ None。"""
        event = self._find_ongoing_event()
        if event is None:
            return None
        return _sanitize_name(event.get("summary", "meeting"))

    def get_ongoing_event_attendees(self) -> list[str]:
        """現在進行中のイベントの参加予定者リストを返す。進行中イベントがなければ空リスト。

        開始 buffer 秒前から、これから始まる予定を進行中とみなす（予定 ID の無い開始が予定の直前に来たとき用）
        """
        event = self._find_ongoing_event(_buffer_seconds())
        if event is None:
            return []
        return list(event.get("attendees") or [])

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run, name="gcal-monitor", daemon=True
        )
        self._thread.start()
        logger.info("Google Calendar モニター起動")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        logger.info("Google Calendar モニター停止")

    def _open_meeting(self, meeting: str, event_id: str, switch: bool = False) -> None:
        """予定 event_id の会議を始める（switch なら前の会議を閉じてから）。

        event_id を渡すのは参加予定者をその予定から取らせるため——渡さないと recorder は
        「いま進行中の予定」から取り、開始前のバッファ中は前の予定の参加者が入る。
        _begin を済ませてから呼ぶこと（recorder の claim が二重に記録しないように）
        """
        if self._recorder is None:
            logger.warning("gcal 会議開始失敗: recorder 未初期化")
            return
        logger.info("gcal 会議%s: %s (%s)", "切り替え" if switch else "開始", meeting, event_id)
        (self._recorder.switch_meeting if switch else self._recorder.start_meeting)(
            _sanitize_name(meeting), event_id=event_id)

    def _send_command(self, cmd: str) -> None:
        if self._recorder is None:
            logger.warning("gcal コマンド送信失敗: recorder 未初期化")
            return
        logger.info("gcal コマンド送信: %s", cmd)
        self._recorder._execute_command(cmd)

    def _run(self) -> None:
        credentials_file = self._config.get("gcal_credentials_file")
        if not credentials_file:
            logger.error("gcal_credentials_file が設定されていません")
            return

        credentials_file = os.path.expanduser(credentials_file)
        token_file = self._config.get("gcal_token_file") or os.path.join(DATA_DIR, "gcal_token.json")
        token_file = os.path.expanduser(token_file)
        calendar_id = self._config.get("gcal_calendar_id", "primary")
        end_buffer_min = int(self._config.get("gcal_end_buffer_minutes", 1))

        try:
            creds = _get_credentials(credentials_file, token_file)
            service = _build_service(creds)
        except Exception as e:
            logger.error("Google Calendar 認証失敗: %s", e)
            return
        self._creds, self._calendar_id = creds, calendar_id

        failures = 0
        while not self._stop_event.is_set():
            try:
                wait = self._poll(service, calendar_id, end_buffer_min)
                failures = 0
            except Exception as e:
                failures += 1
                wait = _retry_wait(failures)
                logger.warning("gcal ポーリングエラー (%d 回目、%d 秒後に再試行): %s", failures, wait, e)
            self._stop_event.wait(wait)

    def _poll(self, service: Any, calendar_id: str, end_buffer_min: int) -> float:
        """1 回ポーリングし、次に起きるまでの秒数を返す"""
        now_utc = datetime.datetime.utcnow()
        # 本日の全予定を表示するため time_max を今日の終わり（UTC翌日0時）まで拡張
        today_start_utc = datetime.datetime(now_utc.year, now_utc.month, now_utc.day)
        end_of_today_utc = today_start_utc + datetime.timedelta(days=1)
        lookahead_minutes = max(120, int((end_of_today_utc - now_utc).total_seconds() / 60))
        events = _fetch_events(service, calendar_id, now_utc, lookahead_minutes)
        wake = self._notifying(lambda: self._process(events, now_utc, today_start_utc, end_buffer_min))
        return max((wake - datetime.datetime.utcnow()).total_seconds(), 1.0)

    def _process(self, events: list[dict], now_utc: datetime.datetime, today_start_utc: datetime.datetime,
                 end_buffer_min: int) -> datetime.datetime:
        """予定を処理し、次に起きる時刻を返す。開始トリガーが次回ポーリングより前に来るなら、その時刻に起きて
        開始の buffer 秒前ちょうどに送る"""
        next_poll = now_utc + datetime.timedelta(seconds=_POLL_INTERVAL)
        wake = next_poll
        buffer = datetime.timedelta(seconds=_buffer_seconds())
        due = now_utc + _TRIGGER_SLACK
        # ダッシュボード向けキャッシュ更新
        # 本日の全イベント（開始済み含む）＋未来・処理済みを保持
        self._last_events = [
            _event_view(e, self._processed.get(e.get("id", ""), "pending"))
            for e in events
            if (
                (end_t := _parse_event_time(e.get("end", {}))) is None  # 終日イベント
                or end_t >= now_utc  # 進行中 or 未来
                or e.get("id", "") in self._processed  # 処理済み（ended など）
                or (  # 本日開始済みの過去イベント
                    (st := _parse_event_time(e.get("start", {}))) is not None
                    and st >= today_start_utc
                )
            )
        ]
        self._drop_stale_pending(events, now_utc)

        for event in events:
            event_id = event.get("id", "")
            start_dt = _parse_event_time(event.get("start", {}))
            end_dt = _parse_event_time(event.get("end", {}))
            if start_dt is None or end_dt is None or event_id in self._processed:
                continue  # 終日イベント・処理済み
            # 「開始 buffer 秒前」を過ぎたか、すでに進行中なら開始トリガー。次回ポーリングまでに来るならその時刻に起きる
            trigger_start = start_dt - buffer
            if due < trigger_start < wake:
                wake = trigger_start
            is_upcoming = trigger_start <= due and now_utc <= start_dt
            is_ongoing = start_dt <= now_utc < end_dt
            if not (is_upcoming or is_ongoing):
                continue
            summary = event.get("summary", "meeting")
            sanitized = _sanitize_name(summary)
            if (path := _session_transcript()) is None:
                self._begin(event_id, end_dt, now_utc)
                self._open_meeting(sanitized, event_id)
                logger.info("会議開始検出 (%s): %s (%s)", "進行中" if is_ongoing else "予定", summary, event_id)
            elif _session_is_meeting(path, sanitized) and not any(
                    st == "started" and (prev_end := self._end_of(eid)) and prev_end <= start_dt
                    for eid, st in self._processed.items()):
                # デーモン再起動でセッションが復元済み: 二重に transcript を作らない。
                # 前の予定が始めた会議なら、同じ名前でも続けて開かれる別の回なので切り替える
                self._begin(event_id, end_dt, now_utc)
                logger.info("会議開始検出 (セッション継続中のため送信なし): %s (%s)", summary, event_id)
            else:
                self._offer_switch(event, start_dt, end_dt)

        if self._pending is not None and self._is_quiet(_session_transcript()):
            self._switch(self._pending, now_utc)

        # 終了トリガー: end_dt + end_buffer_min を過ぎたら end_meeting。直近の発話が多ければ次回に延期
        for event in events:
            event_id = event.get("id", "")
            end_dt = _parse_event_time(event.get("end", {}))
            if end_dt is None or self._processed.get(event_id) != "started":
                continue
            trigger_end = end_dt + datetime.timedelta(minutes=end_buffer_min)
            if not (now_utc <= trigger_end <= next_poll or end_dt <= now_utc):
                continue
            summary = event.get("summary", "meeting")
            if not self._is_quiet(_session_transcript()):
                logger.info("会議終了延期（会話継続中）: %s (%s)", summary, event_id)
                continue
            self._send_command("end_meeting")
            self._mark(event_id, "ended", end_dt)
            logger.info("会議終了検出: %s (%s)", summary, event_id)

        # 開始済みの予定がカレンダーから消えた（削除・離れた日時への移動）: 終了トリガーが
        # 二度と来ないので、ここで会議を終える。消えたまま録音を会議ファイルに続け、
        # 自動要約も走らないのを防ぐ。取得に失敗した回は _run が _poll ごと中断するため
        # ここには来ない（空の events を「全部消えた」と誤解しない）
        present = {e.get("id", "") for e in events}
        for event_id in [k for k, v in self._processed.items() if v == "started" and k not in present]:
            if not self._is_quiet(_session_transcript()):
                logger.info("会議終了延期（予定は消えたが会話継続中）: %s", event_id)
                continue
            end_dt = self._end_of(event_id) or now_utc
            self._send_command("end_meeting")
            self._mark(event_id, "ended", end_dt)
            logger.info("会議終了 (予定がカレンダーから消えた): %s", event_id)

        self._prune_processed(now_utc)
        return wake

    def _drop_stale_pending(self, events: list[dict], now_utc: datetime.datetime) -> None:
        """切り替え待ちの予定がカレンダーから消えた・終了時刻を過ぎたら待ちを捨てる"""
        if (pending := self._pending) is None:
            return
        event = next((e for e in events if e.get("id", "") == pending.event_id), None)
        end_dt = _parse_event_time(event.get("end", {})) if event else None
        if event is None:
            self._pending = None
            logger.info("切り替え待ちの予定がカレンダーから消えた: %s", pending.event_id)
        elif end_dt is not None and now_utc >= end_dt:
            self._mark(pending.event_id, "ended", end_dt)  # 始めずに終わった予定
            self._pending = None
            logger.info("切り替え待ちのまま予定が終わった: %s (%s)", pending.summary, pending.event_id)

    def _offer_switch(self, event: dict, start_dt: datetime.datetime, end_dt: datetime.datetime) -> None:
        """別の会議の最中に予定 event の開始トリガーが来た: 切り替え待ちに入る。

        待ちが既にあれば後に始まる方を残し、もう一方は skipped にする
        """
        event_id = event.get("id", "")
        if (pending := self._pending) is not None:
            if pending.event_id == event_id:
                return
            if (_parse_event_time({"dateTime": pending.start}) or start_dt) >= start_dt:
                self._mark(event_id, "skipped", end_dt)
                logger.info("切り替え待ちの予定のほうが後に始まるためスキップ: %s", event_id)
                return
            self._mark(pending.event_id, "skipped",
                       _parse_event_time({"dateTime": pending.end}) or end_dt)
            logger.info("切り替え待ちを後に始まる予定で置き換え: %s -> %s", pending.event_id, event_id)
        view = _event_view(event, "pending")
        self._pending = PendingSwitch(event_id, view["meeting"], view["summary"], view["start"], view["end"])
        logger.info("切り替え待ち (前の会議が継続中): %s (%s)", view["summary"], event_id)


def run_auth(credentials_file: str, token_file: str | None = None) -> Any:
    """OAuth 認証フローを実行してトークンを保存する (clerk-util gcal-auth 用)"""
    token_file = token_file or os.path.join(DATA_DIR, "gcal_token.json")
    credentials_file = os.path.expanduser(credentials_file)
    token_file = os.path.expanduser(token_file)
    creds = _get_credentials(credentials_file, token_file)
    print(f"認証完了。トークンを保存しました: {token_file}")
    return creds
