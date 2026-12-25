"""Shadow-clerk daemon: ダッシュボード 設定・用語集・検索・リネームエンドポイント"""
# pylint: disable=duplicate-code  # optional import ブロック・POST 解析の定型は共通形
from __future__ import annotations
import json
import logging
import os
import re
import urllib.parse
import urllib.request
import yaml
from shadow_clerk.i18n import t
from shadow_clerk._daemon_constants import GLOSSARY_FILE, CONFIG_PRESETS_FILE, TALK_PRESETS_FILE, DEFAULT_CONFIG, BUILTIN_TALK_PRESETS
from shadow_clerk._daemon_config import load_config, read_config_file
from shadow_clerk.gcal_monitor import parse_range
from shadow_clerk._daemon_voiceprint_store import VoiceprintStore, VoiceprintStoreError
from shadow_clerk._transcript_layout import TranscriptLayout, carry_shots
from shadow_clerk._transcript_name import TranscriptName, sanitize_meeting_name

try:
    from shadow_clerk.llm_client import load_dotenv as llm_load_dotenv
    _HAS_LLM_CLIENT = True
except ImportError:
    _HAS_LLM_CLIENT = False

logger = logging.getLogger("shadow-clerk")


# パス系の設定と、その中身が何であるべきか。空欄はいずれも既定値へ
# フォールバックする（データディレクトリ / ホーム / gcal 無効）ので検査しない
_PATH_FIELDS = (
    ("output_directory", os.path.isdir, "cfg.path_missing_dir"),
    ("ai_assistant_workdir", os.path.isdir, "cfg.path_missing_dir"),
    ("gcal_credentials_file", os.path.isfile, "cfg.path_missing_file"),
)


def _path_warnings(config: dict) -> list[str]:
    """存在しないパスを警告文にして返す。

    保存自体は止めない——先にパスを書いてからフォルダを作る手順を潰さないため。
    黙ってフォールバックすると「設定したのに効かない」の原因がログにしか
    残らないので、ダッシュボードに出せる形で返す
    """
    return [t(msg, path=value)
            for key, exists, msg in _PATH_FIELDS
            if (value := config.get(key)) and not exists(os.path.expanduser(str(value)))]


