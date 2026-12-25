"""Shadow-clerk daemon: 会議ごとの AI コンソールの起動・議事録依頼"""
from __future__ import annotations
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_console import get_console
from shadow_clerk._daemon_console_handoff import HANDOFF_TIMEOUT_SEC, handoff_summary, summary_request, summary_written
from shadow_clerk._transcript_layout import TranscriptLayout
from shadow_clerk._transcript_name import TranscriptName
from shadow_clerk.domain.ai_assistant import AiAssistantConfig
from shadow_clerk.domain.meeting_config import MeetingConfig

logger = logging.getLogger("shadow-clerk")


@dataclass(frozen=True)
class ServedConsole:
    """ある回の transcript に対して起動したアシスタントの記録（議事録を後から `--resume` で書くための控え）"""

    workdir: str
    session_id: str
    argv: list[str]


@dataclass(frozen=True)
class _PendingSummary:
    """PTY に頼んで、まだ書き上がっていない議事録の依頼"""

    transcript_path: str
    out: str
    on_fail: Callable[[], None]
    notify: Callable[[str], None]
    requested_at: float

    def done(self) -> bool:
        return summary_written(self.out, self.requested_at)


_PENDING_RECHECK_SEC = 60.0  # 書いている途中かもしれない端末を見直す間隔

# transcript の basename -> 起動時の記録。メモリ上のみ
served: dict[str, ServedConsole] = {}
# transcript の basename -> PTY に送った議事録の依頼。次の会議の起動で PTY が止まったら --resume に引き継ぐ
_pending: dict[str, _PendingSummary] = {}


def _publish_to(name: str) -> str | None:
    """その回の会議設定の公開先（公開しないなら None）"""
    tn = TranscriptName.parse(name)
    meeting = MeetingConfig.load().resolve((tn.meeting_name if tn else "") or "")
    return (meeting.get("publish_to") or "artifact") if meeting.get("publish") else None


def _hand_over_pending(name: str) -> None:
    """PTY を止めた回に書きかけの議事録依頼があれば、その回の会話を --resume して書かせる。
    控えが無ければ on_fail（LLM 要約）に落とす——落とさないと議事録が 1 つも出来ない"""
    if (p := _pending.pop(name, None)) is None or p.done():
        return
    if (rec := served.get(name)) is None:
        logger.info("書きかけの議事録を引き継げないので LLM で作ります: %s", p.out)
        p.on_fail()
        return
    logger.info("書きかけの議事録を前の回のアシスタントに引き継ぎます: %s", p.out)
    handoff_summary(p.transcript_path, rec, _publish_to(name), p.on_fail, p.notify)


def _give_up_pending(name: str, p: _PendingSummary, seen_seq: int | None = None) -> None:
    """PTY に頼んだ議事録が時間内に出来なかった（依頼が届かない・端末を閉じた・途中で止まった）。引き継ぎ済みなら何もしない。

    その回の端末がまだ動いていれば --resume しない（同じ会話を 2 つの Claude が進め、同じ議事録を書く）。
    画面が変わり続けている間は待ち、止まったままなら LLM で作る
    """
    if _pending.get(name) is not p:
        return
    if p.done() or not os.path.exists(p.transcript_path):  # 後者は待つ間に削除・リネームされた
        del _pending[name]
        return
    console = get_console()
    if not (console.is_running() and console.transcript == name):
        _hand_over_pending(name)
        return
    seq = console.screen_seq
    if seq != seen_seq and time.time() < p.requested_at + 4 * HANDOFF_TIMEOUT_SEC:
        _watch_pending(name, p, _PENDING_RECHECK_SEC, seq)
        return
    del _pending[name]
    logger.info("AI コンソールが議事録を書かないので LLM で作ります: %s", p.out)
    p.on_fail()


def _watch_pending(name: str, p: _PendingSummary, delay: float, seen_seq: int | None = None) -> None:
    timer = threading.Timer(delay, _give_up_pending, (name, p, seen_seq))
    timer.daemon = True
    timer.start()


