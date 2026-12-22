"""Shadow-clerk daemon: エントリーポイント"""
from __future__ import annotations
import argparse
from typing import Any
import atexit
import json
import logging
import os
import sys
from shadow_clerk import DATA_DIR, use_utf8_console
from shadow_clerk.i18n import t
from shadow_clerk._daemon_constants import PID_FILE, LOG_FILE
from shadow_clerk._daemon_config import load_config
from shadow_clerk._daemon_audio import detect_backend, list_all_devices
from shadow_clerk._daemon_recorder import Recorder
from shadow_clerk._process import is_clerk_daemon_process

logger = logging.getLogger("shadow-clerk")


#: 起こし直した子であることの目印。無いと孫を延々と起こし続ける
_DAEMONIZED_ENV = "SHADOW_CLERK_DAEMONIZED"


def _daemonize_windows() -> None:
    """Windows には fork が無いので、自分を分離して起こし直し親は抜ける

    DETACHED_PROCESS でコンソールから切り離すため、起動したターミナルを
    閉じても子は生き残る。標準入出力は捨てる——ログはこのあと親子とも
    FileHandler が受け持つ。
    """
    import subprocess
    if os.environ.get(_DAEMONIZED_ENV):
        return  # 起こし直された側。もう分離できている
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, *sys.argv[1:]]        # PyInstaller の exe
    else:
        cmd = [sys.executable, "-m", "shadow_clerk.clerk_daemon", *sys.argv[1:]]
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        with open(os.devnull, "r+b") as devnull:
            subprocess.Popen(cmd, env={**os.environ, _DAEMONIZED_ENV: "1"},
                             stdin=devnull, stdout=devnull, stderr=devnull,
                             creationflags=flags, close_fds=True)
    except OSError as e:
        print(f"error: デーモンとして起動できません: {e}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)


def _daemonize() -> None:
    """ダブルフォークでデーモン化"""
    if sys.platform == "win32":
        _daemonize_windows()
        return
    pid = os.fork()
    if pid > 0:
        sys.exit(0)
    os.setsid()
    pid = os.fork()
    if pid > 0:
        sys.exit(0)
    # 標準入出力を /dev/null にリダイレクト
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    os.close(devnull)


def _write_pid_file() -> None:
    with open(PID_FILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))


def _read_existing_pid() -> int | None:
    try:
        with open(PID_FILE, encoding="utf-8") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def _remove_pid_file() -> None:
    try:
        os.unlink(PID_FILE)
    except FileNotFoundError:
        pass


