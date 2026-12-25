"""shadow-clerk domain: 会議切り替えの判定（QuietRule / PendingSwitch）"""
from __future__ import annotations

import datetime
import os
from dataclasses import asdict, dataclass, replace

from shadow_clerk.domain.meeting_session import meeting_start_time
from shadow_clerk.domain.transcript_line import TranscriptLine

_CHUNK = 64 * 1024
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"


def _line_time(line: str) -> tuple[datetime.datetime, TranscriptLine] | None:
    tl = TranscriptLine.parse(line)
    if tl is None:
        return None
    try:
        return datetime.datetime.strptime(tl.timestamp, _TS_FORMAT), tl
    except ValueError:
        return None


def _int_or(value: object, default: int) -> int:
    try:
        return int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class QuietRule:
    """直近 window_minutes 分の発話が max_chars 文字以下なら「静か」とみなす。"""

    window_minutes: int
    max_chars: int

    @classmethod
    def from_config(cls, config: dict) -> QuietRule:
        return cls(
            _int_or(config.get("gcal_switch_window_minutes"), 3),
            _int_or(config.get("gcal_switch_max_chars"), 30),
        )

    def _tail_lines(self, path: str, cutoff: datetime.datetime) -> list[str]:
        """末尾から遡り、cutoff より古い行に当たるまでの行を返す。"""
        try:
            f = open(path, "rb")
        except OSError:
            return []
        with f:
            pos = f.seek(0, os.SEEK_END)
            buf = b""
            while True:
                step = min(_CHUNK, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
                lines = buf.decode("utf-8", errors="replace").split("\n")
                if pos > 0:
                    lines = lines[1:]  # 先頭は途中で切れている可能性がある
                if pos == 0 or any(
                    (lt := _line_time(ln)) is not None and lt[0] < cutoff for ln in lines
                ):
                    return lines

    def recent_chars(self, path: str, now: datetime.datetime) -> int:
        cutoff = now - datetime.timedelta(minutes=self.window_minutes)
        total = 0
        for ln in self._tail_lines(path, cutoff):
            if (lt := _line_time(ln)) is not None and lt[0] >= cutoff:
                total += len(lt[1].text)
        return total

    def _just_started(self, path: str, now: datetime.datetime) -> bool:
        """会議が始まって window_minutes（最低 1 分）たっていないか。まだ話していないだけで、終わったのではない"""
        since = now - datetime.timedelta(minutes=max(self.window_minutes, 1))
        return any((at := meeting_start_time(ln)) is not None and at > since for ln in self._tail_lines(path, since))

    def is_quiet(self, path: str, now: datetime.datetime) -> bool:
        return self.recent_chars(path, now) <= self.max_chars and not self._just_started(path, now)


@dataclass(frozen=True)
class PendingSwitch:
    """次のカレンダー会議へ切り替える確認待ちの状態。"""

    event_id: str
    meeting: str
    summary: str
    start: str
    end: str
    deferred: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    def defer(self) -> PendingSwitch:
        return replace(self, deferred=True)