def request_summary_from_console(transcript_path: str, on_fail: Callable[[], None],
                                 notify: Callable[[str], None]) -> bool:
    """議事録の作成を、その回を見ていた AI アシスタントに頼む。

    スキルは「議事録の作成はユーザーの指示を待つ」設計だが、その門は
    アシスタントが勝手に終了を判断して作り始めるのを防ぐためのもの。
    shadow-clerk は end_meeting を確かに知っているので、ここから送る依頼は
    ユーザーの指示にあたる。

    1. コンソールがこの transcript を見ている → PTY に頼む
    2. この回の session-id を控えていて、コンソールは別の回に移った／止まった
       → `claude -p --resume` で裏で書かせる（公開設定があれば公開も）。失敗したら on_fail
    3. それ以外 → False。呼び出し側は従来の LLM 要約に落とすこと——落とさないと議事録が 1 つも出来ない
    """
    name = os.path.basename(transcript_path)
    request = summary_request(transcript_path)
    if request is None:
        return False
    console = get_console()
    if console.is_running() and console.transcript == name:
        prompt, out = request
        logger.info("AI コンソールに議事録の作成を依頼します: %s", out)
        _pending[name] = p = _PendingSummary(transcript_path, out, on_fail, notify, time.time())
        _watch_pending(name, p, HANDOFF_TIMEOUT_SEC)
        console.send_after_ready(prompt + "\r")
        return True
    if (rec := served.get(name)) is None:
        return False
    handoff_summary(transcript_path, rec, _publish_to(name), on_fail, notify)
    return True


def start_console_for(transcript_path: str, auto: bool = False,
                      send_prompt: bool = True) -> bool:
    """transcript に対して AI アシスタントを起動し、初期プロンプトを送る。

    既に走っていれば起動はせず、初期プロンプトだけを送る（セッションを使い回す）。

    `send_prompt=False` は端末を出すだけで何も打ち込まない。前のセッションを
    `/resume` で拾い直したいときに要る——初期プロンプトが入ると、拾う前に
    新しい会話が始まってしまう。

    作業ディレクトリはその回のフォルダ（同じ会議の過去回が見える）。参考フォルダ（全体 + 会議ごと）と従来の
    作業ディレクトリ設定（Git リポジトリなど）を足す。別の回の transcript（同じフォルダでも）で動く
    アシスタントは起動し直す——会話が回をまたぐと、議事録が前の回の内容を取り込む。

    新規起動には session-id を振り、`served` に控える（議事録を `--resume` で書くため）。
    `send_prompt=False`（`/resume` で拾い直す）は session-id を付けず、控えもしない
    """
    config = load_config()
    ai = AiAssistantConfig.from_config(config)
    tn = TranscriptName.parse(os.path.basename(transcript_path)) if transcript_path else None
    meeting = (tn.meeting_name or "") if tn else ""
    layout = TranscriptLayout.from_config(config)
    legacy = ai.meeting_workdir(meeting)
    folder = os.path.dirname(transcript_path) if tn else ""
    workdir = folder if os.path.isdir(folder) else legacy
    refs = [d for d in layout.reference_dirs(meeting, [legacy]) if d != workdir]

    console = get_console()
    name = os.path.basename(transcript_path)
    if console.is_running() and (console.workdir != workdir or (name and console.transcript != name)):
        logger.info("AI コンソールを起動し直します (%s %s -> %s %s)", console.workdir, console.transcript, workdir, name)
        old = console.transcript
        console.stop()
        _hand_over_pending(old)
    session_id = str(uuid.uuid4()) if send_prompt else ""
    argv = ai.argv(refs, legacy, session_id)
    ok, _started = console.start_if_stopped(argv, workdir)
    if not ok:
        return False
    if _started and session_id and ai.is_claude:
        served[name] = ServedConsole(workdir, session_id, argv)
    console.transcript = name  # /api/status の console_transcript
    if auto:
        # 自動起動はユーザーが見ていない場所で始まる。ダッシュボードが
        # 議事録ペインと AI コンソールを自分で開けるよう、手動起動と
        # 区別できる形で知らせる
        console.emit_auto_started()
    # 出力言語は翻訳先言語に合わせる。スキルは transcript の言語ではなく
    # ユーザーが読みたい言語で書くべきで、その設定は既に config にある
    prompt = "" if not send_prompt else ai.resolve_init_prompt(
        transcript_path, meeting, str(config.get("translate_language") or ""))
    if not prompt:
        return True
    # _started の真偽に関わらず常に send_after_ready を通す。
    # 「起動済みなら即 write」にすると、TUI がまだ起動中に届いた2回目の
    # 呼び出し (連打・auto_analyze 直後の発話コマンド・start_meeting の
    # 重複) が起動途中の端末にプロンプトを打ち込んで消してしまう。
    # 既に ready なセッションでは _has_output が true なので、
    # quiet 判定はほぼ即座 (CONSOLE_READY_QUIET_SEC 秒) に収束する
    # セッションを使い回した場合 start() は何も記録しないので、ここで残す。
    # これが無いと「会議開始と同時に分析が始まったのか」を確かめる手段が
    # ログに一つも無くなる（実際に分からないと指摘された）
    logger.info("AI アシスタントに初期プロンプトを送ります: %s (%s)",
                prompt, "新規起動" if _started else "既存セッションを再利用")
    console.send_after_ready(prompt + "\r")
    return True
