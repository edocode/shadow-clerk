"""会議ごとの AI コンソール起動（回をまたぐ起動し直しと session-id）の検証

実行: uv run python tests/test_console_meeting.py
"""
from __future__ import annotations
import os
import tempfile
import time

os.environ.setdefault(
    "SHADOW_CLERK_DATA_DIR",
    os.path.join(tempfile.gettempdir(), "shadow-clerk-console-meeting-test"))
os.makedirs(os.environ["SHADOW_CLERK_DATA_DIR"], exist_ok=True)

import shadow_clerk._daemon_console_meeting as mod  # noqa: E402
from shadow_clerk._transcript_layout import TranscriptLayout  # noqa: E402
from shadow_clerk.domain.ai_assistant import AiAssistantConfig  # noqa: E402

results: list[bool] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" -- {detail}" if detail and not ok else ""))


class _Fake:
    def __init__(self) -> None:
        self.running = False
        self.workdir = self.transcript = ""
        self.argv: list[str] = []
        self.stops = self.screen_seq = 0

    def is_running(self) -> bool:
        return self.running

    def stop(self) -> None:
        self.running, self.stops = False, self.stops + 1

    def start_if_stopped(self, argv: list[str], workdir: str) -> tuple[bool, bool]:
        started = not self.running
        if started:
            self.argv, self.workdir = argv, workdir
        self.running = True
        return True, started

    def send_after_ready(self, text: str) -> None:
        pass

    def emit_auto_started(self) -> None:
        pass


def _session_id(argv: list[str]) -> str:
    return argv[argv.index("--session-id") + 1] if "--session-id" in argv else ""


def _summary(transcript: str) -> str:
    tn = mod.TranscriptName.parse(os.path.basename(transcript))
    assert tn is not None
    return os.path.join(os.path.dirname(transcript), tn.summary_filename)


def test_pending_handover(fake: _Fake, first: str, second: str) -> None:
    """PTY に頼んだ議事録が、次の会議の起動で消されたら --resume に引き継ぐ"""
    handed: list[tuple] = []
    fails: list[int] = []
    orig = mod.handoff_summary
    mod.handoff_summary = lambda *a: handed.append(a)  # type: ignore[assignment]

    def _scenario(write_summary: bool = False, keep_served: bool = True) -> None:
        handed.clear()
        fails.clear()
        fake.stop()
        mod.served.clear()
        if os.path.exists(_summary(first)):
            os.remove(_summary(first))
        mod.start_console_for(first)
        if not keep_served:
            mod.served.clear()
        ok = mod.request_summary_from_console(first, lambda: fails.append(1), lambda _m: None)
        check("経路 1 で PTY に頼む", ok and not handed, repr(handed))
        if write_summary:
            with open(_summary(first), "w", encoding="utf-8") as f:
                f.write("# 議事録\n")
            now = time.time() + 1  # ファイル時刻の粒度は time.time() より粗いことがある
            os.utime(_summary(first), (now, now))
        mod.start_console_for(second)

    try:
        _scenario()
        check("次の会議の起動で前の回の依頼を handoff する", len(handed) == 1 and not fails, f"{handed} {fails}")
        check("handoff は前の回の transcript と session-id",
              bool(handed) and handed[0][0] == first
              and handed[0][1] == mod.served.get(os.path.basename(first)), repr(handed))
        check("on_fail を handoff に渡す", bool(handed) and callable(handed[0][3]), repr(handed))
        mod.start_console_for(first)
        check("handoff した依頼は残さない（二度引き継がない）", len(handed) == 1, repr(handed))

        _scenario(write_summary=True)
        check("summary が出来ていれば引き継がない", not handed and not fails, f"{handed} {fails}")

        _scenario(keep_served=False)
        check("served が無ければ on_fail", not handed and fails == [1], f"{handed} {fails}")

        orig_timeout, mod.HANDOFF_TIMEOUT_SEC = mod.HANDOFF_TIMEOUT_SEC, 0.2
        orig_recheck, mod._PENDING_RECHECK_SEC = mod._PENDING_RECHECK_SEC, 0.1
        try:
            handed.clear()
            fails.clear()
            open(first, "a", encoding="utf-8").close()
            mod.start_console_for(first)
            fake = mod.get_console()
            mod.request_summary_from_console(first, lambda: fails.append(1), lambda _m: None)
            for _ in range(8):  # 画面が動いている＝まだ書いている
                time.sleep(0.05)
                fake.screen_seq += 1
            check("書いている途中の端末があれば、時間を過ぎても待つ", not fails and not handed, f"{handed} {fails}")
            time.sleep(0.5)
            check("端末が止まったままなら on_fail。同じ会話を --resume しない", fails == [1] and not handed, f"{handed} {fails}")

            fails.clear()
            mod.request_summary_from_console(first, lambda: fails.append(1), lambda _m: None)
            fake.stop()
            time.sleep(0.5)
            check("端末を閉じていれば handoff する", len(handed) == 1 and not fails, f"{handed} {fails}")
        finally:
            mod.HANDOFF_TIMEOUT_SEC, mod._PENDING_RECHECK_SEC = orig_timeout, orig_recheck
    finally:
        mod.handoff_summary = orig  # type: ignore[assignment]
        mod.served.clear()


