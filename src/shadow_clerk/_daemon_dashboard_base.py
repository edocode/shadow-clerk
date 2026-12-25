"""Shadow-clerk daemon: ダッシュボード HTTP ハンドラー（ルーティング・基本エンドポイント）"""
from __future__ import annotations
import ipaddress
import json
from typing import Any
import logging
import os
import queue
import re
import socket
from http.server import BaseHTTPRequestHandler
from importlib import resources
from urllib.parse import urlparse, parse_qs
from shadow_clerk import DATA_DIR
from shadow_clerk.i18n import t, t_all
from shadow_clerk._daemon_constants import SESSION_FILE
from shadow_clerk._daemon_log_buffer import _SSE_CLOSE_EVENT
from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_summary_regen import regenerate_summary
from shadow_clerk._daemon_dashboard_html import _HTML_TEMPLATE
from shadow_clerk._daemon_dashboard_next_html import _NEXT_HTML_TEMPLATE
from shadow_clerk._transcript_attendees import read_attendees
from shadow_clerk._transcript_layout import TranscriptLayout, has_speech
from shadow_clerk._transcript_name import TranscriptName
from shadow_clerk._markdown import render_markdown
from shadow_clerk.domain import ConsoleRole

logger = logging.getLogger("shadow-clerk")


def _path_hints() -> dict[str, str]:
    """パス入力欄に出す実例。言語ではなく OS で変わるので i18n には置かない——
    ja/en に同じ値を二重に持つことになり、Windows で POSIX 形式を見せてしまう"""
    return {
        "ai_assistant_workdir": os.path.join(os.path.expanduser("~"), "meeting-analysis"),
        "gcal_credentials_file": os.path.join(DATA_DIR, "credentials.json"),
    }


def render_html(template: str) -> str:
    """ダッシュボードのテンプレートに i18n と PATH_HINTS を埋め込む（/ と /legacy と開発用プロキシで共有）"""
    from shadow_clerk import i18n as _i18n
    _i18n.init()  # re-read config for ui_language changes
    html = re.sub(r'\{\{i18n:([^}]+)\}\}', lambda m: t(m.group(1)), template)
    html = html.replace("/*I18N_JSON*/", f"const I18N={json.dumps(t_all(), ensure_ascii=False)};")
    return html.replace("/*PATH_HINTS_JSON*/",
                        f"const PATH_HINTS={json.dumps(_path_hints(), ensure_ascii=False)};")


# 書き込み系エンドポイント（AI Console の入出力、画面キャプチャ受け取り等）を
# localhost だけに絞るための許可アドレス一覧。
# _daemon_dashboard_ops_console.py と _daemon_dashboard_ops_screenshot.py の
# 両方が使う共通ヘルパなので、両方から素直に import できるここに置く
_ALLOWED_CLIENTS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def is_localhost_client(client_address: tuple | None) -> bool:
    """client_address がこのマシン自身からの接続かどうかを判定する"""
    client = client_address[0] if client_address else ""
    return client in _ALLOWED_CLIENTS


def _is_own_host(host: str) -> bool:
    """Host ヘッダがこのマシンを指す名前（localhost・IP アドレス・ホスト名）か。

    よそのドメイン名を 127.0.0.1 に向ける DNS リバインディングでは、Origin と Host がそのドメインで一致する
    """
    name = (urlparse(f"//{host}").hostname or "").rstrip(".")
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        own = socket.gethostname().lower()
        return name == "localhost" or name.endswith(".localhost") or name in (own, f"{own.split('.')[0]}.local")


