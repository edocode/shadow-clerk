"""前の回の議事録を、その回のアシスタントに裏で書かせる（headless 引き継ぎ）の検証

実行: uv run python tests/test_console_handoff.py
"""
from __future__ import annotations
import json
import os
import subprocess
import tempfile
from collections.abc import Callable

os.environ.setdefault(
    "SHADOW_CLERK_DATA_DIR",
    os.path.join(tempfile.gettempdir(), "shadow-clerk-console-handoff-test"))
os.makedirs(os.environ["SHADOW_CLERK_DATA_DIR"], exist_ok=True)
os.environ.pop("MEETING_CONFIG", None)

import shadow_clerk._daemon_console_handoff as ho  # noqa: E402
import shadow_clerk._daemon_console_meeting as cm  # noqa: E402
from shadow_clerk._daemon_console import get_console  # noqa: E402
from shadow_clerk._daemon_console_meeting import ServedConsole  # noqa: E402
from shadow_clerk._transcript_layout import TranscriptLayout  # noqa: E402
from shadow_clerk._transcript_name import TranscriptName  # noqa: E402

results: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" -- {detail}" if detail and not ok else ""))


ROOT = os.path.join(os.environ["SHADOW_CLERK_DATA_DIR"], "handoff")
os.makedirs(ROOT, exist_ok=True)
FIRST = TranscriptLayout(ROOT).path("transcript-202612161000@週次定例.txt") or ""
SECOND = TranscriptLayout(ROOT).path("transcript-202612161100@週次定例.txt") or ""
SERVED = ServedConsole(os.path.dirname(FIRST), "S",
                       ["claude", "--add-dir", "/r", "--session-id", "S"])


def _summary_path(transcript: str) -> str:
    tn = TranscriptName.parse(os.path.basename(transcript))
    assert tn is not None
    return os.path.join(os.path.dirname(transcript), tn.summary_filename)


def _run(returncode: int = 0, result: str = "", write_summary: bool = True,
         timeout: bool = False, oserror: bool = False,
         stdout: str | None = None, stale: bool = False) -> Callable[..., subprocess.CompletedProcess]:
    def fake(argv: list[str], **kw: object) -> subprocess.CompletedProcess:
        _run.calls.append((argv, kw))  # type: ignore[attr-defined]
        if timeout:
            raise subprocess.TimeoutExpired(argv, 900)
        if oserror:
            raise FileNotFoundError("claude")
        if write_summary:
            with open(_summary_path(FIRST), "w", encoding="utf-8") as f:
                f.write("# 議事録\n")
        if stale:
            os.utime(_summary_path(FIRST), (0, 0))
        out = json.dumps({"result": result}) if stdout is None else stdout
        return subprocess.CompletedProcess(argv, returncode, out, "")
    return fake


def _handoff(publish_to: str | None, notify: Callable[[str], None] | None = None,
             **run: object) -> tuple[list[str], int, list]:
    if os.path.exists(_summary_path(FIRST)):
        os.remove(_summary_path(FIRST))
    _run.calls = []  # type: ignore[attr-defined]
    notes: list[str] = []
    fails: list[int] = []
    orig = ho.subprocess.run
    ho.subprocess.run = _run(**run)  # type: ignore[assignment,arg-type]
    try:
        th = ho.handoff_summary(FIRST, SERVED, publish_to, lambda: fails.append(1), notify or notes.append)
        th.join(5)
    finally:
        ho.subprocess.run = orig  # type: ignore[assignment]
    return notes, len(fails), _run.calls  # type: ignore[attr-defined]


def test_argv() -> None:
    argv = ho.handoff_argv(SERVED, "PROMPT", "notion")
    check("--session-id を含まない", "--session-id" not in argv, str(argv))
    check("起動時の引数を引き継ぐ", argv[:3] == ["claude", "--add-dir", "/r"], str(argv))
    joined = " ".join(argv)
    check("-p --resume S --permission-mode acceptEdits --output-format json",
          "-p --resume S --permission-mode acceptEdits --output-format json" in joined, joined)
    check("notion の公開ツールを許可", "--allowedTools mcp__claude_ai_Notion mcp__notion" in joined, joined)
    check("最後が prompt（-- の後ろ）", argv[-2:] == ["--", "PROMPT"], str(argv))
    plain = ho.handoff_argv(SERVED, "PROMPT", None)
    check("公開しないなら --allowedTools を足さない", "--allowedTools" not in plain, str(plain))
    art = ho.handoff_argv(SERVED, "PROMPT", "artifact")
    check("artifact の公開ツール", art[art.index("--allowedTools") + 1] == "mcp__claude-artifacts", str(art))


def test_success_with_url() -> None:
    notes, fails, calls = _handoff("artifact", result="公開しました\nhttps://example.com/x")
    check("URL を通知する", len(notes) == 1 and "https://example.com/x" in notes[0], repr(notes))
    check("on_fail は呼ばない", fails == 0)
    argv, kw = calls[0]
    check("cwd は served.workdir", kw.get("cwd") == SERVED.workdir, repr(kw))
    check("タイムアウトは 900 秒", kw.get("timeout") == 900, repr(kw))
    env = kw.get("env") or {}
    check("env を明示し、親のセッションマーカー (CLAUDECODE) が無い", "env" in kw and "CLAUDECODE" not in env, "")
    check("env に SHADOW_CLERK_URL がある", env.get("SHADOW_CLERK_URL") == "http://localhost:9999", "")
    check("依頼文に URL の出力を頼む", "URL を最後の行に出力してください" in argv[-1], argv[-1])
    check("依頼文に出力先を明示", _summary_path(FIRST) in argv[-1], argv[-1])


