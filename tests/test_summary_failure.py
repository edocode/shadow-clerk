"""LLM での議事録作りが失敗したら、理由を画面に知らせることのテスト（LLM は呼ばない）"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile

os.environ["SHADOW_CLERK_DATA_DIR"] = tempfile.mkdtemp(prefix="shadow-clerk-sumfail-")

import pytest  # noqa: E402

import shadow_clerk._daemon_recorder_finish as finish  # noqa: E402
import shadow_clerk._daemon_summary_regen as regen  # noqa: E402
import shadow_clerk._llm_summarize as llm_sum  # noqa: E402
from shadow_clerk import llm_client  # noqa: E402
from shadow_clerk.i18n import t  # noqa: E402

MTG = "transcript-202610151000@週次定例.txt"


class _Watcher:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict]] = []

    def _broadcast(self, event: str, data: str) -> None:
        self.sent.append((event, json.loads(data)))


class _Host(finish._RecorderFinishMixin):
    def __init__(self) -> None:
        self._file_watcher = _Watcher()


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path, result: subprocess.CompletedProcess | Exception) -> list[tuple[str, dict]]:
    def fake(*_a: object, **_k: object) -> subprocess.CompletedProcess:
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(finish.subprocess, "run", fake)
    host = _Host()
    host._auto_summarize(str(tmp_path / MTG))
    return host._file_watcher.sent


@pytest.mark.parametrize("result, error", [
    pytest.param(subprocess.CompletedProcess([], 1, "", "WARNING: 前のログ\nエラー: api_model がない\n  config set で設定\n"),
                 "エラー: api_model がない\n  config set で設定", id="設定なし"),
    pytest.param(subprocess.CompletedProcess([], 1, "", 'Traceback (most recent call last):\n  File "x.py"\nAPIError: 接続できない\n'),
                 "APIError: 接続できない", id="例外は最後の行だけ"),
    pytest.param(subprocess.CompletedProcess([], 3, "", ""), "exit 3", id="理由なし"),
    pytest.param(subprocess.TimeoutExpired("x", 600), None, id="時間切れ"),
    pytest.param(OSError("起動できない"), "起動できない", id="起動失敗"),
])
def test_failure_is_broadcast_with_the_reason(monkeypatch: pytest.MonkeyPatch, tmp_path, result, error: str | None) -> None:
    error = error or t("dash.summary_timeout")
    assert _run(monkeypatch, tmp_path, result) == [("alert", {
        "kind": "summary_failed", "file": MTG, "error": error, "offer_claude": False,
        "message": t("dash.alert_summary_failed", name="summary-202610151000@週次定例.md", error=error)})]


def test_success_is_broadcast_as_before(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    sent = _run(monkeypatch, tmp_path, subprocess.CompletedProcess([], 0, "", ""))
    assert sent == [("alert", {"message": t("dash.alert_summary_done", name="summary-202610151000@週次定例.md")})]


_API = {"llm_provider": "api", "api_endpoint": "http://x.test/v1", "api_model": "m"}


@pytest.mark.parametrize("cfg, cli, provider, offered", [
    pytest.param({**_API, "api_model": None}, True, None, True, id="モデルなし"),
    pytest.param({**_API, "api_endpoint": ""}, True, None, True, id="接続先なし"),
    pytest.param({**_API, "api_model": None}, False, None, False, id="claude コマンドがない"),
    pytest.param(_API, True, None, False, id="設定はある"),
    pytest.param({"llm_provider": "claude"}, True, None, False, id="もともと Claude"),
    pytest.param({**_API, "api_model": None}, True, "claude", False, id="Claude で失敗"),
])
def test_claude_is_offered_only_when_the_api_is_not_configured(
        monkeypatch: pytest.MonkeyPatch, tmp_path, cfg: dict, cli: bool, provider: str | None, offered: bool) -> None:
    monkeypatch.setattr(finish, "load_config", lambda: cfg)
    monkeypatch.setattr(finish.shutil, "which", lambda _p: "/bin/claude" if cli else None)
    monkeypatch.setattr(finish.subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", "エラー"))
    host = _Host()
    host._auto_summarize(str(tmp_path / MTG), provider)
    assert host._file_watcher.sent[0][1]["offer_claude"] is offered


def test_provider_is_passed_to_the_llm_client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    cmds: list[list[str]] = []
    monkeypatch.setattr(finish.subprocess, "run",
                        lambda cmd, **_k: cmds.append(cmd) or subprocess.CompletedProcess([], 0, "", ""))
    host = _Host()
    host._auto_summarize(str(tmp_path / MTG), "claude")
    host._auto_summarize(str(tmp_path / MTG))
    assert cmds[0][-2:] == ["--provider", "claude"] and "--provider" not in cmds[1]


def test_choosing_claude_skips_the_console(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """アシスタントが見ていた会議でも、Claude を選んだらその場で作る"""
    (tmp_path / "advice-202610151000@週次定例.md").touch()
    monkeypatch.setattr(regen, "start_console_for", lambda *_a, **_k: pytest.fail("コンソールを使った"))
    calls: list[tuple] = []
    host = _Host()
    monkeypatch.setattr(host, "_auto_summarize", lambda *a: calls.append(a), raising=False)
    monkeypatch.setattr(regen.threading, "Thread", lambda target, args, **_k: type("T", (), {"start": lambda _s: target(*args)})())
    path = str(tmp_path / MTG)
    assert regen.regenerate_summary(host, path, "claude") == "llm"
    assert calls == [(path, "claude")]


def test_llm_client_provider_overrides_the_config(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    src, out = tmp_path / MTG, tmp_path / "out.md"
    src.write_text("[2026-10-15 10:00:01] [太郎] よろしく\n", encoding="utf-8")
    monkeypatch.setattr(llm_sum, "load_config", lambda: {**_API, "api_model": None})
    monkeypatch.setattr(llm_sum, "call_claude_cli", lambda *_a, **_k: "# 議事録\n" + "あ" * 60)
    monkeypatch.setattr(llm_client.sys, "argv", ["llm_client", "summarize", "--mode", "full", "--file", str(src),
                                                 "--output", str(out), "--provider", "claude"])
    llm_client.main()
    assert out.read_text(encoding="utf-8").startswith("# 議事録")


def test_current_dashboard_asks_before_sending_to_claude() -> None:
    from shadow_clerk._daemon_dashboard_js_panels import _JS_TEMPLATE_PANELS as js
    start, end = js.index("es.addEventListener('alert'"), js.index("// 会議終了時に仮登録を本登録した")
    fn = js[js.index("async function offerClaudeSummary"):js.index("async function regenSummary")]
    script = """
const h={},es={addEventListener(k,f){h[k]=f;}},posts=[],asked=[],alerts=[];let yes=false,loads=0,curFile='t.txt';
const I18N={'dash.summary_ask_claude':'ASK','dash.summary_started':'S'};
const confirm=m=>{asked.push(m);return yes;},alert=m=>alerts.push(m),loadS=()=>{loads++;},openSumPane=()=>{},showToast=()=>{};
const fetch=async(u,o)=>{posts.push([u,JSON.parse(o.body)]);};
""" + js[start:end] + fn + """
(async()=>{const send=async d=>{h.alert({data:JSON.stringify(d)});await new Promise(r=>setTimeout(r,0));};
const d={kind:'summary_failed',file:'t.txt',message:'NG',offer_claude:true};
await send(d);const no=[posts.length,loads];yes=true;await send(d);await send({...d,offer_claude:false});
console.log(JSON.stringify({no,asked,posts,alerts,loads}));})();
"""
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, r.stderr[-500:]
    assert json.loads(r.stdout) == {
        "no": [0, 1], "asked": ["NG\n\nASK"] * 2, "alerts": ["NG"], "loads": 2,
        "posts": [["/api/summary", {"file": "t.txt", "provider": "claude"}]]}