def main() -> None:
    # 引数を読む前に。--help の文面からして日本語なので、ここが遅れると
    # 英語版 Windows では使い方を出そうとした時点で落ちる
    use_utf8_console()
    parser = argparse.ArgumentParser(
        description="Shadow-clerk: Web会議の音声を録音・文字起こし",
    )
    parser.add_argument(
        "--output", "-o",
        default=None,
        help=f"文字起こし出力ファイル (default: {DATA_DIR}/transcript-YYYYMMDD.txt)",
    )
    parser.add_argument(
        "--model", "-m",
        default="small",
        help="Whisper モデルサイズ (default: small)",
    )
    parser.add_argument(
        "--language", "-l",
        default=None,
        help="言語コード (例: ja, en)。未指定で自動検出",
    )
    parser.add_argument(
        "--mic",
        default=None,
        type=int,
        help="マイクデバイス番号",
    )
    parser.add_argument(
        "--monitor",
        default=None,
        type=int,
        help="モニターデバイス番号 (sounddevice)",
    )
    parser.add_argument(
        "--backend",
        choices=["auto", "pipewire", "pulseaudio", "sounddevice", "wasapi"],
        default="auto",
        help="音声バックエンド (default: auto)",
    )
    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="デバイス一覧を表示して終了",
    )
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="詳細ログ出力",
    )
    parser.add_argument(
        "--dashboard",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="ダッシュボード有効/無効 (default: 有効)",
    )
    parser.add_argument(
        "--dashboard-port",
        type=int,
        default=None,
        help="ダッシュボードポート (default: config の dashboard_port、なければ 8765)",
    )
    parser.add_argument(
        "--dashboard-host",
        default="127.0.0.1",
        help="ダッシュボードの待ち受けアドレス (default: 127.0.0.1。LAN に公開するなら 0.0.0.0)",
    )
    parser.add_argument(
        "--beam-size",
        type=int,
        default=None,
        help="Whisper beam size (1=高速, 5=高精度)",
    )
    parser.add_argument(
        "--compute-type",
        default=None,
        choices=["int8", "float16", "float32"],
        help="Whisper 計算精度 (default: int8)",
    )
    parser.add_argument(
        "--device",
        default=None,
        choices=["cpu", "cuda"],
        help="Whisper デバイス (default: cpu)",
    )
    parser.add_argument(
        "--daemon", "-d",
        action="store_true",
        help="デーモンとして起動（バックグラウンド実行、ログは daemon.log に出力）",
    )

    args = parser.parse_args()

    # データディレクトリ作成
    os.makedirs(DATA_DIR, exist_ok=True)

    # i18n 初期化
    from shadow_clerk import i18n as _i18n
    _i18n.init()

    # config.yaml の値を CLI 未指定の場合のみ適用
    config = load_config()
    if args.model == "small" and config.get("default_model"):
        args.model = config["default_model"]
    if args.language is None and config.get("default_language"):
        args.language = config["default_language"]
    # clerk-util も同じキーを読んで API を叩くので、CLI 未指定なら config に揃える
    if args.dashboard_port is None:
        args.dashboard_port = int(config.get("dashboard_port") or 8765)
    args.whisper_beam_size = args.beam_size if args.beam_size is not None else config.get("whisper_beam_size", 5)
    args.whisper_compute_type = args.compute_type if args.compute_type is not None else config.get("whisper_compute_type", "int8")
    args.whisper_device = args.device if args.device is not None else config.get("whisper_device", "cpu")

    # デバイス一覧表示は稼働中デーモンに影響を与えない（PID ファイルも書かない）
    if args.list_devices:
        backend_name, backend = detect_backend(args.backend)
        print(t("rec.backend", name=backend_name))
        list_all_devices(backend_name, backend)
        return

    # 多重起動ガード: 稼働中デーモンの daemon.pid を上書き→atexit 削除して
    # プロセス管理不能にしてしまうのを防ぐ
    existing_pid = _read_existing_pid()
    if existing_pid is not None and existing_pid != os.getpid() and is_clerk_daemon_process(existing_pid):
        print(t("rec.already_running", pid=existing_pid), file=sys.stderr)
        sys.exit(1)

    log_level = logging.DEBUG if args.verbose else logging.INFO
    log_format = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"
    log_datefmt = "%H:%M:%S"

    if args.daemon:
        # デーモン化（ダブルフォークでバックグラウンド実行）
        _daemonize()
        # sounddevice (PortAudio) はフォーク前に初期化されると壊れるため
        # キャッシュを消して遅延インポートで再初期化させる
        for mod_name in list(sys.modules):
            if "sounddevice" in mod_name or "_sounddevice" in mod_name:
                del sys.modules[mod_name]
        # ログはファイルのみ（stderr には出さない）
        file_handler = logging.FileHandler(LOG_FILE, encoding="utf-8")
        file_handler.setFormatter(logging.Formatter(log_format, datefmt=log_datefmt))
        logging.basicConfig(level=log_level, handlers=[file_handler])
    else:
        logging.basicConfig(
            level=log_level,
            format=log_format,
            datefmt=log_datefmt,
        )

    # 改名前の置き場所・呼び出し名からの移行。
    # **ロギング設定より後に呼ぶこと。** 前に置くと移行した事実がどこにも
    # 残らず、設定が動いた理由を後から追えない
    from shadow_clerk.domain.meeting_config import migrate_legacy
    from shadow_clerk.skill_install import install_missing, migrate_init_prompt
    migrate_legacy()
    migrate_init_prompt()
    from shadow_clerk.gcal_monitor import migrate_buffer_minutes
    migrate_buffer_minutes()
    install_missing()
    from shadow_clerk._transcript_layout import migrate_flat_files
    from shadow_clerk._daemon_constants import SESSION_FILE
    migrate_flat_files(SESSION_FILE)

    # PID ファイルを書き込む（clerk-util recorder-status で使用）
    _write_pid_file()
    atexit.register(_remove_pid_file)

    recorder = Recorder(args)

    def _broadcast_switch(rec: Recorder, ps: Any) -> None:
        """切り替え待ちの変化を SSE で知らせる。FileWatcher は run() の中で作られるので都度引く"""
        if fw := getattr(rec, "_file_watcher", None):
            fw._broadcast("switch_pending", json.dumps(ps.to_dict() if ps else None))

    # Google Calendar 連携モニター
    gcal_monitor: Any = None
    if config.get("gcal_integration"):
        try:
            from shadow_clerk.gcal_monitor import GCalMonitor
            from shadow_clerk._daemon_dashboard_handler import DashboardHandler
            gcal_monitor = GCalMonitor(config, recorder=recorder, on_switch_change=lambda ps: _broadcast_switch(recorder, ps))
            gcal_monitor.start()
            DashboardHandler.gcal_monitor = gcal_monitor
            recorder.gcal_monitor = gcal_monitor  # type: ignore[attr-defined]
        except Exception as e:
            logger.warning("Google Calendar モニター起動失敗: %s", e)

    try:
        recorder.run()
    finally:
        if gcal_monitor:
            gcal_monitor.stop()
        # PTY の子は daemon の子プロセスなので、明示的に落とさないと残る。
        # デフォルトの timeout (3.0) だと SIGTERM/SIGKILL 待ちや tick/reader
        # スレッドの join が積み重なり、clerk-util restart の予算
        # (20 * 0.5 秒) を daemon 終了待ちだけで食いつぶしうる。
        # ローカル IPC と同じ IPC_TIMEOUT_SEC を使い、「変更→再起動→確認」
        # のループがアシスタントのツール実行中でも間欠的に失敗しないようにする
        from shadow_clerk._daemon_console import get_console
        from shadow_clerk._daemon_constants import IPC_TIMEOUT_SEC
        from shadow_clerk.domain import ConsoleRole
        for role in ConsoleRole:
            get_console(role).stop(timeout=IPC_TIMEOUT_SEC)


if __name__ == "__main__":
    main()
