"""拡張の switchView（次の会議への切り替え待ちのバッジと通知）を node で検証する

- pending_switch があり deferred でなければ badge は ⇄。通知は同じ event_id では 2 回出さない
- deferred / pending_switch 無しは badge 空 + 通知を消す。daemon に届かない（null）ときは何も消さない

実行: uv run python tests/test_extension_switch.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

if shutil.which("node") is None:
    print("[SKIP] node が無いため実行しない")
    sys.exit(0)

_SWITCH = (Path(__file__).resolve().parent.parent / "extension" / "switch.js").as_uri()
results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


_BODY = """
const m = await import(%r);
const p = (d) => ({pending_switch: {event_id: "e1", meeting: "m", summary: "s", deferred: d}});
console.log(JSON.stringify({
  badge: m.SWITCH_BADGE,
  fresh: m.switchView(p(false), null),
  same: m.switchView(p(false), "e1"),
  other: m.switchView(p(false), "e0"),
  deferred: m.switchView(p(true), null),
  none: m.switchView({pending_switch: null}, "e1"),
  unreachable: m.switchView(null, "e1"),
}));
""" % _SWITCH

proc = subprocess.run(["node", "--input-type=module", "-e", _BODY], capture_output=True, text=True, timeout=30)
if proc.returncode != 0:
    check("node が実行できる", False, proc.stderr)
    sys.exit(1)
out = json.loads(proc.stdout)
check("SWITCH_BADGE は ⇄", out["badge"] == "⇄")
check("未通知の pending_switch は ⇄ と通知", out["fresh"] == {"badge": "⇄", "notifyId": "e1", "clearNotify": False}, str(out["fresh"]))
check("同じ event_id は通知しない", out["same"] == {"badge": "⇄", "notifyId": None, "clearNotify": False}, str(out["same"]))
check("別の event_id は通知する", out["other"]["notifyId"] == "e1")
check("deferred は badge 空で通知を消す", out["deferred"] == {"badge": "", "notifyId": None, "clearNotify": True}, str(out["deferred"]))
check("pending_switch 無しは badge 空で通知を消す", out["none"] == {"badge": "", "notifyId": None, "clearNotify": True}, str(out["none"]))
check("daemon に届かないときは badge 空・通知は触らない", out["unreachable"] == {"badge": "", "notifyId": None, "clearNotify": False}, str(out["unreachable"]))
sys.exit(0 if all(results) else 1)
