"""Shadow-clerk daemon: ダッシュボード 画面キャプチャ受け取りエンドポイント"""
# pylint: disable=duplicate-code  # POST ボディ解析・セッション解決の定型は各ハンドラで共通形
from __future__ import annotations
import base64
import datetime
import json
import logging
import os
import re
from urllib.parse import parse_qs, urlparse
from shadow_clerk._transcript_layout import TranscriptLayout
from shadow_clerk._daemon_constants import SESSION_FILE
from shadow_clerk._daemon_dashboard_base import is_localhost_client, transcript_path_in
from shadow_clerk._daemon_screen_capture import ScreenCaptureError, capture_screen

logger = logging.getLogger("shadow-clerk")

# 拡張が送るのは png のみ。他の形式は受けない
_DATA_URL_PREFIX = "data:image/png;base64,"
# 4K のフルスクリーン png でも 12MB は超えないため、それ以上は不正とみなす
_MAX_IMAGE_BYTES = 12 * 1024 * 1024
# GET で返すのは保存したキャプチャだけ。区切り文字を含む名前は通さない
_SHOT_NAME_RE = re.compile(r"shot-[^/\\]+\.png")
# 画面全体はこの拡張からの要求でだけ撮る。localhost に送れる他の拡張に、利用者の画面を撮らせない。
# - リポジトリの extension/ を読み込んだもの: manifest.json の key（公開鍵）から ID が決まるので、誰でも同じ
# - Chrome ウェブストア版: ストアが別の ID を付ける（アップロードする zip からは key を外す）。公開したら足す
EXTENSION_ORIGINS: tuple[str, ...] = (
    "chrome-extension://ajlfjhgcplpghgdeefmpijommkjielda",
)