def is_same_origin_request(headers: Any, allow_extension: bool = False) -> bool:
    """クロスオリジンの POST を弾くための Origin ヘッダ判定。

    client_address ベースの localhost 判定は、ユーザー自身が開いた任意の
    ブラウザタブ・訪問しただけの Web ページからの fetch に対しては無力
    (ブラウザ経由の接続は常にこのマシンの 127.0.0.1 から届くため)。
    ブラウザはクロスオリジン POST に Origin ヘッダを必ず付けるので、
    それを自分自身のオリジンと突き合わせて拒否する。

    - Origin ヘッダが無ければ通す。curl 等の非ブラウザクライアントは
      Origin を送らないため、README に載せた起動レシピ
      (`curl -sX POST localhost:8765/api/console/start`) を壊さない
    - Origin があり、Host から組み立てた自分のオリジンと一致しなければ拒否
    - Host が無ければ判定できないので保守的に拒否。このマシンを指さない名前も拒否（DNS リバインディング）
    - Sec-Fetch-Site があれば same-origin 以外は拒否する
      (対応ブラウザでの多層防御。無ければ何もしない)
    - allow_extension なら chrome-extension:// も通す。ブラウザ拡張
      (extension/) は自分のオリジンで POST してくる。ホスト権限を持つ拡張は
      元々 localhost へ何でも送れるので、通しても守りは下がらない
    """
    origin = headers.get("Origin")
    if origin is None:
        return True
    if allow_extension and origin.startswith("chrome-extension://"):
        return True
    host = headers.get("Host")
    if not host:
        return False
    if origin != f"http://{host}" or not _is_own_host(host):
        return False
    sec_fetch_site = headers.get("Sec-Fetch-Site")
    if sec_fetch_site is not None and sec_fetch_site != "same-origin":
        return False
    return True


def accept_local_write(handler: Any, label: str, allow_extension: bool = False) -> bool:
    """書き込み系リクエストを通すか。localhost 以外とクロスオリジンは応答を返して拒否する

    client_address ベースの localhost 判定は、ユーザー自身が開いた任意のページからの
    クロスオリジン fetch に対しては無力 (ブラウザから見れば送信元は常にこのマシンの
    127.0.0.1)。Origin ヘッダで自分自身へのリクエストかを見る
    """
    if not is_localhost_client(handler.client_address):
        client = handler.client_address[0] if handler.client_address else ""
        logger.warning("%s: 拒否 (client=%s)", label, client)
        handler._send_json({"status": "error", "message": f"{label} API is localhost only"})
        return False
    if not is_same_origin_request(handler.headers, allow_extension):
        logger.warning("%s: 拒否 (cross-origin, origin=%s)", label, handler.headers.get("Origin"))
        handler._send_json({"status": "error", "message": "cross-origin request rejected"})
        return False
    return True


def read_local_json_body(handler: Any, label: str) -> dict | None:
    """localhost 判定・Origin 判定・JSON ボディの読み取り。不正なら None を返して応答済みにする"""
    if not accept_local_write(handler, label):
        return None
    try:
        length = int(handler.headers.get("Content-Length", 0))
        data = json.loads(handler.rfile.read(length) or b"{}")
    except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
        handler._send_json({"status": "error", "message": "invalid request body"})
        return None
    if not isinstance(data, dict):
        handler._send_json({"status": "error", "message": "request body must be a JSON object"})
        return None
    return data


def transcript_path_in(output_dir: str, file_param: object) -> str | None:
    """file パラメータを出力ディレクトリ内（その回のフォルダ）の transcript パスにする。
    transcript の命名に合わないもの (.env や config.yaml など同じディレクトリの別ファイル) は None"""
    if not isinstance(file_param, str) or not file_param:
        return None
    name = os.path.basename(file_param)
    if TranscriptName.parse(name) is None:
        return None
    return TranscriptLayout.from_config(root=output_dir).path(name)


def transcript_file(recorder: Any, name: str) -> str:
    """回に属するファイル名（翻訳・summary など）を、その回のフォルダのパスにする。属さなければ空文字"""
    return TranscriptLayout.from_config(root=recorder._output_dir).path(name) or ""


def _console_running(role: ConsoleRole = ConsoleRole.ASSISTANT) -> bool:
    """AI Console が動いているか。循環 import を避けてここで遅延 import する"""
    from shadow_clerk._daemon_console import get_console
    return get_console(role).is_running()


def _console_transcript() -> str | None:
    """AI アシスタントが見ている transcript の basename。止まっていれば None"""
    from shadow_clerk._daemon_console import get_console
    console = get_console()
    return (console.transcript or None) if console.is_running() else None