def test_publish_without_url() -> None:
    notes, fails, _ = _handoff("notion", result="作りました")
    check("公開失敗を通知する", len(notes) == 1 and "公開" in notes[0], repr(notes))
    check("summary があれば on_fail は呼ばない", fails == 0)


def test_no_publish() -> None:
    notes, fails, calls = _handoff(None, result="作りました")
    check("公開なしは完了の通知", len(notes) == 1 and "議事録を生成しました" in notes[0], repr(notes))
    check("公開なしは URL を頼まない", "URL" not in calls[0][0][-1], calls[0][0][-1])
    check("on_fail は呼ばない", fails == 0)


def test_failures() -> None:
    notes, fails, _ = _handoff("artifact", result="https://example.com/x", write_summary=False)
    check("summary が無ければ on_fail 1 回", fails == 1 and not notes, f"{fails} {notes}")
    notes, fails, _ = _handoff("artifact", stale=True)
    check("前に作った議事録が残っているだけなら on_fail", fails == 1 and not notes, f"{fails} {notes}")
    notes, fails, _ = _handoff("artifact", returncode=1)
    check("終了コード ≠ 0 は on_fail 1 回", fails == 1 and not notes, f"{fails} {notes}")
    notes, fails, _ = _handoff("artifact", timeout=True)
    check("TimeoutExpired は on_fail 1 回", fails == 1 and not notes, f"{fails} {notes}")
    notes, fails, _ = _handoff("artifact", oserror=True)
    check("OSError は on_fail 1 回", fails == 1 and not notes, f"{fails} {notes}")
    notes, fails, _ = _handoff(None, stdout="not json")
    check("JSON でない stdout でも summary があれば完了の通知", fails == 0 and len(notes) == 1, f"{fails} {notes}")


def test_unexpected_errors() -> None:
    plain = ho.handoff_argv(SERVED, "PROMPT", "bogus")
    check("未知の publish_to でも例外にしない（許可ツールなし）", "--allowedTools" not in plain, str(plain))
    notes, fails, calls = _handoff("bogus", result="作りました")
    check("未知の publish_to でも議事録は書かせる", len(calls) == 1 and fails == 0 and len(notes) == 1,
          f"{calls} {fails} {notes}")

    console = get_console()

    def _boom() -> dict[str, str]:
        raise RuntimeError("child_env")
    console.child_env = _boom  # type: ignore[method-assign]
    try:
        notes, fails, _ = _handoff("artifact")
    finally:
        del console.child_env
    check("想定外の例外（child_env）でも on_fail 1 回", fails == 1 and not notes, f"{fails} {notes}")

    def _bad_notify(_m: str) -> None:
        raise RuntimeError("notify")
    notes, fails, _ = _handoff(None, notify=_bad_notify)
    check("summary が出来た後の通知失敗では on_fail しない", fails == 0, str(fails))


class _Console:
    def __init__(self, running: bool, transcript: str) -> None:
        self.running, self.transcript, self.sent = running, transcript, []

    def is_running(self) -> bool:
        return self.running

    def send_after_ready(self, text: str) -> None:
        self.sent.append(text)


def _route(console: _Console, served: dict[str, ServedConsole], transcript: str) -> tuple[bool, list]:
    handed: list = []
    orig = cm.get_console, cm.handoff_summary, dict(cm.served)
    cm.get_console = lambda: console  # type: ignore[assignment]
    cm.handoff_summary = lambda *a: handed.append(a)  # type: ignore[assignment]
    cm.served.clear()
    cm.served.update(served)
    try:
        ok = cm.request_summary_from_console(transcript, lambda: None, lambda _m: None)
    finally:
        cm.get_console, cm.handoff_summary = orig[0], orig[1]
        cm.served.clear()
        cm.served.update(orig[2])
    return ok, handed


def test_routes() -> None:
    first, second = os.path.basename(FIRST), os.path.basename(SECOND)
    con = _Console(True, first)
    ok, handed = _route(con, {first: SERVED}, FIRST)
    check("経路 1: この回を見ているコンソールに頼む", ok and len(con.sent) == 1 and not handed, f"{con.sent} {handed}")

    con = _Console(True, second)
    ok, handed = _route(con, {first: SERVED}, FIRST)
    check("経路 2: コンソールは次の回 → handoff", ok and not con.sent and len(handed) == 1, f"{con.sent} {handed}")
    check("経路 2: 前の回の session-id を使う（同じフォルダの続き回）",
          bool(handed) and handed[0][1].session_id == "S", repr(handed))
    check("経路 2: 公開設定（既定 artifact）を渡す", bool(handed) and handed[0][2] == "artifact", repr(handed))

    ok, handed = _route(_Console(False, ""), {first: SERVED}, FIRST)
    check("経路 2: コンソールが止まっていても handoff", ok and len(handed) == 1, repr(handed))

    con = _Console(True, second)
    ok, handed = _route(con, {}, FIRST)
    check("経路 3: served に無ければ False", not ok and not handed and not con.sent, f"{con.sent} {handed}")


def main() -> None:
    os.environ["CLAUDECODE"] = "1"  # 親 Claude Code の中で動くデーモンを模す
    get_console().set_dashboard_url("http://localhost:9999")
    test_argv()
    test_success_with_url()
    test_publish_without_url()
    test_no_publish()
    test_failures()
    test_unexpected_errors()
    test_routes()
    print(f"\n{sum(results)}/{len(results)} passed")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
