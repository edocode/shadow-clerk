"""Shadow-clerk daemon: 会議終了後の仕上げ（仮登録の本登録・議事録・AI 分析）ミックスイン"""
from __future__ import annotations
import json
import logging
import os
import subprocess
import sys
import threading

from shadow_clerk.i18n import t
from shadow_clerk._transcript_name import TranscriptName
from shadow_clerk.domain.meeting_config import MeetingConfig
from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_console_meeting import request_summary_from_console, start_console_for
from shadow_clerk._daemon_provisional_naming import apply_provisional

logger = logging.getLogger("shadow-clerk")


class _RecorderFinishMixin:
    """会議終了後の仕上げ ミックスイン"""

    def _finish_meeting(self, transcript_path: str) -> None:
        """会議終了後の仕上げ。本登録は翻訳の終わりを待つことがあるので、コマンドのスレッドを止めないよう別スレッドで"""
        if (message := apply_provisional(self, transcript_path)) and hasattr(self, "_file_watcher"):
            self._file_watcher._broadcast("provisional_applied", json.dumps(
                {"message": t("dash.alert_provisional_applied", message=message),
                 "file": os.path.basename(transcript_path)}, ensure_ascii=False))
        config = load_config()
        if config.get("auto_summary"):
            self._start_auto_summary(config, transcript_path)

    def _start_auto_summary(self, config: dict, transcript_path: str) -> None:
        """議事録を誰に作らせるか決める。

        その回を見ていた AI アシスタントがいればそちらに頼む——会議を生で見ていて過去回も
        読んでいるぶん質が上がるうえ、shadow-clerk 側の LLM と二重に作られない。
        次の回に切り替わった後なら、前の回の会話を裏で再開して書かせる（request_summary_from_console）。
        頼めない・裏で失敗したときは従来どおり LLM で作る。落とさないと議事録が 1 つも
        出来ないので、フォールバックは必須。
        """
        def _llm() -> None:
            logger.info("自動要約開始: provider=%s", config.get("llm_provider", "claude"))
            threading.Thread(target=self._auto_summarize, args=(transcript_path,),
                             name="auto-summary", daemon=True).start()

        def _notify(message: str) -> None:
            if hasattr(self, "_file_watcher"):
                self._file_watcher._broadcast("alert", json.dumps({"message": message}, ensure_ascii=False))

        if config.get("auto_summary_via_console"):
            try:
                if request_summary_from_console(transcript_path, _llm, _notify):
                    return
                logger.info("議事録を頼める AI アシスタントがいないので LLM で議事録を作ります")
            except Exception as e:  # pylint: disable=broad-except
                logger.warning("AI コンソールへの議事録依頼に失敗: %s", e, exc_info=e)
        _llm()

    def _maybe_start_analysis(self, transcript_path: str) -> bool:
        """AI アシスタントを起動して初期プロンプトを送る。

        この回の指定（MeetingSession.analyze）、会議ごとの設定の analyze の順に、オン / オフが決まっていれば
        それに、どちらも未指定なら auto_analyze に従う（オフの会議ではスキルも監視に入らないので、立てても空回りする）。
        起動に失敗しても会議そのものは続けたいので、例外は外に出さない。
        """
        session = getattr(self, "current_session", None)
        analyze = session.analyze if session is not None and session.file_path == transcript_path else None
        if analyze is None:
            tn = TranscriptName.parse(os.path.basename(transcript_path))
            analyze = MeetingConfig.load().resolve((tn.meeting_name or "") if tn else "")["analyze"]
        if not (load_config().get("auto_analyze") if analyze is None else analyze):
            logger.info("AI 分析しない会議なので、アシスタントを起動しません: %s", transcript_path)
            return False
        try:
            return bool(start_console_for(transcript_path, auto=True))
        except Exception as e:  # pylint: disable=broad-except
            logger.warning("AI Console の自動起動に失敗: %s", e, exc_info=e)
            return False

    def _auto_summarize(self, transcript_path: str) -> None:
        """会議終了時に自動で議事録を生成する"""
        basename = os.path.basename(transcript_path)
        tn = TranscriptName.parse(basename)
        if tn is None:
            logger.warning("_auto_summarize: TranscriptName パース失敗: %s", basename)
            return
        summary_path = os.path.join(os.path.dirname(transcript_path), tn.summary_filename)
        summary_name = tn.summary_filename

        # summary_source に応じてソースファイルを切り替え
        # - "transcript": 強制的に transcript
        # - "translate":  強制的に translation（無ければ transcript にフォールバック）
        # - None (未指定): translation があれば translation、無ければ transcript
        config = load_config()
        source_path = transcript_path
        summary_source = config.get("summary_source")
        if summary_source in ("translate", None):
            lang = config.get("translate_language", "ja")
            tr_name = tn.translation_filename(lang)
            tr_path = os.path.join(os.path.dirname(transcript_path), tr_name)
            if os.path.exists(tr_path):
                source_path = tr_path
                logger.info("summary_source=%s: 翻訳ファイル使用: %s",
                            summary_source or "auto", tr_name)
            elif summary_source == "translate":
                logger.warning("summary_source=translate: 翻訳ファイル未検出、transcript にフォールバック: %s", tr_name)

        # 既存 summary があれば --existing で渡す
        cmd = [
            sys.executable, "-m", "shadow_clerk.llm_client",
            "summarize", "--mode", "full",
            "--file", source_path,
            "--output", summary_path,
        ]

        src_name = os.path.basename(source_path)
        logger.info("要約実行: provider=api, %s → %s", src_name, summary_name)
        logger.info(t("rec.auto_summary_start", src=src_name, dst=summary_name))

        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=600,
                cwd=os.path.dirname(os.path.abspath(__file__)),
            )
            if result.returncode == 0:
                logger.info("自動要約完了: %s", summary_path)
                logger.info(t("rec.auto_summary_done", name=summary_name))
                if hasattr(self, "_file_watcher"):
                    self._file_watcher._broadcast("alert", json.dumps(
                        {"message": t("dash.alert_summary_done", name=summary_name)},
                        ensure_ascii=False))
            else:
                logger.warning("自動要約失敗: %s", result.stderr.strip())
                logger.info(t("rec.auto_summary_fail", error=result.stderr.strip()[:100]))
        except subprocess.TimeoutExpired:
            logger.warning("自動要約タイムアウト")
            logger.info(t("rec.auto_summary_timeout"))
        except Exception as e:
            logger.warning("自動要約エラー: %s", e)