class _DashboardHandlerBase(BaseHTTPRequestHandler):
    """ダッシュボード HTTP ハンドラー（ルーティング・基本エンドポイント）"""

    recorder: Any = None
    log_buffer: Any = None
    file_watcher: Any = None
    gcal_monitor: Any = None

    def log_message(self, format: str, *args: object) -> None:
        pass  # suppress default request logging

    def do_GET(self) -> None:
        # 読み取りは Origin が付かないので Host だけで見る（DNS リバインディングで文字起こしや設定を読ませない）
        if (host := self.headers.get("Host")) and not _is_own_host(host):
            logger.warning("GET を拒否 (host=%s)", host)
            self.send_error(403)
            return
        path = urlparse(self.path).path
        if path == "/":
            self._serve_html(_NEXT_HTML_TEMPLATE)
        elif path == "/legacy":
            self._serve_html(_HTML_TEMPLATE)
        elif path == "/mouth":  # 英語の発音の口のかたち図鑑（AI分析 の発音記号のリンク先）
            self._serve_html(resources.files("shadow_clerk").joinpath("mouth_chart.html").read_text(encoding="utf-8"))
        elif path == "/next":
            self.send_response(302)  # 刷新中に /next を覚えたブックマーク用
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/api/events":
            self._serve_sse()
        elif path == "/api/status":
            self._serve_status()
        elif path == "/api/screenshot":
            self._serve_screenshot()
        elif path == "/api/files":
            self._serve_files()
        elif path == "/api/transcript":
            self._serve_transcript()
        elif path == "/api/file":
            self._serve_raw_file()
        elif path == "/api/translation":
            self._serve_translation()
        elif path == "/api/logs":
            self._serve_logs()
        elif path == "/api/config":
            self._serve_config()
        elif path == "/api/audio-devices":
            self._serve_audio_devices()
        elif path == "/api/glossary":
            self._serve_glossary()
        elif path == "/api/summary":
            self._serve_summary()
        elif path == "/api/models":
            self._serve_models()
        elif path == "/api/gcal-events":
            self._serve_gcal_events()
        elif path == "/api/attendees":
            self._serve_attendees()
        elif path == "/api/search":
            self._serve_search()
        elif path == "/api/console":
            self._serve_console()
        elif path == "/api/session":
            self._serve_session()
        elif path == "/api/meeting-config/resolve":
            self._serve_meeting_config_resolve()
        elif path == "/api/meeting-history":
            self._serve_meeting_history()
        elif path == "/api/watch":
            self._serve_watch()
        elif path == "/api/pronounce":
            self._serve_pronounce()
        elif path == "/api/skill-status":
            self._serve_skill_status()
        elif path == "/api/generated":
            self._serve_generated_paths()
        elif path == "/api/advice":
            self._serve_advice()
        elif path == "/api/analysis":
            self._serve_analysis()
        elif path == "/api/meeting-config":
            self._serve_meeting_config()
        elif path == "/api/meeting-settings":
            self._serve_meeting_settings()
        elif path == "/api/forbid-analyze":
            self._serve_forbid_analyze()
        elif path == "/api/config-presets":
            self._serve_config_presets()
        elif path == "/api/talk-presets":
            self._serve_talk_presets()
        elif path == "/api/talk-mode":
            self._serve_talk_mode()
        elif path == "/api/talk-voices":
            self._serve_talk_voices()
        elif path == "/api/talk-route-targets":
            self._serve_talk_route_targets()
        elif path == "/api/speaking":
            self._serve_speaking()
        elif path == "/api/misheard":
            self._serve_misheard()
        elif path == "/api/speakers":
            self._serve_speakers()
        elif path == "/api/speakers/provisional":
            self._serve_provisional()
        elif path == "/api/voiceprints":
            self._serve_voiceprints()
        elif path == "/api/voiceprints/clusters":
            self._serve_voiceprint_clusters()
        elif path == "/api/speaker-groups":
            self._serve_speaker_groups()
        elif path == "/api/speaker-roster":
            self._serve_speaker_roster()
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        # 書き込みはすべて localhost からの same-origin に限る。個々のハンドラに
        # 任せると漏れる (以前は /api/command から custom_exec でシェルまで届いた)
        # /api/screenshot はブラウザ拡張が叩くので拡張のオリジンも通す
        if not accept_local_write(self, path, allow_extension=path == "/api/screenshot"):
            return
        if path == "/api/command":
            self._handle_command()
        elif path == "/api/config":
            self._save_config()
        elif path == "/api/skill-install":
            self._install_skill()
        elif path == "/api/audio-devices/refresh":
            self._refresh_audio_devices()
        elif path == "/api/glossary":
            self._save_glossary()
        elif path == "/api/summary/notify":
            self._notify_summary_done()
        elif path == "/api/summary":
            self._generate_summary()
        elif path == "/api/transcript/delete":
            self._delete_transcript_line()
        elif path == "/api/transcript/delete-file":
            self._delete_transcript_file()
        elif path == "/api/transcript/extract-meeting":
            self._extract_meeting()
        elif path == "/api/transcript/split-by-silence":
            self._split_by_silence()
        elif path == "/api/transcript/rename-meeting":
            self._rename_meeting()
        elif path == "/api/transcript/merge-to-daily":
            self._merge_meeting_to_daily()
        elif path == "/api/screenshot":
            self._save_screenshot()
        elif path == "/api/console/start":
            self._start_console()
        elif path == "/api/console/stop":
            self._stop_console()
        elif path == "/api/console/input":
            self._console_input()
        elif path == "/api/console/resize":
            self._console_resize()
        elif path == "/api/meeting-config":
            self._save_meeting_config()
        elif path == "/api/meeting-settings":
            self._save_meeting_settings()
        elif path == "/api/forbid-analyze":
            self._save_forbid_analyze()
        elif path == "/api/config-presets":
            self._save_config_preset()
        elif path == "/api/config-presets/delete":
            self._delete_config_preset()
        elif path == "/api/talk-presets":
            self._save_talk_preset()
        elif path == "/api/talk-presets/delete":
            self._delete_talk_preset()
        elif path == "/api/talk-mode":
            self._set_talk_mode()
        elif path == "/api/talk-end":
            self._end_talk()
        elif path == "/api/talk-voice":
            self._talk_voice()
        elif path == "/api/language":
            self._set_language()
        elif path == "/api/meeting":
            self._meeting()
        elif path == "/api/mute":
            self._set_mute()
        elif path == "/api/generated":
            self._write_generated()
        elif path == "/api/say":
            self._say()
        elif path == "/api/pronounce":
            self._set_pronounce()
        elif path == "/api/talk-speech/ready":
            self._talk_speech_ready()
        elif path == "/api/talk-speech/done":
            self._talk_speech_done()
        elif path == "/api/talk-preview":
            self._talk_preview()
        elif path == "/api/misheard":
            self._save_misheard()
        elif path == "/api/speakers/assign":
            self._assign_speakers()
        elif path == "/api/speakers/undo":
            self._undo_naming()
        elif path == "/api/speakers/assign-lines":
            self._assign_lines()
        elif path == "/api/speaker-groups/set":
            self._set_speaker_group()
        elif path == "/api/voiceprints/delete":
            self._delete_voiceprint()
        elif path == "/api/voiceprints/delete-samples":
            self._delete_voiceprint_samples()
        elif path == "/api/voiceprints/move":
            self._move_voiceprint_samples()
        elif path == "/api/voiceprints/restore":
            self._restore_voiceprint_samples()
        elif path == "/api/voiceprints/enroll-self":
            self._start_self_enroll()
        elif path == "/api/voiceprints/export":
            self._export_voiceprints()
        elif path == "/api/voiceprints/import":
            self._import_voiceprints()
        else:
            self.send_error(404)

    def _send_json(self, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_html(self, template: str) -> None:
        html = render_html(template)
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        client_q = self.file_watcher.add_client()
        try:
            while not self.recorder.stop_event.is_set():
                try:
                    event, data = client_q.get(timeout=15)
                    if event == _SSE_CLOSE_EVENT:
                        # _broadcast がこのクライアントを追いつけないと判断して
                        # 切断した合図。EventSource の自動再接続に委ねる
                        break
                    self.wfile.write(
                        f"event: {event}\ndata: {data}\n\n".encode())
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.file_watcher.remove_client(client_q)

    def _serve_status(self) -> None:
        session = ""
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                session = f.read().strip()
        except OSError:
            pass
        translating = (self.recorder._translate_thread is not None
                       and self.recorder._translate_thread.is_alive())
        self._send_json({
            "running": not self.recorder.stop_event.is_set(),
            "backend": self.recorder.backend_name,
            "model": self.recorder.transcriber.model_size,
            "language": self.recorder.transcriber.language or "auto",
            "output_path": self.recorder.output_path,
            "session": session or None,
            "translating": translating,
            "mute_mic": self.recorder.mute_mic,
            "mute_monitor": self.recorder.mute_monitor,
            "use_mic": self.recorder.use_mic,
            "use_monitor": self.recorder.use_monitor,
            "ptt": self.recorder._command_mode,
            "talk": self.recorder.talk.snapshot() if getattr(self.recorder, "talk", None) else None,
            "asr_backend": self.recorder.transcriber._backend,
            "asr_model_id": self.recorder.transcriber._loaded_model_id or self.recorder.transcriber.model_size,
            "gcal_enabled": self.__class__.gcal_monitor is not None,
            "pending_switch": ps.to_dict() if (gm := self.__class__.gcal_monitor) and (ps := gm.pending_switch()) else None,
            # 分析ボタンの開始/停止表示に使う。console の SSE は状態が
            # 変わったときしか飛ばないので、後から開いたページにも届く
            # 定期取得のこちらに載せる
            "console_running": _console_running(),
            "talk_console_running": _console_running(ConsoleRole.TALK),
            # /next の AI タブが「いまは X を見ています」を出すのに使う（ページを開き直しても正しいよう定期取得に載せる）
            "console_transcript": _console_transcript(),
        })

    def _serve_files(self) -> None:
        paths = TranscriptLayout.from_config(root=self.recorder._output_dir).files()
        all_files = set(paths)
        transcript_file_names: list[tuple[str, TranscriptName]] = []
        for f in sorted(all_files, reverse=True):
            if (tn := TranscriptName.parse(f)) is not None:
                transcript_file_names.append((f, tn))
        # 翻訳言語を取得
        config = load_config()
        lang = config.get("translate_language", "ja")
        # 会議グループと file_info を構築
        groups: dict[str, list[str]] = {}
        file_info: dict[str, dict] = {}
        for f, tn in transcript_file_names:
            info = tn.file_info()
            info["has_translation"] = tn.translation_filename(lang) in all_files
            info["has_summary"] = tn.summary_filename in all_files
            # AI アシスタントの生成物。どちらか一方しか無いこともある
            # (提案だけ残して終わった / 確定事項だけ書かれた)
            info["has_advice"] = tn.advice_filename in all_files
            info["has_analysis"] = tn.analysis_filename in all_files
            # 削除確認モーダル用: 実際に一緒に削除される関連ファイル一覧
            info["related"] = self._files_deleted_with(
                paths[f], tn, all_files)
            file_info[f] = info
            if tn.meeting_group is not None:
                groups.setdefault(tn.meeting_group, []).append(f)
        self._send_json({
            "files": [f for f, _ in transcript_file_names],
            "active": os.path.basename(self.recorder.output_path),
            "groups": groups,
            "file_info": file_info,
        })

    def _serve_transcript(self) -> None:
        params = parse_qs(urlparse(self.path).query)
        file_param = params.get("file", [None])[0]
        if file_param:
            filepath = transcript_path_in(self.recorder._output_dir, file_param) or ""
        else:
            filepath = self.recorder.output_path
        lines = []
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                all_lines = f.readlines()
            lines = [l.rstrip("\n") for l in all_lines]
        except OSError:
            pass
        self._send_json({
            "file": os.path.basename(filepath), "lines": lines})

    def _serve_raw_file(self) -> None:
        """GET /api/file?name= — transcript とその派生ファイルを中身のまま返す（ヘッダのリンク用）"""
        name = parse_qs(urlparse(self.path).query).get("name", [""])[0]
        path = TranscriptLayout.from_config(root=self.recorder._output_dir).path(name) or ""
        if TranscriptName.owning(name) is None or not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_translation(self) -> None:
        params = parse_qs(urlparse(self.path).query)
        file_param = params.get("file", [None])[0]
        config = load_config()
        lang = config.get("translate_language", "ja")
        if file_param:
            file_param = os.path.basename(file_param)
            tn = TranscriptName.parse(file_param)
            if tn:
                tr_name = tn.translation_filename(lang)
            elif TranscriptName.parse_translation(file_param) is not None:
                # 既に翻訳ファイル名の場合はそのまま使用
                tr_name = file_param
            else:
                self._send_json({"file": "", "lines": []})
                return
            filepath = transcript_file(self.recorder, tr_name)
        else:
            basename = os.path.basename(self.recorder.output_path)
            tn = TranscriptName.parse(basename)
            if tn is None:
                self._send_json({"file": "", "lines": []})
                return
            tr_name = tn.translation_filename(lang)
            filepath = transcript_file(self.recorder, tr_name)
        lines = []
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                all_lines = f.readlines()
            lines = [l.rstrip("\n") for l in all_lines]
        except OSError:
            pass
        translating = (self.recorder._translate_thread is not None
                       and self.recorder._translate_thread.is_alive())
        self._send_json({
            "file": os.path.basename(filepath), "lines": lines, "translating": translating})

    def _serve_logs(self) -> None:
        self._send_json({"lines": self.log_buffer.get_lines(100)})

    def _handle_command(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            cmd = data.get("command", "").strip()
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self.send_error(400)
            return
        if not cmd:
            self.send_error(400)
            return
        if cmd.startswith("custom_exec "):
            # シェル実行は音声コマンド経路 (config の custom_commands) だけ。HTTP からは受けない
            logger.warning("ダッシュボードからの custom_exec を拒否: %s", cmd)
            self._send_json({"status": "error", "message": "custom_exec is not accepted via API"})
            return
        logger.info("ダッシュボードからコマンド: %s", cmd)
        self.recorder._execute_command(cmd)
        self._send_json({"status": "ok", "command": cmd})

    def _get_summary_path(self, transcript_path: str | None = None) -> str:
        """transcript パスから summary パスを導出する"""
        if transcript_path is None:
            transcript_path = self.recorder.output_path
        basename = os.path.basename(transcript_path)
        tn = TranscriptName.parse(basename)
        return os.path.join(os.path.dirname(transcript_path), tn.summary_filename if tn else basename)

    def _serve_attendees(self) -> None:
        """GET /api/attendees?file=<transcript-filename>
        指定した transcript ファイルの参加予定者リストを返す"""
        params = parse_qs(urlparse(self.path).query)
        file_param = params.get("file", [None])[0]
        path = transcript_path_in(self.recorder._output_dir, file_param) or ""
        self._send_json({"attendees": read_attendees(path) if path else []})

    def _serve_summary(self) -> None:
        """GET /api/summary — summary ファイルの内容を返す"""
        params = parse_qs(urlparse(self.path).query)
        file_param = params.get("file", [None])[0]
        if file_param:
            file_param = os.path.basename(file_param)
            tn = TranscriptName.parse(file_param)
            if tn is None:
                self._send_json({"summary": "", "summary_file": ""})
                return
            summary_path = transcript_file(self.recorder, tn.summary_filename)
        else:
            summary_path = self._get_summary_path()
        summary_name = os.path.basename(summary_path)
        try:
            with open(summary_path, "r", encoding="utf-8") as f:
                content = f.read()
        except FileNotFoundError:
            content = ""
        # 議事録も advice/analysis と同じ Markdown なので HTML で配る。
        # 生の Markdown も添えるのは、画面から Markdown のままコピーするため
        self._send_json({"file": summary_name, "content": content,
                         "html": render_markdown(content)})

    def _generate_summary(self) -> None:
        """POST /api/summary — 要約生成をトリガーする"""
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b"{}"
            data = json.loads(body) if body else {}
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            data = {}
        file_param = data.get("file")
        if file_param:
            transcript_path = transcript_path_in(self.recorder._output_dir, file_param) or ""
        else:
            transcript_path = self.recorder.output_path
        if not transcript_path or not os.path.exists(transcript_path):
            self._send_json({"status": "error", "message": t("dash.transcript_not_found")})
            return
        if not has_speech(transcript_path):
            self._send_json({"status": "error", "message": t("dash.summary_no_speech")})
            return
        # API の設定がないときに画面で「Claude で作る」を選んだ
        provider = "claude" if data.get("provider") == "claude" else None
        method = regenerate_summary(self.recorder, transcript_path, provider)
        logger.info("ダッシュボード: 要約生成 method=%s, file=%s", method, os.path.basename(transcript_path))
        self._send_json({"status": "ok", "method": method, "message": t("dash.summary_generation_started")})

    def _notify_summary_done(self) -> None:
        """POST /api/summary/notify — 外部プロセスからの要約完了通知"""
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length) if length else b"{}"
            data = json.loads(body) if body else {}
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            data = {}
        summary_name = data.get("name", "")
        if summary_name and hasattr(self.recorder, "_file_watcher"):
            self.recorder._file_watcher._broadcast("alert", json.dumps(
                {"message": t("dash.alert_summary_done", name=summary_name)},
                ensure_ascii=False))
        self._send_json({"status": "ok"})