class _DashboardHandlerScreenshotOps:
    """画面キャプチャの受け取り（ミックスイン）"""

    def _save_screenshot(self) -> None:
        """POST /api/screenshot — 拡張が撮ったタブ、または daemon が撮った画面全体を保存し、transcript に1行残す"""
        if not is_localhost_client(self.client_address):
            # ダッシュボード自体は外部からも見られる設定でありうるが、書き込みは通さない
            client = self.client_address[0] if self.client_address else ""
            logger.warning("screenshot: 拒否 (client=%s)", client)
            self._send_json({"status": "error", "message": "screenshot API is localhost only"})
            return

        try:
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            data = json.loads(body)
            image = data.get("image") or ""
            title = (data.get("title") or "").strip()
            url = (data.get("url") or "").strip()
            screen = data.get("source") == "screen"
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            self._send_json({"status": "error", "message": "invalid request body"})
            return

        raw = self._screen_image() if screen else self._decode_image(image)
        if isinstance(raw, str):
            self._send_json({"status": "error", "message": raw})
            return
        title = title or ("画面全体" if screen else "")

        now = datetime.datetime.now()
        transcript_path = self._screenshot_target_transcript()
        filename = self._screenshot_filename(transcript_path, now)
        # transcript と同じフォルダに置く。transcript の [画面] 行はそこからの相対パス（＝ファイル名）
        path = (os.path.join(os.path.dirname(transcript_path), filename) if transcript_path
                else TranscriptLayout.from_config(root=self.recorder._output_dir).path(filename) or "")

        try:
            with open(path, "wb") as f:
                f.write(raw)
        except OSError as e:
            logger.error("screenshot: 保存失敗 %s: %s", path, e)
            self._send_json({"status": "error", "message": f"failed to save: {e}"})
            return

        appended = False
        if transcript_path:
            with self.recorder.transcript_lock:  # 行の削除・名前付けの書き戻しと重なると、この行が消える
                appended = self._screenshot_append_transcript(transcript_path, now, filename, title, url)

        logger.info("screenshot: %s (transcript=%s)", filename, "yes" if appended else "no")
        self._send_json({
            "status": "ok",
            "file": filename,
            "path": path,
            "transcript_appended": appended,
        })

    @staticmethod
    def _decode_image(image: object) -> bytes | str:
        """拡張が撮ったタブの画像（png の data URL）。拒否するときは理由の文字列"""
        if not isinstance(image, str) or not image.startswith(_DATA_URL_PREFIX):
            return "image must be a png data URL"
        try:
            raw = base64.b64decode(image[len(_DATA_URL_PREFIX):], validate=True)
        except (ValueError, TypeError):
            return "image is not valid base64"
        if not raw or len(raw) > _MAX_IMAGE_BYTES:
            return "image size out of range"
        return raw

    def _screen_image(self) -> bytes | str:
        """画面全体を daemon が撮る（source: screen）。拒否するときは理由の文字列。
        大きさの上限は掛けない（上限は送られてくる画像を疑うためのもので、自分で撮った画像には要らない）"""
        origin = self.headers.get("Origin")
        if origin not in EXTENSION_ORIGINS:
            logger.warning("screenshot: 画面全体を拒否 (origin=%s)", origin)
            return "screen capture is allowed only from the shadow-clerk extension"
        try:
            return self._grab_screen()
        except ScreenCaptureError as e:
            logger.error("screenshot: 画面全体を撮れません: %s", e)
            return str(e)

    @staticmethod
    def _grab_screen() -> bytes:
        """テストで差し替えられるようにメソッドにしてある"""
        return capture_screen()

    def _serve_screenshot(self) -> None:
        """GET /api/screenshot?file=shot-….png[&transcript=transcript-….txt] — 保存したキャプチャを返す（本文中のリンク用）

        transcript があればそのフォルダから引く（[画面] 行は transcript からの相対パス）。リネームで
        ファイル名の会議名が古くなっていても見つかる。無ければファイル名の会議名から引く
        """
        q = parse_qs(urlparse(self.path).query)
        name = q.get("file", [""])[0]
        transcript = transcript_path_in(self.recorder._output_dir, q.get("transcript", [""])[0])
        path = os.path.join(os.path.dirname(transcript), name) if transcript else ""
        if not os.path.isfile(path):
            path = TranscriptLayout.from_config(root=self.recorder._output_dir).path(name) or ""
        if not _SHOT_NAME_RE.fullmatch(name) or not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _screenshot_target_transcript(self) -> str:
        """キャプチャを書き込む transcript のパス。書ける先が無ければ空文字列

        会議単位で記録している間は .clerk_session がその transcript を指す。
        会議モードでないときは日次の transcript(transcript-YYYYMMDD.txt)に
        記録が続いているので、recorder の出力先へ書く。
        """
        try:
            with open(SESSION_FILE, "r", encoding="utf-8") as f:
                p = f.read().strip()
            if p and os.path.exists(p):
                return p
        except OSError:
            pass
        p = getattr(getattr(self, "recorder", None), "output_path", "") or ""
        return p if os.path.exists(p) else ""

    @staticmethod
    def _screenshot_filename(transcript_path: str, now: datetime.datetime) -> str:
        """shot-<transcript の stem>-<HHMMSS>.png。会議外なら shot-<YYYYMMDD-HHMMSS>.png

        advice-<stem>.md / analysis-<stem>.md と同じ命名に揃えてあるので、
        transcript から対応するキャプチャを引ける。
        """
        hms = now.strftime("%H%M%S")
        stem = os.path.splitext(os.path.basename(transcript_path))[0] if transcript_path else ""
        if stem.startswith("transcript-"):
            return f"shot-{stem[len('transcript-'):]}-{hms}.png"
        return f"shot-{now.strftime('%Y%m%d')}-{hms}.png"

    @staticmethod
    def _screenshot_append_transcript(transcript_path: str, now: datetime.datetime,
                                      filename: str, title: str, url: str) -> bool:
        """transcript に [画面] 行を追記する

        話者は [自分]/[相手] の2値なので、キャプチャは [画面] という第3のラベルにして
        発言と区別できるようにしてある。要約・翻訳からは除外していないため、
        行頭に「画面キャプチャ:」を付けて LLM が意味を取れる形にしている。
        """
        # 改行を残すと、ページのタイトルで偽の発言行を書けてしまう
        parts = [f"画面キャプチャ: {filename}", *(" ".join(s.replace("|", "/").split()) for s in (title, url) if s.strip())]
        line = f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] [画面] {' | '.join(parts)}\n"
        try:
            with open(transcript_path, "a", encoding="utf-8") as f:
                f.write(line)
            return True
        except OSError as e:
            logger.error("screenshot: transcript 追記失敗 %s: %s", transcript_path, e)
            return False