class _DashboardHandlerConfigOps:
    """設定・用語集・検索・会議リネーム（ミックスイン）"""

    def _serve_config(self) -> None:
        self._send_json(load_config())

    def _serve_audio_devices(self) -> None:
        """GET /api/audio-devices — 監視スレッドが更新したスナップショットを返す"""
        rec = self.recorder
        self._send_json({
            **rec._device_snapshot,
            # CLI で番号固定されている系統は config を無視するため、UI を操作不能にする
            "cli_pinned": {"mic": rec.args.mic is not None,
                           "monitor": rec.args.monitor is not None},
        })

    def _refresh_audio_devices(self) -> None:
        """POST /api/audio-devices/refresh — 手動でのデバイス再検出をリクエストする

        実際の再列挙 (refresh_device_list) はキャプチャスレッドでしか安全に呼べない
        （全ストリームが閉じている必要がある）ため、ここではフラグを立てるだけ。
        次の監視ティックで _watch_streams が消費し、通常の refresh=True 張り替え
        経路（両ストリームを閉じてから再列挙、開き直す）に乗る。
        """
        self.recorder.request_device_refresh()
        logger.info("ダッシュボードから手動デバイス再検出をリクエスト")
        self._send_json({"status": "ok"})

    def _serve_models(self) -> None:
        """GET /api/models — api_endpoint から利用可能なモデル一覧を取得"""
        config = load_config()
        endpoint = config.get("api_endpoint")
        if not endpoint:
            self._send_json({"models": [], "error": "api_endpoint not configured"})
            return
        # /models エンドポイントの URL を構築
        models_url = endpoint.rstrip("/") + "/models"
        # API キー取得
        api_key = None
        api_key_env = config.get("api_key_env")
        if api_key_env:
            if _HAS_LLM_CLIENT:
                llm_load_dotenv()
            api_key = os.environ.get(api_key_env)
        try:
            req = urllib.request.Request(models_url)
            if api_key:
                req.add_header("Authorization", f"Bearer {api_key}")
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            model_ids = sorted(m["id"] for m in data.get("data", []))
            self._send_json({"models": model_ids})
        except Exception as e:
            logger.warning("モデル一覧取得失敗: %s", e)
            self._send_json({"models": [], "error": str(e)})

    def _save_config(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if read_config_file() is None:  # 壊れた YAML は既定値として読まれる。そのまま書くと全部の設定が既定値に戻る
            self._send_json({"status": "error", "message": t("dash.config_broken")})
            return
        # Merge with existing config to preserve unknown keys
        config = load_config()
        for key in list(DEFAULT_CONFIG.keys()):
            if key in data:
                config[key] = data[key]
        # 1 行 1 項目の欄は、手で書いた config からの文字列も受ける
        for key in ("transcript_categories", "ai_reference_dirs"):
            if isinstance(config.get(key), str):
                config[key] = [v.strip() for v in config[key].splitlines() if v.strip()]
        # 設定モーダルの select は文字列で届く。数値に戻す
        for key, conv in (("whisper_beam_size", int), ("whisper_vad_threshold", float),
                          ("diarization_threshold", float), ("diarization_sample_threshold", float),
                          ("diarization_min_sec", float),
                          ("voiceprint_max_samples", int), ("voiceprint_min_sec", float),
                          ("voiceprint_cluster_min_samples", int), ("voiceprint_cluster_distance", float),
                          ("voiceprint_main_similarity", float), ("voiceprint_outlier_max", int),
                          ("voiceprint_outlier_ratio", float), ("voiceprint_high", float),
                          ("voiceprint_low", float), ("voiceprint_margin", float),
                          ("voiceprint_non_attendee_penalty", float), ("voiceprint_min_utterances", int)):
            if key in config:
                try:
                    config[key] = conv(config[key])
                except (TypeError, ValueError):
                    config[key] = DEFAULT_CONFIG[key]
        from shadow_clerk import CONFIG_FILE
        # FileWatcher が毎秒 config を読むため、truncate 中の部分 YAML を
        # 読ませないよう一時ファイル → os.replace でアトミックに書く
        self._atomic_write_lines(
            CONFIG_FILE,
            [yaml.dump(config, default_flow_style=False, allow_unicode=True)])
        logger.info("ダッシュボードから設定変更")
        self._send_json({"config": config, "warnings": _path_warnings(config)})

    @staticmethod
    def _read_presets_file(path: str) -> dict:
        try:
            with open(path, "r", encoding="utf-8") as f:
                return yaml.safe_load(f) or {}
        except OSError:
            return {}

    def _read_presets(self, path: str) -> list:
        return self._read_presets_file(path).get("presets", [])

    def _write_presets(self, path: str, presets: list) -> None:
        self._atomic_write_lines(
            path,
            [yaml.dump({"presets": presets}, default_flow_style=False, allow_unicode=True)])

    def _serve_config_presets(self) -> None:
        self._send_json({"presets": self._read_presets(CONFIG_PRESETS_FILE)})

    def _save_config_preset(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            name = str(data.get("name", "")).strip()
            config = data.get("config", {})
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not name or not isinstance(config, dict):
            self.send_error(400)
            return
        existing = [p for p in self._read_presets(CONFIG_PRESETS_FILE) if p.get("name") != name]
        existing.append({"name": name, "config": config})
        self._write_presets(CONFIG_PRESETS_FILE, existing)
        logger.info("設定プリセット保存: %s", name)
        self._send_json({"status": "ok"})

    def _delete_config_preset(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            name = str(data.get("name", "")).strip()
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not name:
            self.send_error(400)
            return
        existing = [p for p in self._read_presets(CONFIG_PRESETS_FILE) if p.get("name") != name]
        self._write_presets(CONFIG_PRESETS_FILE, existing)
        logger.info("設定プリセット削除: %s", name)
        self._send_json({"status": "ok"})

    def _read_talk_presets(self) -> tuple[list, list]:
        """(保存したモード, 消した組み込みモードの名前)"""
        data = self._read_presets_file(TALK_PRESETS_FILE)
        return data.get("presets") or [], data.get("removed_builtins") or []

    def _write_talk_presets(self, presets: list, removed: list) -> None:
        data: dict = {"presets": presets}
        if removed:
            data["removed_builtins"] = removed
        self._atomic_write_lines(TALK_PRESETS_FILE, [yaml.dump(data, default_flow_style=False, allow_unicode=True)])

    def _serve_talk_presets(self) -> None:
        presets, removed = self._read_talk_presets()
        names = {p.get("name") for p in presets}
        builtins = [dict(p) for p in BUILTIN_TALK_PRESETS if p["name"] not in names and p["name"] not in removed]
        self._send_json({"presets": builtins + presets})

    def _save_talk_preset(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            name = str(data.get("name", "")).strip()
            fields = data.get("fields", {})
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not name or not isinstance(fields, dict):
            self.send_error(400)
            return
        presets, removed = self._read_talk_presets()
        existing = [p for p in presets if p.get("name") != name]
        existing.append({"name": name, "fields": fields})
        self._write_talk_presets(existing, removed)
        logger.info("Talkプリセット保存: %s", name)
        self._send_json({"status": "ok"})

    def _delete_talk_preset(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            name = str(data.get("name", "")).strip()
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not name:
            self.send_error(400)
            return
        presets, removed = self._read_talk_presets()
        if any(p["name"] == name for p in BUILTIN_TALK_PRESETS) and name not in removed:
            removed = [*removed, name]
        self._write_talk_presets([p for p in presets if p.get("name") != name], removed)
        logger.info("Talkプリセット削除: %s", name)
        self._send_json({"status": "ok"})

    def _serve_glossary(self) -> None:
        content = ""
        try:
            with open(GLOSSARY_FILE, "r", encoding="utf-8") as f:
                content = f.read()
        except OSError:
            pass
        body = content.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _rename_meeting(self) -> None:
        """POST /api/transcript/rename-meeting
        { file: "transcript-YYYYMMDDHHMM[@old].txt", name: "新会議名" }
        transcript / translation(s) / summary / offset ファイルを一括リネームする。
        name が空文字の場合は ad-hoc 扱い（@suffix なし）。
        """
        try:
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            file_param = os.path.basename(data.get("file", ""))
            new_name = sanitize_meeting_name(data.get("name", ""))
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return

        # meeting ファイル（HHMM 付き）のみ対象
        old_tn = TranscriptName.parse(file_param)
        if not old_tn or not old_tn.is_meeting_file:
            self._send_json({"status": "error", "message": "Not a meeting file"})
            return

        layout = TranscriptLayout.from_config(root=self.recorder._output_dir)
        new_tn = old_tn.with_name(new_name or None)
        if new_tn.filename == old_tn.filename:
            self._send_json({"status": "ok", "new_file": file_param, "renamed": 0})
            return
        # 会議名が変わればフォルダも変わる。関連ファイルは元の回のフォルダから、新しい会議のフォルダへ移す
        src_dir = os.path.dirname(layout.path(file_param) or "")
        dst_dir = layout.dir_of(new_tn)

        renamed = []
        errors = []
        # 記録・翻訳の書き込み先が途中で動くと 1 つの会議が 2 つのファイルに割れる。os.rename は同名のファイルを黙って上書きする
        with self.recorder.transcript_lock:
            refused = ("dash.rename_recording_meeting" if os.path.basename(self.recorder.output_path or "") == file_param
                       else "dash.rename_translating" if self.recorder.is_translating(os.path.join(src_dir, file_param))
                       else "dash.rename_conflict" if new_tn.has_files(dst_dir) else "")
            for old_fname, new_fname in [] if refused else old_tn.rename_plan(new_tn, src_dir):
                try:
                    os.rename(os.path.join(src_dir, old_fname), os.path.join(dst_dir, new_fname))
                    renamed.append((old_fname, new_fname))
                except OSError as e:
                    errors.append(str(e))
        if refused:
            if src_dir != dst_dir and not os.listdir(dst_dir):
                os.rmdir(dst_dir)  # dir_of が作った空のフォルダを残さない
            self._send_json({"status": "error", "message": t(refused)})
            return
        try:
            with open(os.path.join(dst_dir, new_tn.filename), "r", encoding="utf-8") as f:
                carry_shots(f, src_dir, dst_dir)
        except OSError as e:
            errors.append(str(e))
        if src_dir != dst_dir and not os.listdir(src_dir):
            os.rmdir(src_dir)

        if errors:
            self._send_json({"status": "error", "message": "; ".join(errors)})
            return

        new_transcript = new_tn.filename
        try:
            VoiceprintStore().relocate_source(file_param, new_transcript)
        except (VoiceprintStoreError, OSError) as e:
            logger.warning("声紋サンプルの source を付け替えられない: %s", e)
        logger.info("会議リネーム: %s → %s (%d files)", file_param, new_transcript, len(renamed))
        self._send_json({"status": "ok", "new_file": new_transcript, "renamed": len(renamed)})

    def _serve_gcal_events(self) -> None:
        """GET /api/gcal-events[?from=<ISO>&days=<1-31>] — Google Calendar のイベント一覧を返す。

        パラメータなしはポーリングのキャッシュ（今日の予定）、ありはその範囲をその場で取得する（今後の予定）
        """
        monitor = self.__class__.gcal_monitor
        if monitor is None:
            self._send_json({"enabled": False, "events": []})
            return
        try:
            rng = parse_range(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
            events = monitor.get_upcoming_events() if rng is None else monitor.fetch_range(*rng)
        except Exception as e:  # pylint: disable=broad-except  # API・認証のどの失敗も画面にエラーで返す
            logger.warning("予定の取得に失敗: %s", e)
            self._send_json({"status": "error", "message": str(e)})
            return
        self._send_json({"enabled": True, "events": events})

    def _save_glossary(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8")
        except Exception:
            self.send_error(400)
            return
        with open(GLOSSARY_FILE, "w", encoding="utf-8") as f:
            f.write(body)
        logger.info("ダッシュボードから用語集を保存")
        self._send_json({"status": "ok"})

    def _serve_search(self) -> None:
        """GET /api/search — transcript/translation/summary 全文検索"""
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)

        def _p(key: str) -> str:
            return qs.get(key, [""])[0].strip()

        year = _p("year")
        month = _p("month").zfill(2) if _p("month") else ""
        day = _p("day").zfill(2) if _p("day") else ""
        hour = _p("hour").zfill(2) if _p("hour") else ""
        query = _p("query").lower()
        search_type = _p("type") or "all"

        if not query and not (year or month or day or hour):
            self._send_json({"results": []})
            return

        paths = TranscriptLayout.from_config(root=self.recorder._output_dir).files()
        all_files = sorted(paths, reverse=True)

        results: list[dict] = []

        for f in all_files:
            tn = TranscriptName.parse(f)
            if tn is None:
                continue
            dt = tn.datetime_str
            if year and not dt.startswith(year):
                continue
            if month and dt[4:6] != month:
                continue
            if day and dt[6:8] != day:
                continue
            if hour and (len(dt) < 10 or dt[8:10] != hour):
                continue

            if not query:
                # 日付フィルタのみ: ファイル単位で1件返す
                results.append({
                    "file": f,
                    "line": 0,
                    "type": "transcript",
                    "display": _fmt_search_display(tn, 0),
                    "text": "",
                })
                continue

            # テキスト検索対象ファイルを列挙
            to_search: list[tuple[str, str]] = []
            if search_type in ("transcript", "all"):
                to_search.append(("transcript", f))
            if search_type in ("translation", "all"):
                stem = tn.stem
                for sf in all_files:
                    if re.match(r"^" + re.escape(stem) + r"-[a-z]{2,10}\.txt$", sf):
                        to_search.append(("translation", sf))
                        break
            if search_type in ("summary", "all"):
                to_search.append(("summary", tn.summary_filename))

            for ftype, fname in to_search:
                fpath = paths.get(fname, "")
                if not os.path.exists(fpath):
                    continue
                try:
                    with open(fpath, "r", encoding="utf-8") as fp:
                        for lineno, line in enumerate(fp, 1):
                            if query in line.lower():
                                results.append({
                                    "file": f,
                                    "line": lineno,
                                    "type": ftype,
                                    "display": _fmt_search_display(tn, lineno),
                                    "text": line.strip()[:120],
                                })
                                if len(results) >= 200:
                                    break
                except OSError:
                    continue
            if len(results) >= 200:
                break

        self._send_json({"results": results})


def _fmt_search_display(tn: TranscriptName, lineno: int) -> str:
    """検索結果の表示文字列を生成: YYYY-MM-DD[ HH:MM][ @name][ L{n}]"""
    dt = tn.datetime_str
    if len(dt) >= 12:
        date_part = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]} {dt[8:10]}:{dt[10:12]}"
    else:
        date_part = f"{dt[:4]}-{dt[4:6]}-{dt[6:8]}"
    if tn.meeting_name:
        date_part += f" @{tn.meeting_name}"
    return f"{date_part} L{lineno}" if lineno > 0 else date_part
