"""shadow-clerk domain: MeetingSession バリューオブジェクト"""
from __future__ import annotations

import datetime
import os
from dataclasses import dataclass, replace

from shadow_clerk._transcript_name import TranscriptName

# 会議ファイルの区切り行。録音中の会議も、後から切り出した会議も同じ形で書く
MEETING_END_MARKER = "--- 会議終了 ---\n"


def meeting_start_marker(started_at: datetime.datetime) -> str:
    return f"--- 会議開始 {started_at.strftime('%Y-%m-%d %H:%M')} ---\n"


def meeting_start_time(line: str) -> datetime.datetime | None:
    """会議開始の区切り行の時刻（分まで）。区切り行でなければ None"""
    try:
        return datetime.datetime.strptime(line.strip(), "--- 会議開始 %Y-%m-%d %H:%M ---")
    except ValueError:
        return None


@dataclass(frozen=True)
class MeetingSession:
    """進行中または完了した会議セッションを表すバリューオブジェクト。

    現在のコードでは output_path (str) + SESSION_FILE の有無で会議状態を管理しているが、
    このオブジェクトはその状態を型安全に表現する。
    """

    transcript_name: TranscriptName
    file_path: str
    started_at: datetime.datetime
    ended_at: datetime.datetime | None = None
    #: この回だけの AI 分析の指定（開始モーダル・clerk-practice）。None なら会議ごとの設定に従う
    analyze: bool | None = None

    @property
    def is_active(self) -> bool:
        """会議が進行中かどうか。"""
        return self.ended_at is None

    @classmethod
    def start(cls, file_path: str, started_at: datetime.datetime | None = None,
              analyze: bool | None = None) -> MeetingSession:
        """ファイルパスから MeetingSession（開始状態）を生成する。"""
        name = TranscriptName.parse(os.path.basename(file_path))
        if name is None:
            raise ValueError(f"transcript ファイル名として解釈できません: {file_path!r}")
        return cls(
            transcript_name=name,
            file_path=file_path,
            started_at=started_at or datetime.datetime.now(),
            analyze=analyze,
        )

    def end(self, ended_at: datetime.datetime | None = None) -> MeetingSession:
        """終了した MeetingSession を返す（イミュータブルなので新しいオブジェクトを返す）。"""
        return replace(self, ended_at=ended_at or datetime.datetime.now())
