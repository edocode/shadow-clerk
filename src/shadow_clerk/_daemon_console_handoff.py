"""Shadow-clerk daemon: 前の回の議事録を、その回のアシスタントに裏で書かせる（`claude -p --resume`）

会議を切り替えると PTY は次の回のアシスタントに替わっている。前の回の会話は
起動時に振った session-id で `--resume` すれば拾えるので、議事録（と公開）はそちらに頼む。
"""
from __future__ import annotations
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from shadow_clerk.i18n import t
from shadow_clerk._daemon_console import get_console
from shadow_clerk._transcript_name import TranscriptName

if TYPE_CHECKING:
    from shadow_clerk._daemon_console_meeting import ServedConsole

logger = logging.getLogger("shadow-clerk")

#: 公開先ごとに許可するツール（MCP サーバー名の前方一致）
PUBLISH_TOOLS = {"artifact": ("mcp__claude-artifacts",), "notion": ("mcp__claude_ai_Notion", "mcp__notion")}
HANDOFF_TIMEOUT_SEC = 900
_URL = re.compile(r"https://[^\s<>\"'）」』)\]]+")


def summary_request(transcript_path: str) -> tuple[str, str] | None:
    """議事録の依頼文と出力先。transcript 名が読めなければ None"""
    tn = TranscriptName.parse(os.path.basename(transcript_path))
    if tn is None:
        return None
    out = os.path.join(os.path.dirname(transcript_path), tn.summary_filename)
    return f"会議が終了しました。{transcript_path} の議事録を作成し、{out} に書いてください。", out


def summary_written(out: str, since: float) -> bool:
    """since（time.time()）より後に議事録が書かれたか。前に作った議事録が残っていても「出来た」とみなさない"""
    return os.path.isfile(out) and os.path.getmtime(out) >= since - 1  # ファイル時刻の粒度は time.time() より粗い


def handoff_argv(served: ServedConsole, prompt: str, publish_to: str | None) -> list[str]:
    """PTY と同じ引数で、その回の会話を headless で再開する。

    `--allowedTools` は値を可変個とるので、prompt は `--` の後ろに置く（置かないとツール名として食われる）
    """
    argv = list(served.argv)
    if "--session-id" in argv:
        i = argv.index("--session-id")
        del argv[i:i + 2]
    argv += ["-p", "--resume", served.session_id, "--permission-mode", "acceptEdits", "--output-format", "json"]
    if publish_to and (tools := PUBLISH_TOOLS.get(publish_to)) is None:
        logger.warning("未知の公開先なので公開用のツールを許可しません: %s", publish_to)
    elif publish_to:
        argv += ["--allowedTools", *tools]
    return [*argv, "--", prompt]


def handoff_summary(transcript_path: str, served: ServedConsole, publish_to: str | None,
                    on_fail: Callable[[], None], notify: Callable[[str], None]) -> threading.Thread:
    """別スレッドで議事録（公開設定があれば公開も）を書かせる。環境変数は PTY と同じ（child_env）。

    終了コード ≠ 0・タイムアウト・summary が出来ていない → on_fail（LLM 要約に落とす）。
    summary が出来ていれば、公開に失敗しても on_fail には落とさず通知だけする
    """
    request = summary_request(transcript_path)
    assert request is not None  # served に載るのは読める transcript だけ
    prompt, out = request
    if publish_to:
        prompt += "公開したら、その URL を最後の行に出力してください。"
    name = os.path.basename(out)

    def _run() -> None:
        logger.info("前の回のアシスタントに議事録を依頼します (session=%s): %s", served.session_id, out)
        started = time.time()
        try:
            proc = subprocess.run(handoff_argv(served, prompt, publish_to), cwd=served.workdir,
                                  env=get_console().child_env(),
                                  capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=HANDOFF_TIMEOUT_SEC, check=False)
        except subprocess.TimeoutExpired as e:
            logger.warning("前の回のアシスタントが議事録を書けませんでした: %s", e)
            on_fail()
            return
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("前の回のアシスタントが議事録を書けませんでした: %s", e, exc_info=e)
            if not summary_written(out, started):
                on_fail()
            return
        if proc.returncode != 0 or not summary_written(out, started):
            logger.warning("前の回のアシスタントが議事録を書けませんでした (exit=%s): %s",
                           proc.returncode, (proc.stderr or proc.stdout)[-500:])
            on_fail()
            return
        try:
            result = str(json.loads(proc.stdout).get("result") or "")
        except (ValueError, AttributeError):
            result = ""
        url = m.group(0) if (m := _URL.search(result)) else ""
        try:
            if url:
                notify(t("dash.alert_summary_done_link", name=name, url=url))
            elif publish_to:
                notify(t("dash.alert_summary_publish_failed", name=name))
            else:
                notify(t("dash.alert_summary_done", name=name))
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("議事録の完了通知に失敗: %s", e, exc_info=e)

    th = threading.Thread(target=_run, name="summary-handoff", daemon=True)
    th.start()
    return th
