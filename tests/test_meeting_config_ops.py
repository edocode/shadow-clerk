"""mtg 設定エンドポイントの検証

実行: uv run python tests/test_meeting_config_ops.py
"""
from __future__ import annotations
import io
import json
import os
import tempfile

import yaml

DATA = os.path.join(tempfile.gettempdir(), "shadow-clerk-meetingcfg-test")
os.makedirs(DATA, exist_ok=True)
os.environ.setdefault("SHADOW_CLERK_DATA_DIR", DATA)
# 実際の ~/.config/mtg/config.yaml を触らないよう、テスト用の設定に固定する
os.environ["MEETING_CONFIG"] = os.path.join(DATA, "mtg.yaml")
with open(os.environ["MEETING_CONFIG"], "w", encoding="utf-8") as _f:
    _f.write("defaults:\n  workdir: ~/meeting-analysis\nmeetings: []\n")

from shadow_clerk._daemon_dashboard_ops_console import (  # noqa: E402
    _DashboardHandlerConsoleOps as Ops)

results: list[bool] = []



def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


class _FakeHandler(Ops):
    def __init__(self, body: dict | None = None, client: str = "127.0.0.1") -> None:
        raw = json.dumps(body or {}).encode("utf-8")
        self.path = "/api/meeting-config"
        self.client_address = (client, 1)
        self.headers = {"Content-Length": str(len(raw))}
        self.rfile = io.BytesIO(raw)
        self.sent: dict = {}
        self.recorder = type("R", (), {"_output_dir": DATA, "output_path": ""})()

    def _send_json(self, data: dict) -> None:
        self.sent = data


def test_serve_shape() -> None:
    h = _FakeHandler()
    h._serve_meeting_config()
    for key in ("path", "default_workdir", "rules"):
        check(f"{key} を返す", key in h.sent, repr(sorted(h.sent)))


def test_upsert_then_read_back() -> None:
    h = _FakeHandler({"pattern": "Board", "workdir": "/tmp"})
    h._save_meeting_config()
    check("保存が成功する", h.sent.get("status") == "ok", repr(h.sent))
    h2 = _FakeHandler()
    h2._serve_meeting_config()
    rules = h2.sent.get("rules") or []
    check("保存したルールが読める",
          any(r["pattern"] == "Board" and r["workdir"] == "/tmp" for r in rules),
          repr(rules))


def test_delete() -> None:
    _FakeHandler({"pattern": "Gone", "workdir": "/x"})._save_meeting_config()
    h = _FakeHandler({"pattern": "Gone", "delete": True})
    h._save_meeting_config()
    h2 = _FakeHandler()
    h2._serve_meeting_config()
    check("削除できる",
          all(r["pattern"] != "Gone" for r in (h2.sent.get("rules") or [])),
          repr(h2.sent.get("rules")))


def test_invalid_regex_rejected() -> None:
    h = _FakeHandler({"pattern": "[", "workdir": "/x"})
    h._save_meeting_config()
    check("不正な正規表現は保存しない", h.sent.get("status") == "error", repr(h.sent))


def test_empty_pattern_rejected() -> None:
    h = _FakeHandler({"pattern": "", "workdir": "/x"})
    h._save_meeting_config()
    check("空の pattern は保存しない", h.sent.get("status") == "error", repr(h.sent))


def test_remote_rejected() -> None:
    h = _FakeHandler({"pattern": "P", "workdir": "/x"}, client="10.0.0.1")
    h._save_meeting_config()
    check("外部からの保存を拒否する", h.sent.get("status") == "error", repr(h.sent))


def test_meeting_category_moves_folder() -> None:
    import shutil
    from shadow_clerk._transcript_layout import TranscriptLayout
    for category in ("private", "sharable"):
        shutil.rmtree(os.path.join(DATA, category), ignore_errors=True)
    layout = TranscriptLayout(DATA)
    src = layout.path("transcript-202610011000@区分テスト.txt") or ""
    with open(src, "w", encoding="utf-8") as f:
        f.write("x\n")
    check("新しい会議は既定の区分に置く", os.path.dirname(src) == os.path.join(DATA, "private", "区分テスト"), src)
    h = _FakeHandler({"meetings": ["区分テスト"], "set": {"category": "sharable"}})
    h._save_meeting_settings()
    moved = os.path.join(DATA, "sharable", "区分テスト", "transcript-202610011000@区分テスト.txt")
    check("区分を変えるとフォルダごと移る", h.sent.get("status") == "ok" and os.path.isfile(moved)
          and not os.path.exists(os.path.dirname(src)), repr(h.sent))
    h = _FakeHandler()
    h.path = "/api/meeting-settings?meeting=%E5%8C%BA%E5%88%86%E3%83%86%E3%82%B9%E3%83%88"
    h._serve_meeting_settings()
    check("区分と区分の一覧を返す", h.sent["meetings"][0]["category"] == "sharable"
          and h.sent["categories"] == ["private", "sharable", "isolated"], repr(h.sent))
    h = _FakeHandler({"meetings": ["区分テスト"], "set": {"category": "nope"}})
    h._save_meeting_settings()
    check("知らない区分は拒否する", h.sent.get("status") == "error", repr(h.sent))
    h = _FakeHandler({"meetings": ["区分テスト"], "set": {"category": "private"}})
    h.recorder.output_path = moved
    h._save_meeting_settings()
    check("記録中の会議は移さない", h.sent.get("status") == "error" and os.path.isfile(moved), repr(h.sent))


