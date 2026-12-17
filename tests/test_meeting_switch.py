"""会議切り替え判定（QuietRule / PendingSwitch）の検証

実行: uv run python tests/test_meeting_switch.py
"""
from __future__ import annotations
import datetime
import os
import sys
import tempfile

from shadow_clerk.domain.meeting_switch import PendingSwitch, QuietRule

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


def _write(path: str, body: str, prefix: str = "") -> None:
    with open(path, "wb") as f:
        f.write(prefix.encode("utf-8") + body.encode("utf-8"))


def main() -> int:
    d = tempfile.mkdtemp()
    p = os.path.join(d, "t.txt")
    now = datetime.datetime(2026, 12, 16, 11, 0, 0)
    rule = QuietRule(3, 30)
    base = (
        "[2026-12-16 10:56:00] [相手] " + "あ" * 100 + "\n"
        "--- 会議開始 週次定例 ---\n"
        "[2026-12-16 10:58:00] [自分] お疲れさまでした\n"
        "[2026-12-16 10:59:30] [相手A] はい\n"
    )
    _write(p, base)
    check("窓内の文字数", rule.recent_chars(p, now) == 10, str(rule.recent_chars(p, now)))
    check("静かなら is_quiet", rule.is_quiet(p, now) is True)

    _write(p, base + "[2026-12-16 10:59:40] [相手] " + "い" * 31 + "\n")
    check("31 文字足すと is_quiet False", rule.is_quiet(p, now) is False)

    _write(p, "[2026-12-16 10:57:00] [自分] ちょうど\n")
    check("境界の行は数える", rule.recent_chars(p, now) == 4, str(rule.recent_chars(p, now)))

    check("ファイル無しは 0", rule.recent_chars(os.path.join(d, "none"), now) == 0)

    old = "[2026-12-16 09:00:00] [相手] " + "あ" * 100 + "\n"
    _write(p, base, prefix=old * 12000)
    check("1MB 超の前置きでも同じ", os.path.getsize(p) > 1_000_000 and rule.recent_chars(p, now) == 10,
          str(rule.recent_chars(p, now)))

    check("from_config 既定", QuietRule.from_config({}) == QuietRule(3, 30))
    check("from_config 文字列/数値",
          QuietRule.from_config({"gcal_switch_window_minutes": "5", "gcal_switch_max_chars": 10}) == QuietRule(5, 10))
    check("from_config 不正値は既定", QuietRule.from_config({"gcal_switch_max_chars": "x"}) == QuietRule(3, 30))

    ps = PendingSwitch("e1", "週次定例", "要約", "2026-12-16T11:00", "2026-12-16T12:00")
    check("defer", ps.defer().deferred is True and ps.deferred is False)
    check("to_dict キー", list(ps.to_dict()) == ["event_id", "meeting", "summary", "start", "end", "deferred"])
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
