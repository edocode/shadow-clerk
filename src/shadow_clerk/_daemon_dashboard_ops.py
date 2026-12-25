"""Shadow-clerk daemon: ダッシュボード ファイル操作エンドポイント"""
# pylint: disable=duplicate-code  # POST ボディ解析・パス解決の定型は各ハンドラで共通形
from __future__ import annotations
import collections
import datetime
import json
import logging
import os
import re
import threading
from collections.abc import Collection
from shadow_clerk.i18n import t
from shadow_clerk._atomic_file import atomic_write_lines
from shadow_clerk._daemon_dashboard_base import transcript_file, transcript_path_in
from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_constants import SESSION_FILE
from shadow_clerk.domain import TranscriptRewrite, meeting_start_marker
from shadow_clerk._transcript_layout import carry_shots, is_only_markers, shot_refs
from shadow_clerk._transcript_name import TranscriptName

logger = logging.getLogger("shadow-clerk")


class _DashboardHandlerOps:
    """ダッシュボード ファイル操作・設定エンドポイント（ミックスイン）"""

    def _delete_transcript_line(self) -> None:
        """POST /api/transcript/delete — transcript 行を削除（対応する翻訳行も削除）
        {line, file} (単一行・後方互換) と {lines: [...], file} (複数行) の両方を受付
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            raw_lines = data.get("lines", [])
            if not raw_lines:
                single = data.get("line", "")
                if single:
                    raw_lines = [single]
            file_param = data.get("file", "")
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not raw_lines or not file_param:
            self.send_error(400)
            return

        t_path = transcript_path_in(self.recorder._output_dir, file_param) or ""
        if not t_path or not os.path.exists(t_path):
            self._send_json({"status": "error", "message": t("dash.transcript_not_found")})
            return

        # 転写スレッドの追記と競合しないようロックを取って read-modify-write する
        with self.recorder.transcript_lock:
            old_offset = self._read_translate_offset(t_path)
            # transcript から行削除
            removed, old_lines = self._remove_lines_from_file(t_path, raw_lines)
            if not removed:
                self._send_json({"status": "error", "message": t("dash.delete_error")})
                return
            # translate_offset は「削除した翻訳済みバイト分」だけ縮める。
            # 新サイズへのリセットだと未翻訳の末尾を翻訳済みと誤認しスキップするため
            self._record_rewrite(t_path, TranscriptRewrite.removing(old_lines, removed), old_offset)

            # タイムスタンプを抽出して翻訳ファイルから対応行を削除
            timestamps = []
            for raw_line in raw_lines:
                ts_match = re.match(r"^\[(\d{4}-\d{2}-\d{2}\s\d{2}:\d{2}:\d{2})\]", raw_line)
                if ts_match:
                    timestamps.append(ts_match.group(1))
            tr_path = None
            if timestamps:
                config = load_config()
                lang = config.get("translate_language", "ja")
                _tn = TranscriptName.parse(os.path.basename(t_path))
                if _tn:
                    tr_path = os.path.join(os.path.dirname(t_path), _tn.translation_filename(lang))
                    if os.path.exists(tr_path):
                        self._remove_lines_from_file_by_ts(tr_path, timestamps)
                    else:
                        tr_path = None

        # FileWatcher の SSE オフセットは新サイズに合わせる
        self._reset_watch_offsets(
            [("transcript", t_path), ("translation", tr_path)], [])

        # transcript がマーカー行・空行のみになった場合は関連ファイルごと削除
        cleaned = self._check_and_cleanup_empty_transcript(t_path)
        if cleaned:
            self._send_json({"status": "ok", "deleted": cleaned})
            return

        self._send_json({"status": "ok"})

    @staticmethod
    def _related_file_names(t_path: str, tn: TranscriptName | None,
                            all_files: set[str]) -> list[str]:
        """t_path に付随する関連ファイル（翻訳・summary・advice・analysis・offset・本文が指すスクショ）の basename 一覧を返す。

        削除処理（_cleanup_transcript_files）と削除確認モーダルの表示で
        同じ集合を使い、「確認に出ていないファイルが消える」不一致を防ぐ。
        all_files はディレクトリ内ファイル名の集合。
        """
        base = os.path.basename(t_path)
        related: list[str] = []
        if tn:
            for f in sorted(all_files):
                if f != base and f.startswith(tn.stem + "-") and f.endswith(".txt"):
                    related.append(f)
            for name in (tn.summary_filename, tn.advice_filename,
                         tn.analysis_filename, tn.voices_filename, tn.naming_filename,
                         tn.provisional_filename, tn.attendees_filename):
                if name in all_files:
                    related.append(name)
        offset_name = base + ".translate_offset"
        if offset_name in all_files:
            related.append(offset_name)
        return related + [f for f in shot_refs(t_path) if f in all_files]

    def _is_recording_meeting(self, t_path: str) -> bool:
        return self.recorder.output_path == t_path and os.path.exists(SESSION_FILE)

    def _files_deleted_with(self, t_path: str, tn: TranscriptName | None, all_files: set[str]) -> list[str]:
        """t_path の削除で一緒に消えるファイル。録音中の会議は続くので、開始時にしか書かれない参加者リストは残す"""
        keep = tn.attendees_filename if tn and self._is_recording_meeting(t_path) else None
        return [f for f in self._related_file_names(t_path, tn, all_files) if f != keep]

    def _cleanup_transcript_files(self, t_path: str, tn: TranscriptName | None, keep: Collection[str] = ()) -> list[str]:
        """transcript ファイルと関連ファイル（keep を除く）を削除し、削除ファイル名リストを返す。
        transcript 本体の削除に失敗した場合は空リストを返す。"""
        output_dir = os.path.dirname(t_path)
        recording = self._is_recording_meeting(t_path)
        try:
            all_files = set(os.listdir(output_dir))
        except OSError:
            all_files = set()
        related = self._files_deleted_with(t_path, tn, all_files)  # 本文を読むので、本体を消す前に
        deleted: list[str] = []
        try:
            os.remove(t_path)
            deleted.append(os.path.basename(t_path))
        except OSError:
            return []
        for name in related:
            if name in keep:
                continue
            try:
                os.remove(os.path.join(output_dir, name))
                deleted.append(name)
            except OSError:
                pass
        trans_prefix = os.path.join(output_dir, tn.stem + "-") if tn else None
        if self.file_watcher:
            for k in [k for k in self.file_watcher._file_offsets
                      if k[1] == t_path or (trans_prefix and k[1].startswith(trans_prefix))]:
                del self.file_watcher._file_offsets[k]
            for k in [k for k in self.file_watcher._mtimes
                      if k == t_path or (trans_prefix and k.startswith(trans_prefix))]:
                del self.file_watcher._mtimes[k]
        if self.recorder.output_path == t_path:
            if recording:
                # 会議中は書き込み先を動かさない（以降の発話と終了マーカーが日次へ漏れる）。
                # 開始マーカーだけの会議ファイルを作り直す。呼び出し元は transcript_lock を持たない
                session = getattr(self.recorder, "current_session", None)
                with self.recorder.transcript_lock:
                    with open(t_path, "a", encoding="utf-8") as f:
                        f.write(meeting_start_marker(session.started_at if session else datetime.datetime.now()))
                    self.recorder.rewrite_journal.invalidate(t_path)
            else:
                self.recorder.output_path = self.recorder._get_default_output()
        return deleted

    def _delete_transcript_file(self) -> None:
        """POST /api/transcript/delete-file — transcript ファイルと関連ファイルを一括削除"""
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            file_param = data.get("file", "")
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not file_param:
            self.send_error(400)
            return
        t_path = transcript_path_in(self.recorder._output_dir, file_param) or ""
        if not t_path or not os.path.exists(t_path):
            self._send_json({"status": "error", "message": t("dash.transcript_not_found")})
            return
        tn = TranscriptName.parse(os.path.basename(t_path))
        deleted = self._cleanup_transcript_files(t_path, tn)
        if not deleted:
            self._send_json({"status": "error", "message": t("dash.delete_error")})
            return
        self._send_json({"status": "ok", "deleted": deleted})

    def _merge_meeting_to_daily(self) -> None:
        """POST /api/transcript/merge-to-daily — 会議ファイルを日次ファイルにマージして削除"""
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            file_param = data.get("file", "")
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not file_param:
            self.send_error(400)
            return
        t_path = transcript_path_in(self.recorder._output_dir, file_param) or ""
        if not t_path or not os.path.exists(t_path):
            self._send_json({"status": "error", "message": t("dash.transcript_not_found")})
            return
        output_dir = os.path.dirname(t_path)
        tn = TranscriptName.parse(os.path.basename(t_path))
        if not tn or not tn.is_meeting_file:
            self._send_json({"status": "error", "message": t("dash.merge_to_daily_error")})
            return

        daily_tn = TranscriptName(tn.datetime_str[:8], None)
        ts_pattern = re.compile(r"^\[(\d{4}-\d{2}-\d{2}\s\d{2}:\d{2}:\d{2})\]")
        marker_re = re.compile(r"^---\s.*\s---\s*$")

        def _merge_file(src: str, dst: str) -> None:
            """src の行（マーカー除去）を dst にタイムスタンプ順でマージして書き戻す"""
            try:
                with open(src, "r", encoding="utf-8") as f:
                    src_lines = [l for l in f if not marker_re.match(l.strip())]
            except OSError:
                return
            dst_lines: list[str] = []
            if os.path.exists(dst):
                try:
                    with open(dst, "r", encoding="utf-8") as f:
                        dst_lines = f.readlines()
                except OSError:
                    pass
            blocks: list[list[str]] = []
            cur: list[str] = []
            for line in dst_lines + src_lines:
                if ts_pattern.match(line):
                    if cur:
                        blocks.append(cur)
                    cur = [line]
                else:
                    cur.append(line)
            if cur:
                blocks.append(cur)
            blocks.sort(key=lambda b: (ts_pattern.match(b[0]).group(1) if ts_pattern.match(b[0]) else ""))
            self._atomic_write_lines(dst, [line for b in blocks for line in b])

        daily_path = transcript_file(self.recorder, daily_tn.filename)
        merged_translations: list[str] = []
        with self.recorder.transcript_lock:
            # マージ前の日次ファイルの翻訳進捗を記録（マージは並べ替え挿入のため
            # バイトオフセットの部分的な引き継ぎができない）
            old_daily_offset = self._read_translate_offset(daily_path)
            old_daily_size = self._get_file_size(daily_path)
            # transcript 本体をマージ。並べ替え挿入はバイト位置を写せないので、日次ファイルを
            # 追う読み手（/api/watch・翻訳ループ）には読み直しを促す
            _merge_file(t_path, daily_path)
            with open(t_path, "r", encoding="utf-8") as f:
                carry_shots(f, output_dir, os.path.dirname(daily_path))
            self.recorder.rewrite_journal.invalidate(daily_path)
            # 翻訳ファイルをマージ (transcript-YYYYMMDDHHMM[@name]-{lang}.txt → transcript-YYYYMMDD-{lang}.txt)
            for fname in os.listdir(output_dir):
                if fname.startswith(tn.stem + "-") and fname.endswith(".txt"):
                    lang = fname[len(tn.stem) + 1:-4]
                    if lang:
                        daily_tr = transcript_file(self.recorder, daily_tn.translation_filename(lang))
                        _merge_file(os.path.join(output_dir, fname), daily_tr)
                        merged_translations.append(daily_tr)
            # translate_offset: マージは並べ替えのため部分オフセットを引き継げない。
            # 追いついていた場合のみ新サイズ（翻訳ファイルも一緒にマージ済み＝翻訳済み）、
            # 追いついていなければ 0 から再翻訳（未翻訳末尾のスキップを避ける）。
            # 翻訳ループが古い offset を読まないようロック内で書く
            if old_daily_offset is not None:
                self._write_translate_offset(
                    daily_path,
                    self._get_file_size(daily_path) if old_daily_offset >= old_daily_size else 0)

        # マージは日次ファイルの途中に行を挿入するため、FileWatcher の SSE オフセットは
        # 新サイズに合わせる（無関係なバイト範囲の再配信を防ぐ）
        self._reset_watch_offsets(
            [("transcript", daily_path)] + [("translation", p) for p in merged_translations],
            [])

        # 同じフォルダの日次へ移した行は、スクショを元の場所のまま指している
        deleted = self._cleanup_transcript_files(t_path, tn, keep=shot_refs(t_path))
        if not deleted:
            self._send_json({"status": "error", "message": t("dash.merge_to_daily_error")})
            return
        self._send_json({"status": "ok", "deleted": deleted})

    @staticmethod
    def _atomic_write_lines(path: str, lines: list[str]) -> None:
        atomic_write_lines(path, lines, ".transcript-")

    @classmethod
    def _remove_lines_from_file(cls, path: str, raw_lines: list[str]) -> tuple[list[int], list[str]]:
        """ファイルから完全一致する行を各1件ずつ削除する。

        (削除した旧インデックスのリスト, 削除前の全行リスト) を返す。
        1件も削除しなかった/エラー時は削除インデックスが空リスト。
        呼び出し側が translate_offset のバイト調整に旧行情報を使う。
        """
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return [], []
        targets = collections.Counter(ln.rstrip("\n") + "\n" for ln in raw_lines)
        new_lines: list[str] = []
        removed: list[int] = []
        for i, line in enumerate(lines):
            if targets.get(line, 0) > 0:
                targets[line] -= 1
                removed.append(i)
                continue
            new_lines.append(line)
        if not removed:
            return [], lines
        try:
            cls._atomic_write_lines(path, new_lines)
        except OSError:
            return [], lines
        return removed, lines

    def _record_rewrite(self, t_path: str, rewrite: TranscriptRewrite, old_offset: int | None) -> None:
        """書き直しを記録し、translate_offset を新しい座標へ写す。transcript_lock を持って呼ぶこと。

        記録は /api/watch と翻訳ループが自分の読み位置を写すのに使う。translate_offset もロック内で
        書くので、LLM 呼び出しから戻った翻訳ループの書き込みと前後が入れ替わらない。
        """
        self.recorder.rewrite_journal.record_rewrite(t_path, rewrite)
        if old_offset is not None:
            self._write_translate_offset(t_path, rewrite.map_offset(old_offset))

    @staticmethod
    def _read_translate_offset(path: str) -> int | None:
        """path の .translate_offset を読む。ファイルがなければ None（翻訳未開始）。"""
        try:
            with open(path + ".translate_offset", "r", encoding="utf-8") as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write_translate_offset(path: str, value: int) -> None:
        try:
            with open(path + ".translate_offset", "w", encoding="utf-8") as f:
                f.write(str(value))
        except OSError:
            pass

    @classmethod
    def _remove_lines_from_file_by_ts(cls, path: str, timestamps: list[str]) -> bool:
        """ファイルからタイムスタンプ前方一致する行を各1件ずつ削除する"""
        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()
            ts_counter = collections.Counter(timestamps)
            new_lines = []
            for line in lines:
                matched = False
                for ts, count in ts_counter.items():
                    if count > 0 and line.startswith(f"[{ts}]"):
                        ts_counter[ts] -= 1
                        matched = True
                        break
                if not matched:
                    new_lines.append(line)
            if len(new_lines) == len(lines):
                return False
            cls._atomic_write_lines(path, new_lines)
            return True
        except OSError:
            return False

    @staticmethod
    def _get_file_size(path: str) -> int:
        """ファイルサイズを返す（存在しない場合は0）"""
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    def _reset_watch_offsets(self, watched: list[tuple[str, str | None]],
                             offset_paths: list[str]) -> None:
        """ファイル書き換え後に FileWatcher オフセットと translate_offset を現サイズへリセットする。

        watched: [(file_type, path)] — FileWatcher の追跡オフセットを合わせる対象
        offset_paths: `.translate_offset` を現ファイルサイズに更新する transcript パス
        """
        for ftype, fpath in watched:
            if fpath is None:
                continue
            fkey = (ftype, fpath)
            if self.file_watcher and fkey in self.file_watcher._file_offsets:
                self.file_watcher._file_offsets[fkey] = self._get_file_size(fpath)
        for p in offset_paths:
            if os.path.exists(p + ".translate_offset"):
                self._write_translate_offset(p, self._get_file_size(p))

    @staticmethod
    def _is_only_markers(lines: list[str]) -> bool:
        """行リストが空またはマーカー行・空行のみか判定"""
        return is_only_markers(lines)

    def _check_and_cleanup_empty_transcript(self, t_path: str) -> list[str]:
        """transcript が空またはマーカー行のみの場合、関連ファイルごと削除。削除ファイル名リスト返却。"""
        if not os.path.exists(t_path):
            return []
        try:
            with open(t_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except OSError:
            return []
        if not self._is_only_markers(lines):
            return []
        tn = TranscriptName.parse(os.path.basename(t_path))
        return self._cleanup_transcript_files(t_path, tn)

    def _trigger_auto_jobs_for_meetings(
        self, meeting_paths: list[str], *, is_new: bool,
    ) -> None:
        """会議ファイルに対して自動要約・翻訳をバックグラウンドで起動。

        is_new=True: 新規切り出し → auto_summary / auto_translate 設定に従う
        is_new=False: 既存会議へのマージ → 既存サマリー/翻訳ファイルがあれば更新
        """
        config = load_config()
        lang = config.get("translate_language", "ja")

        jobs: list[tuple[str, bool, bool]] = []  # (path, do_summary, do_translate)
        for mp in meeting_paths:
            _tn = TranscriptName.parse(os.path.basename(mp))
            if not _tn:
                continue
            output_dir = os.path.dirname(mp)
            if is_new:
                do_summary = bool(config.get("auto_summary"))
                do_translate = bool(config.get("auto_translate"))
            else:
                do_summary = os.path.exists(os.path.join(output_dir, _tn.summary_filename))
                do_translate = os.path.exists(
                    os.path.join(output_dir, _tn.translation_filename(lang)))
            if do_summary or do_translate:
                jobs.append((mp, do_summary, do_translate))

        if not jobs:
            return

        def _worker() -> None:
            for mp, do_summary, do_translate in jobs:
                # 翻訳を先に実行（summary_source=translate の場合に必要）
                if do_translate:
                    try:
                        with open(mp + ".translate_offset", "w", encoding="utf-8") as f:
                            f.write("0")
                    except OSError:
                        pass
                    # 専用の stop イベントを渡す: ユーザーが translate_stop した後でも
                    # 会議切り出しの自動翻訳は独立して動くようにする
                    self.recorder._translate_loop(mp, threading.Event(), watch=False)
                if do_summary:
                    self.recorder._auto_summarize(mp)

        logger.info("自動ジョブ起動: %d 件 (is_new=%s)", len(jobs), is_new)
        threading.Thread(target=_worker, name="auto-jobs", daemon=True).start()

