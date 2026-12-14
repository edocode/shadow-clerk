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
import time
from typing import Any

from shadow_clerk import DATA_DIR
from shadow_clerk._daemon_constants import SESSION_FILE
from shadow_clerk._atomic_file import atomic_write_json
from shadow_clerk._transcript_name import TranscriptName, sanitize_meeting_name as _sanitize_name

logger = logging.getLogger("shadow-clerk.gcal")

# Google Calendar API スコープ (読み取り専用)
_SCOPES = ["https://www.googleapis.com/auth/calendar.readonly"]

# ポーリング間隔 (秒)
_POLL_INTERVAL = 60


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


def _session_is_meeting(meeting_name: str) -> bool:
    """SESSION_FILE の会議セッションが meeting_name（サニタイズ済み）の会議か。読めなければ False。"""
    try:
        with open(SESSION_FILE, encoding="utf-8") as f:
            path = f.read().strip()
    except OSError:
        return False
    parsed = TranscriptName.parse(os.path.basename(path)) if path else None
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

    def __init__(self, config: dict[str, Any], recorder: Any = None) -> None:
        self._config = config
        self._recorder = recorder
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        # 処理済みイベント ID のセット {event_id: "started" | "ended"}
        self._processed: dict[str, str] = {}
        # event_id -> イベント終了時刻 (UTC naive ISO)。掃除用に processed と一緒に永続化する
        self._ends: dict[str, str] = {}
        self._load_processed()
        # 直近ポーリング結果キャッシュ (ダッシュボード表示用)
        self._last_events: list[dict] = []
        # 範囲取得（今後の予定）用。_run の認証成功で入る
        self._creds: Any = None
        self._calendar_id = "primary"
        # 開始の何秒前に start_meeting を送るか。進行中の判定もこの分だけ前倒しする
        self._buffer_sec = max(int(config.get("gcal_buffer_seconds", 30)), 0)

    def _load_processed(self) -> None:
        """再起動後に終了済み会議へ start_meeting を再送しないよう、処理済み状態を読み戻す。

        ファイル破損時は警告して空で始める。壊れたファイルは最初の状態変更で
        上書きされるまで触らない（リネーム退避はしない）。
        """
        try:
            with open(PROCESSED_FILE, encoding="utf-8") as f:
                events = json.load(f)["events"]
            loaded = {k: (v["state"], v["end"]) for k, v in events.items()
                      if v["state"] in ("started", "ended")}
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.warning("処理済みイベントファイルを読めないため空で開始: %s (%s)", PROCESSED_FILE, e)
            return
        self._processed = {k: st for k, (st, _) in loaded.items()}
        self._ends = {k: end for k, (_, end) in loaded.items()}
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

    def _find_ongoing_event(self) -> dict | None:
        """現在時刻に進行中のイベントを返す（_last_events から）。

        start_meeting は開始 buffer 秒前に送るので、その時点から進行中とみなす。
        back-to-back で前の会議がまだ終わっていなければ、開始の遅いほう（これから始まる会議）を返す
        """
        now_utc = datetime.datetime.utcnow()
        lead = datetime.timedelta(seconds=self._buffer_sec)
        found: tuple[datetime.datetime, dict] | None = None
        for event in self._last_events:
            try:
                start_dt = _parse_event_time({"dateTime": event["start"]}) if "T" in event.get("start", "") else None
                end_dt = _parse_event_time({"dateTime": event["end"]}) if "T" in event.get("end", "") else None
            except Exception:
                continue
            if start_dt and end_dt and start_dt - lead <= now_utc < end_dt and (found is None or start_dt > found[0]):
                found = (start_dt, event)
        return found[1] if found else None

    def get_ongoing_event_name(self) -> str | None:
        """現在時刻に進行中のイベントがあればサニタイズ済みの名前を返す。なければ None。"""
        event = self._find_ongoing_event()
        if event is None:
            return None
        return _sanitize_name(event.get("summary", "meeting"))

    def get_ongoing_event_attendees(self) -> list[str]:
        """現在進行中のイベントの参加予定者リストを返す。進行中イベントがなければ空リスト。"""
        event = self._find_ongoing_event()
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

    def _has_recent_speech(self, silence_seconds: float = 3.0) -> bool:
        """直近 silence_seconds 秒以内に VAD が音声を検出していれば True。"""
        if self._recorder is None:
            return False
        last = getattr(self._recorder, "last_in_speech_time", 0.0)
        return last > 0 and time.time() - last < silence_seconds

    def _wait_for_silence(self, total_sec: int = 20, min_trailing_sec: int = 15) -> bool:
        """total_sec 秒間 1 秒おきに音声を確認し、末尾の連続無音が min_trailing_sec 秒以上なら True を返す。
        デーモン停止要求があれば即 True を返す（切り替えを進める）。
        """
        samples: list[bool] = []  # True = 無音
        for _ in range(total_sec):
            if self._stop_event.wait(1.0):
                return True
            samples.append(not self._has_recent_speech())
        trailing = 0
        for s in reversed(samples):
            if s:
                trailing += 1
            else:
                break
        return trailing >= min_trailing_sec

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

        while not self._stop_event.is_set():
            wait = _POLL_INTERVAL
            try:
                wait = self._poll(service, calendar_id, end_buffer_min)
            except Exception as e:
                logger.warning("gcal ポーリングエラー: %s", e)
            self._stop_event.wait(wait)

    def _another_meeting_ongoing(self, events: list, exclude_id: str,
                                 now_utc: datetime.datetime, end_buffer_min: int) -> bool:
        """exclude_id 以外に「start_meeting 送信済みで終了時刻が未来」のイベントがあるか。

        start_meeting は開始 buffer 秒前に先行送信されるため、開始時刻ではなく
        「started 済みか」で判定する（現在のセッションはそのイベントのもの）。
        """
        for e in events:
            eid = e.get("id", "")
            if eid == exclude_id or self._processed.get(eid) != "started":
                continue
            en = _parse_event_time(e.get("end", {}))
            if en is not None and now_utc < en + datetime.timedelta(minutes=end_buffer_min):
                return True
        return False

    def _poll(self, service: Any, calendar_id: str, end_buffer_min: int) -> float:
        """1 回ポーリングし、次に起きるまでの秒数を返す。

        開始トリガーが次回ポーリングより前に来るなら、その時刻に起きて開始の buffer 秒前ちょうどに送る
        """
        now_utc = datetime.datetime.utcnow()
        next_poll = now_utc + datetime.timedelta(seconds=_POLL_INTERVAL)
        wake = next_poll
        # 本日の全予定を表示するため time_max を今日の終わり（UTC翌日0時）まで拡張
        today_start_utc = datetime.datetime(now_utc.year, now_utc.month, now_utc.day)
        end_of_today_utc = today_start_utc + datetime.timedelta(days=1)
        lookahead_minutes = max(120, int((end_of_today_utc - now_utc).total_seconds() / 60))
        events = _fetch_events(service, calendar_id, now_utc, lookahead_minutes)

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

        for event in events:
            event_id = event.get("id", "")
            summary = event.get("summary", "meeting")
            sanitized = _sanitize_name(summary)

            start_dt = _parse_event_time(event.get("start", {}))
            end_dt = _parse_event_time(event.get("end", {}))

            if start_dt is None or end_dt is None:
                continue  # 終日イベントはスキップ

            # 「開始 buffer 秒前」を過ぎたら start_meeting。次回ポーリングまでに来るならその時刻に起きる
            # また、すでに進行中 (start_dt <= now < end_dt) で未処理なら即 start_meeting
            trigger_start = start_dt - datetime.timedelta(seconds=self._buffer_sec)
            pending = self._processed.get(event_id) not in ("started", "ended")
            if pending and now_utc < trigger_start < wake:
                wake = trigger_start
            is_upcoming = trigger_start <= now_utc <= start_dt
            is_ongoing = start_dt <= now_utc < end_dt
            if (is_upcoming or is_ongoing) and pending:
                # 別の会議が started 状態のまま継続中なら、会話が途切れるまで待つ
                if self._another_meeting_ongoing(events, event_id, now_utc, end_buffer_min):
                    if not self._wait_for_silence():
                        logger.info("会議開始延期（前の会議の会話が継続中）: %s (%s)", summary, event_id)
                        continue
                if _session_is_meeting(sanitized):
                    # デーモン再起動でセッションが復元済み: 二重に transcript を作らない
                    self._mark(event_id, "started", end_dt)
                    logger.info("会議開始検出 (セッション継続中のため送信なし): %s (%s)", summary, event_id)
                else:
                    self._send_command(f"start_meeting {sanitized}")
                    self._mark(event_id, "started", end_dt)
                    logger.info("会議開始検出 (%s): %s (%s)", "進行中" if is_ongoing else "予定", summary, event_id)

            # 終了トリガー: end_dt を過ぎたら end_meeting を試みる
            # ただし直近1分間に会話があれば延期（次回ポーリングで再チェック）
            trigger_end = end_dt + datetime.timedelta(minutes=end_buffer_min)
            if (now_utc <= trigger_end <= next_poll or end_dt <= now_utc <= trigger_end or now_utc > trigger_end):
                if self._processed.get(event_id) == "started":
                    if self._another_meeting_ongoing(events, event_id, now_utc, end_buffer_min):
                        # back-to-back 会議: 後続会議の start_meeting で現在のセッションは
                        # 既に切り替わっている。引数なし end_meeting を送ると後続会議の
                        # セッションを誤終了させるため、送信せず ended 扱いにする
                        self._mark(event_id, "ended", end_dt)
                        logger.info("会議終了 (後続会議が進行中のため end_meeting 送信なし): %s (%s)",
                                    summary, event_id)
                    elif not self._wait_for_silence():
                        logger.info("会議終了延期（会話継続中）: %s (%s)", summary, event_id)
                    else:
                        self._send_command("end_meeting")
                        self._mark(event_id, "ended", end_dt)
                        logger.info("会議終了検出: %s (%s)", summary, event_id)

        # 開始済みの予定がカレンダーから消えた（削除・離れた日時への移動）: 終了トリガーが
        # 二度と来ないので、ここで会議を終える。消えたまま録音を会議ファイルに続け、
        # 自動要約も走らないのを防ぐ。取得に失敗した回は _run が _poll ごと中断するため
        # ここには来ない（空の events を「全部消えた」と誤解しない）
        present = {e.get("id", "") for e in events}
        for event_id in [k for k, v in self._processed.items() if v == "started" and k not in present]:
            # back-to-back で次の会議が始まっていればセッションはもう切り替わっている
            if not self._another_meeting_ongoing(events, event_id, now_utc, end_buffer_min):
                self._send_command("end_meeting")
            try:
                end_dt = datetime.datetime.fromisoformat(self._ends[event_id])
            except (KeyError, ValueError):
                end_dt = now_utc
            self._mark(event_id, "ended", end_dt)
            logger.info("会議終了 (予定がカレンダーから消えた): %s", event_id)

        self._prune_processed(now_utc)
        return max((wake - datetime.datetime.utcnow()).total_seconds(), 1.0)


def run_auth(credentials_file: str, token_file: str | None = None) -> Any:
    """OAuth 認証フローを実行してトークンを保存する (clerk-util gcal-auth 用)"""
    token_file = token_file or os.path.join(DATA_DIR, "gcal_token.json")
    credentials_file = os.path.expanduser(credentials_file)
    token_file = os.path.expanduser(token_file)
    creds = _get_credentials(credentials_file, token_file)
    print(f"認証完了。トークンを保存しました: {token_file}")
    return creds