def test_meeting_settings() -> None:
    h = _FakeHandler({"meetings": ["週次定例", "1on1 alice"], "set": {"publish": False, "publish_advice": True, "analyze": False}})
    h._save_meeting_settings()
    check("まとめて保存できる", h.sent.get("status") == "ok", repr(h.sent))
    h = _FakeHandler()
    h.path = "/api/meeting-settings?meeting=%E9%80%B1%E6%AC%A1%E5%AE%9A%E4%BE%8B&meeting=other"
    h._serve_meeting_settings()
    got = {m["name"]: m for m in h.sent.get("meetings", [])}
    check("会議ごとの値を返す",
          got["週次定例"]["publish"] is False and got["週次定例"]["publish_advice"] is True
          and got["週次定例"]["shared"] is False and got["other"]["matched"] == "(defaults)"
          and got["other"]["publish_advice"] is False, repr(got))
    check("AI分析の有無を返す", got["週次定例"]["analyze"] is False and got["other"]["analyze"] is None, repr(got))
    h = _FakeHandler({"meetings": ["週次定例"], "set": {"analyze": "default"}})
    h._save_meeting_settings()
    with open(os.environ["MEETING_CONFIG"], encoding="utf-8") as f:
        rule = next(m for m in yaml.safe_load(f)["meetings"] if m["pattern"] == "^週次定例$")
    check("analyze: default で会議のルールから analyze を消す", h.sent.get("status") == "ok" and "analyze" not in rule, repr(rule))
    h = _FakeHandler()
    h.path = "/api/meeting-settings?meeting=%E9%80%B1%E6%AC%A1%E5%AE%9A%E4%BE%8B"
    h._serve_meeting_settings()
    check("消したあとの GET は analyze: null", h.sent["meetings"][0]["analyze"] is None, repr(h.sent))
    for body, label in (({"meetings": [], "set": {}}, "会議なし"), ({"meetings": ["x"], "set": {"publish_to": "x"}}, "不正な値"),
                        ({"meetings": [3], "set": {}}, "文字列でない会議名")):
        h = _FakeHandler(body)
        h._save_meeting_settings()
        check(f"{label}は拒否", h.sent.get("status") == "error", repr(h.sent))
    h = _FakeHandler({"meetings": ["x"], "set": {"publish": True}}, client="10.0.0.1")
    h._save_meeting_settings()
    check("外部からのまとめて保存を拒否する", h.sent.get("status") == "error", repr(h.sent))


def test_meeting_context() -> None:
    from shadow_clerk.domain.meeting_config import MeetingConfig
    text = "acme 社との契約更新\n参考: https://example.com/a\n"
    h = _FakeHandler({"meetings": ["メモ会議"], "set": {"context": text}})
    h._save_meeting_settings()
    h = _FakeHandler()
    h.path = "/api/meeting-settings?meeting=%E3%83%A1%E3%83%A2%E4%BC%9A%E8%AD%B0"
    h._serve_meeting_settings()
    want = "acme 社との契約更新\n参考: https://example.com/a"
    check("context_roundtrip: 改行と URL を保ったまま返す（末尾の空白は落とす）",
          h.sent["meetings"][0]["context"] == want and MeetingConfig.load().resolve("メモ会議")["context"] == want,
          repr(h.sent["meetings"][0].get("context")))
    h = _FakeHandler({"meetings": ["メモ会議"], "set": {"context": ""}})
    h._save_meeting_settings()
    check("context_clear: 空にすると \"\"", MeetingConfig.load().resolve("メモ会議")["context"] == "", repr(h.sent))
    check("context の既定は \"\"", MeetingConfig.load().resolve("設定の無い会議")["context"] == "")
    h = _FakeHandler({"meetings": ["メモ会議"], "set": {"context": 123}})
    h._save_meeting_settings()
    check("context_type: 文字列以外は拒否", h.sent.get("status") == "error", repr(h.sent))


def main() -> int:
    test_meeting_context()
    test_meeting_settings()
    test_meeting_category_moves_folder()
    test_serve_shape()
    test_upsert_then_read_back()
    test_delete()
    test_invalid_regex_rejected()
    test_empty_pattern_rejected()
    test_remote_rejected()
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