def main() -> None:
    root = os.path.join(os.environ["SHADOW_CLERK_DATA_DIR"], "meeting-layout")
    os.makedirs(root, exist_ok=True)
    first = TranscriptLayout(root).path("transcript-202612161000@週次定例.txt") or ""
    second = TranscriptLayout(root).path("transcript-202612161100@週次定例.txt") or ""
    fake = _Fake()
    cfg = {"output_directory": root, "ai_assistant_command": "claude"}
    orig = mod.get_console, mod.load_config
    mod.get_console, mod.load_config = lambda: fake, lambda: cfg
    try:
        mod.start_console_for(first)
        sid1 = _session_id(fake.argv)
        check("--session-id を付けて起動する", bool(sid1), str(fake.argv))
        rec = mod.served.get(os.path.basename(first))
        check("served に argv ごと記録する", rec is not None and rec.session_id == sid1 and rec.argv == fake.argv)
        check("served の workdir は回のフォルダ", rec is not None and rec.workdir == os.path.dirname(first))

        mod.start_console_for(first)
        check("同じ transcript なら止めない", fake.stops == 0, str(fake.stops))

        check("同じフォルダの次の回", os.path.dirname(first) == os.path.dirname(second))
        mod.start_console_for(second)
        sid2 = _session_id(fake.argv)
        check("次の回では 1 回止めて起動し直す", fake.stops == 1, str(fake.stops))
        check("新しい session-id で起動する", sid2 and sid2 != sid1, f"{sid1} {sid2}")
        check("両方の回を控えている", {os.path.basename(first), os.path.basename(second)} <= set(mod.served))

        mod.served.clear()
        third = TranscriptLayout(root).path("transcript-202612161200@週次定例.txt") or ""
        mod.start_console_for(third, send_prompt=False)
        check("send_prompt=False でも別の回なら起動し直す", fake.stops == 2, str(fake.stops))
        check("send_prompt=False は --session-id を付けない", "--session-id" not in fake.argv, str(fake.argv))
        check("send_prompt=False は served に残さない", not mod.served, str(mod.served))

        cfg["ai_assistant_command"] = "codex"
        fake.stop()
        mod.start_console_for(first)
        check("claude 以外には --session-id を付けない", "--session-id" not in fake.argv, str(fake.argv))
        check("claude 以外は served に残さない", os.path.basename(first) not in mod.served, str(mod.served))

        cfg["ai_assistant_command"] = "claude"
        test_pending_handover(fake, first, second)
    finally:
        mod.get_console, mod.load_config = orig

    check("is_claude: claude", AiAssistantConfig.from_config({"ai_assistant_command": "~/bin/claude"}).is_claude)
    check("is_claude: codex", not AiAssistantConfig.from_config({"ai_assistant_command": "codex"}).is_claude)
    print(f"\n{sum(results)}/{len(results)} passed")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
