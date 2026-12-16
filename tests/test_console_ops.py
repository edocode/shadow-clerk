"""Console エンドポイントの検証

実行: uv run python tests/test_console_ops.py
"""
from __future__ import annotations
import io
import json
import os
import tempfile

os.environ.setdefault(
    "SHADOW_CLERK_DATA_DIR",
    os.path.join(tempfile.gettempdir(), "shadow-clerk-console-ops-test"))
os.makedirs(os.environ["SHADOW_CLERK_DATA_DIR"], exist_ok=True)

from shadow_clerk._daemon_dashboard_ops_console import (  # noqa: E402
    _DashboardHandlerConsoleOps as Ops)

results: list[bool] = []



def _at(root: str, name: str) -> str:
    """記録のファイルはその回のフォルダ（区分 / 会議名）、それ以外は root 直下"""
    from shadow_clerk._transcript_layout import TranscriptLayout
    return TranscriptLayout(root).path(name) or os.path.join(root, name)

def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


_OUTPUT_DIR = os.path.join(os.environ["SHADOW_CLERK_DATA_DIR"], "output")


class _FakeHandler(Ops):
    def __init__(self, body=None, client: str = "127.0.0.1",
                 output_dir: str = _OUTPUT_DIR, output_path: str | None = None,
                 headers: dict | None = None) -> None:
        raw = json.dumps(body if body is not None else {}).encode("utf-8")
        self.client_address = (client, 12345)
        self.headers = {"Content-Length": str(len(raw)), **(headers or {})}
        self.rfile = io.BytesIO(raw)
        self.sent: dict = {}
        self.path = "/api/console"
        # daemon では DashboardHandler.recorder がクラス属性で入る
        self.recorder = type("_Rec", (), {
            "_output_dir": output_dir,
            "output_path": output_path or os.path.join(
                output_dir, "transcript-202609071200.txt"),
        })()

    def _send_json(self, data: dict) -> None:
        self.sent = data


class _FakeConsole:
    """start_console_for のロジックだけを検証するための偽 ConsoleSession"""

    def __init__(self, running: bool, workdir: str = "") -> None:
        self.running = running
        self.calls: list[str] = []
        self.workdir = workdir or os.path.expanduser("~")
        self.argv: list[str] = []
        self.transcript = ""

    def is_running(self) -> bool:
        return self.running

    def stop(self) -> None:
        self.running = False
        self.calls.append("stop")

    def start_if_stopped(self, argv: list[str], workdir: str) -> tuple[bool, bool]:
        self.workdir, self.argv = workdir, argv
        started = not self.running
        self.running = True
        self.calls.append("start_if_stopped")
        return True, started

    def write(self, text: str) -> None:
        self.calls.append(f"write:{text}")

    def send_after_ready(self, text: str) -> None:
        self.calls.append(f"send_after_ready:{text}")


def test_input_rejects_remote() -> None:
    h = _FakeHandler({"data": "x"}, client="10.0.0.9")
    h._console_input()
    check("外部からの入力を拒否する", h.sent.get("status") == "error", repr(h.sent))


def test_input_rejects_non_string() -> None:
    h = _FakeHandler({"data": 42})
    h._console_input()
    check("data が文字列でなければエラー", h.sent.get("status") == "error", repr(h.sent))


def test_input_rejects_oversized() -> None:
    h = _FakeHandler({"data": "x" * 9000})
    h._console_input()
    check("長すぎる入力を拒否する", h.sent.get("status") == "error", repr(h.sent))


def test_serve_console_shape() -> None:
    h = _FakeHandler()
    h._serve_console()
    for key in ("rows", "max_row", "cursor", "running"):
        check(f"snapshot に {key} がある", key in h.sent, repr(sorted(h.sent)))


def test_serve_console_rejects_remote() -> None:
    """I2: GET /api/console も localhost 限定にする(grid には mtg スキルの
    出力・ツールの標準出力がそのまま載りうるため)"""
    h = _FakeHandler(client="10.0.0.9")
    h._serve_console()
    check("外部からの GET を拒否する", h.sent.get("status") == "error", repr(h.sent))


