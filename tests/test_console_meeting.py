"""会議ごとの AI コンソール起動（回をまたぐ起動し直しと session-id）の検証

実行: uv run python tests/test_console_meeting.py
"""
from __future__ import annotations
import os
import tempfile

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
        self.stops = 0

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
    finally:
        mod.get_console, mod.load_config = orig

    check("is_claude: claude", AiAssistantConfig.from_config({"ai_assistant_command": "~/bin/claude"}).is_claude)
    check("is_claude: codex", not AiAssistantConfig.from_config({"ai_assistant_command": "codex"}).is_claude)
    print(f"\n{sum(results)}/{len(results)} passed")
    raise SystemExit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