def test_resize_clamps() -> None:
    from shadow_clerk._daemon_console import get_console
    h = _FakeHandler({"cols": 999999})
    h._console_resize()
    check("cols を上限で丸める", get_console().screen.columns <= 500,
          str(get_console().screen.columns))
    check("resize が成功を返す", h.sent.get("status") == "ok", repr(h.sent))


def test_stop_when_not_running() -> None:
    h = _FakeHandler()
    h._stop_console()
    check("走っていなくても stop はエラーにしない", h.sent.get("status") == "ok",
          repr(h.sent))


def test_start_console_rejects_path_escape() -> None:
    """_start_console のパス解決: 実際にアシスタントを起動させず、渡された
    transcript パスだけを記録するスタブに start_console_for を差し替えて検証する"""
    import shadow_clerk._daemon_dashboard_ops_console as _ops_mod
    recorded: list[str] = []
    orig = _ops_mod.start_console_for

    def _stub(transcript_path: str, send_prompt: bool = True) -> bool:
        recorded.append(transcript_path)
        return True

    _ops_mod.start_console_for = _stub
    try:
        good = "transcript-202609071200@Board.txt"
        h = _FakeHandler({"transcript": good})
        h._start_console()
        check("正常なファイル名は output_dir を前置する",
              recorded[-1] == _at(_OUTPUT_DIR, good), recorded[-1])

        for bad in ("..", ".", "/etc/passwd", "notes.md", "../../etc/passwd",
                    "transcript-202609071200@a/b.txt"):
            h = _FakeHandler({"transcript": bad})
            h._start_console()
            check(f"{bad!r} は拒否されて output_path にフォールバックする",
                  recorded[-1] == h.recorder.output_path, recorded[-1])
    finally:
        _ops_mod.start_console_for = orig


def test_start_console_for_always_uses_send_after_ready() -> None:
    """running/停止のどちらでも send_after_ready を使う(I1)。

    「起動済みなら即 write」だと、TUI がまだ起動中に届いた2回目の呼び出し
    (連打・auto_analyze 直後の発話コマンド・start_meeting の重複) が
    起動途中の端末にプロンプトを打ち込んで消してしまう。start_console_for
    は _daemon_console.py に定義されているので、そのモジュールの
    get_console を差し替える。
    """
    import shadow_clerk._daemon_console_meeting as _console_mod
    for running in (True, False):
        fake = _FakeConsole(running=running)
        orig_get_console = _console_mod.get_console
        _console_mod.get_console = lambda: fake  # noqa: B023
        try:
            ok = _console_mod.start_console_for("")
            check(f"成功を返す (running={running})", ok, str(fake.calls))
            check(f"常に send_after_ready を使う (running={running})",
                  any(c.startswith("send_after_ready:") for c in fake.calls), str(fake.calls))
            check(f"write は使わない (running={running})",
                  not any(c.startswith("write:") for c in fake.calls), str(fake.calls))
        finally:
            _console_mod.get_console = orig_get_console


def test_start_console_in_meeting_folder() -> None:
    """会議中のアシスタントは会議のフォルダで起動し、参考フォルダを --add-dir で渡す。別の会議のフォルダで動いていれば起動し直す"""
    import shadow_clerk._daemon_console_meeting as _console_mod
    from shadow_clerk._transcript_layout import TranscriptLayout
    root = os.path.join(os.environ["SHADOW_CLERK_DATA_DIR"], "layout")
    ref = os.path.join(root, "sharable")
    os.makedirs(ref, exist_ok=True)
    path = TranscriptLayout(root).path("transcript-202610011000@acme.txt") or ""
    orig_get_console, orig_load = _console_mod.get_console, _console_mod.load_config
    fake = _FakeConsole(running=True, workdir="/elsewhere")
    _console_mod.get_console = lambda: fake
    _console_mod.load_config = lambda: {"output_directory": root, "ai_reference_dirs": ["sharable"],
                                        "ai_assistant_command": "claude"}
    try:
        _console_mod.start_console_for(path)
        check("会議のフォルダで起動する", fake.workdir == os.path.dirname(path), fake.workdir)
        check("別のフォルダのアシスタントは起動し直す", "stop" in fake.calls, str(fake.calls))
        check("参考フォルダを --add-dir で渡す", ["--add-dir", ref] == fake.argv[1:3], str(fake.argv))
    finally:
        _console_mod.get_console, _console_mod.load_config = orig_get_console, orig_load


def test_start_console_can_skip_the_prompt() -> None:
    """`/resume` で前のセッションを拾いたいときは、端末だけ出して何も打たない"""
    import shadow_clerk._daemon_dashboard_ops_console as _ops_mod
    seen: list[bool] = []
    orig = _ops_mod.start_console_for

    def _stub(transcript_path: str, send_prompt: bool = True) -> bool:
        seen.append(send_prompt)
        return True

    _ops_mod.start_console_for = _stub
    try:
        _FakeHandler({"prompt": False})._start_console()
        check("prompt:false なら初期プロンプトを送らない", seen[-1] is False, str(seen))
        _FakeHandler({})._start_console()
        check("既定は今までどおり送る", seen[-1] is True, str(seen))
        _FakeHandler({"prompt": "no"})._start_console()
        check("false 以外は送る側に倒す", seen[-1] is True, str(seen))
    finally:
        _ops_mod.start_console_for = orig


def test_start_console_for_without_prompt_writes_nothing() -> None:
    import shadow_clerk._daemon_console_meeting as _console_mod
    fake = _FakeConsole(running=False)
    orig_get_console = _console_mod.get_console
    _console_mod.get_console = lambda: fake
    try:
        ok = _console_mod.start_console_for("", send_prompt=False)
        check("起動は成功する", ok, str(fake.calls))
        check("端末は起こす", "start_if_stopped" in fake.calls, str(fake.calls))
        check("何も打ち込まない",
              not any(c.startswith(("send_after_ready:", "write:")) for c in fake.calls),
              str(fake.calls))
    finally:
        _console_mod.get_console = orig_get_console


def test_launch_button_is_on_the_console() -> None:
    from shadow_clerk._daemon_dashboard_html import _HTML_TEMPLATE as H
    from shadow_clerk._daemon_dashboard_js_console import _JS_TEMPLATE_CONSOLE as J
    from shadow_clerk._i18n_ja import STRINGS_JA
    from shadow_clerk._i18n_en import STRINGS_EN
    check("コンソールに起動ボタンがある",
          'id="btnConsoleLaunch"' in H and 'onclick="launchConsole()"' in H, "")
    fn = J[J.index("async function launchConsole("):J.index("async function stopConsole(")]
    check("初期プロンプト無しで叩く", "prompt:false" in fn, "")
    check("押したらコンソールタブを開く", "switchLogTab('console')" in fn, "")
    upd = J[J.index("function updateConsoleStatus("):J.index("async function launchConsole(")]
    check("走っている間は隠す", "btnConsoleLaunch" in upd and "running?'none':''" in upd, "")
    for k in ("dash.console_launch", "dash.console_launch_title"):
        check(f"i18n に {k} がある", k in STRINGS_JA and k in STRINGS_EN, "")


def test_console_input_rejects_cross_origin() -> None:
    """C2: Origin が自分自身と異なる POST を拒否する(CSRF)"""
    h = _FakeHandler({"data": "x"}, headers={
        "Origin": "http://evil.example", "Host": "localhost:8765"})
    h._console_input()
    check("クロスオリジンの Origin を拒否する", h.sent.get("status") == "error", repr(h.sent))


def test_console_input_allows_same_origin() -> None:
    """C2: Origin が自分自身と一致する POST は通す"""
    h = _FakeHandler({"data": ""}, headers={
        "Origin": "http://localhost:8765", "Host": "localhost:8765"})
    h._console_input()
    check("同一オリジンの Origin は通す", h.sent.get("status") == "ok", repr(h.sent))


def test_console_input_allows_missing_origin() -> None:
    """C2: Origin ヘッダが無い POST(curl 等)は通す"""
    h = _FakeHandler({"data": ""})
    h._console_input()
    check("Origin ヘッダが無ければ通す(curl 経路)", h.sent.get("status") == "ok", repr(h.sent))


def test_console_body_rejects_non_dict_json() -> None:
    """I3: dict でない JSON ボディ([1,2] や "x")でも 500 にならずエラー応答する"""
    for bad_body in ([1, 2], "x", 42):
        h = _FakeHandler(bad_body)
        h._console_input()
        check(f"非 dict ボディ {bad_body!r} はエラー応答する",
              h.sent.get("status") == "error", repr(h.sent))


def test_role_routes_to_console() -> None:
    import shadow_clerk._daemon_dashboard_ops_console as ops_mod
    from shadow_clerk.domain import ConsoleRole
    got: list[ConsoleRole] = []
    fake = _FakeConsole(running=True)
    orig = ops_mod.get_console
    ops_mod.get_console = lambda role=ConsoleRole.ASSISTANT: (got.append(role), fake)[1]
    try:
        h = _FakeHandler({"data": "x", "role": "talk"})
        h._console_input()
        check("input は指定の役割へ", got[-1] is ConsoleRole.TALK and fake.calls[-1] == "write:x", repr(got))
        h = _FakeHandler({"data": "y"})
        h._console_input()
        check("role 省略は assistant", got[-1] is ConsoleRole.ASSISTANT)
        h = _FakeHandler({"data": "z", "role": "nope"})
        h._console_input()
        check("未知の role は拒否", h.sent.get("status") == "error" and fake.calls[-1] == "write:y", repr(h.sent))
        h = _FakeHandler()
        h.path = "/api/console?role=talk"
        fake.snapshot = lambda: {"role": "talk"}
        h._serve_console()
        check("GET も role で選ぶ", got[-1] is ConsoleRole.TALK and h.sent == {"role": "talk"}, repr(h.sent))
    finally:
        ops_mod.get_console = orig


def test_talk_start_uses_talk_workdir() -> None:
    """talk タブからの起動も talk mode と同じ作業ディレクトリ。違うと開始時に起動し直される"""
    import shadow_clerk._daemon_dashboard_ops_console as ops_mod
    fake = _FakeConsole(running=False)
    orig_get, orig_load = ops_mod.get_console, ops_mod.load_config
    with tempfile.TemporaryDirectory() as tmp:
        ops_mod.get_console = lambda role=None: fake
        ops_mod.load_config = lambda: {"talk_workdir": tmp, "ai_assistant_workdir": ""}
        try:
            _FakeHandler({"role": "talk"})._start_console()
            check("talk の起動は talk_workdir で", getattr(fake, "workdir", None) == tmp,
                  repr(getattr(fake, "workdir", None)))
        finally:
            ops_mod.get_console, ops_mod.load_config = orig_get, orig_load


def main() -> int:
    test_input_rejects_remote()
    test_input_rejects_non_string()
    test_input_rejects_oversized()
    test_serve_console_shape()
    test_serve_console_rejects_remote()
    test_resize_clamps()
    test_stop_when_not_running()
    test_start_console_rejects_path_escape()
    test_start_console_for_always_uses_send_after_ready()
    test_start_console_in_meeting_folder()
    test_start_console_can_skip_the_prompt()
    test_start_console_for_without_prompt_writes_nothing()
    test_launch_button_is_on_the_console()
    test_console_input_rejects_cross_origin()
    test_console_input_allows_same_origin()
    test_console_input_allows_missing_origin()
    test_console_body_rejects_non_dict_json()
    test_role_routes_to_console()
    test_talk_start_uses_talk_workdir()
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
