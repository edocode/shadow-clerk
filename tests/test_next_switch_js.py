"""/ の次の会議への切り替え確認モーダルを node で検証する

- pending_switch（/api/status と SSE switch_pending）が null か deferred なら閉じる。それ以外は開き、予定名・時間帯・
  いまの会議名・判定の窓と文字数（/api/config）を出す
- 「切り替える」→ POST /api/meeting {action:'switch'}、「まだ続ける」→ {action:'defer'}。どちらも閉じる。エラーはトースト

実行: uv run python tests/test_next_switch_js.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys

from shadow_clerk._daemon_dashboard_next_js_core import _NEXT_JS_CORE
from shadow_clerk._daemon_dashboard_next_js_extract import _NEXT_JS_EXTRACT
from shadow_clerk._daemon_dashboard_next_js_list import _NEXT_JS_LIST
from shadow_clerk._daemon_dashboard_next_js_switch import _NEXT_JS_SWITCH
from shadow_clerk._daemon_dashboard_next_js_transcript import _NEXT_JS_TRANSCRIPT
from shadow_clerk.i18n import STRINGS
from test_next_start_js import _PRE

if shutil.which("node") is None:
    print("[SKIP] node が無いため実行しない")
    sys.exit(0)

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


_BODY = r"""
(async()=>{
const out={};
const sse=(t,d)=>(nxEs.h[t]||[]).forEach(f=>f({data:JSON.stringify(d)}));
nxInit();nxEs.onopen&&nxEs.onopen();await settle();
const P=(extra)=>({event_id:'ev1',meeting:'設計レビュー',summary:'設計レビュー',start:'2026-10-31T11:00:00+09:00',end:'2026-10-31T11:30:00+09:00',deferred:false,...extra});
const view=()=>({shown:els.nxSwModal.classList.contains('show'),event:els.nxSwEvent.textContent,ask:els.nxSwAsk.textContent,auto:els.nxSwAuto.textContent});
MOCK.status.session='/d/transcript-202610311000@週次定例.txt';await nxFetchStatus();
nxSwRender(P());await settle();out.open=view();
click('nxSwOk');await settle();out.switch={posts:posts.slice(),shown:els.nxSwModal.classList.contains('show')};
posts.length=0;nxSwRender(P({event_id:'ev2'}));await settle();click('nxSwDefer');await settle();out.defer={posts:posts.slice(),shown:view().shown};
nxSwRender(P({event_id:'ev3'}));await settle();nxSwRender(null);out.nullClose=view().shown;
nxSwRender(P({event_id:'ev4'}));await settle();nxSwRender(P({event_id:'ev4',deferred:true}));out.deferredClose=view().shown;
sse('switch_pending',P({event_id:'ev5'}));await settle();out.sseOpen=view().shown;
sse('switch_pending',null);await settle();out.sseClose=view().shown;
MOCK.status.pending_switch=P({event_id:'ev6'});await nxFetchStatus();await settle();out.statusOpen=view().shown;
MOCK.status.pending_switch=null;await nxFetchStatus();out.statusClose=view().shown;
MOCK.status.session=null;await nxFetchStatus();
nxSwRender(P({event_id:'ev7'}));await settle();out.noSession=view().ask;
MOCK.switchErr=true;posts.length=0;click('nxSwOk');await settle();out.err=els.nxToast.children.slice(-1).map(c=>c.textContent);
console.log(JSON.stringify(out));
})().catch(e=>{console.error(e&&e.stack||e);process.exit(1);});
"""


def main() -> int:
    pre = _PRE.replace("if(url==='/api/meeting')return ok(MOCK.meetingResp);",
                       "if(url==='/api/meeting')return ok(MOCK.switchErr?{status:'error',message:'待ちがありません'}:MOCK.meetingResp);")
    js = pre + _NEXT_JS_CORE + _NEXT_JS_LIST + _NEXT_JS_TRANSCRIPT + _NEXT_JS_EXTRACT + _NEXT_JS_SWITCH + _BODY
    proc = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        print(proc.stderr)
        check("node が動く", False)
        return 1
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    ja = STRINGS["ja"]
    o = out["open"]
    check("開く: 予定名と時間帯", o["shown"] and o["event"].startswith("「設計レビュー」（") and "–" in o["event"], repr(o))
    check("開く: いまの会議名", o["ask"] == "いまの会議「週次定例」を終えて切り替えますか？", repr(o))
    check("開く: 窓と文字数は /api/config の値", o["auto"] == "直近 5 分の発話が 20 文字以下になったら自動で切り替えます。", repr(o))
    check("文言（spec 3 節）", ja["nx.sw_title"] == "次の会議の時刻です" and ja["nx.sw_defer"] == "まだ続ける" and ja["nx.sw_ok"] == "切り替える")
    check("切り替える → switch、閉じる", out["switch"] == {"posts": [["/api/meeting", {"action": "switch"}]], "shown": False}, repr(out["switch"]))
    check("まだ続ける → defer、閉じる", out["defer"] == {"posts": [["/api/meeting", {"action": "defer"}]], "shown": False}, repr(out["defer"]))
    check("null で閉じる", out["nullClose"] is False)
    check("deferred で閉じる", out["deferredClose"] is False)
    check("SSE switch_pending で開き、null で閉じる", out["sseOpen"] is True and out["sseClose"] is False, repr(out))
    check("/api/status の pending_switch で開き、消えたら閉じる", out["statusOpen"] is True and out["statusClose"] is False, repr(out))
    check("会議名が無ければ「名前なしの会議」", ja["nx.no_name"] in out["noSession"], out["noSession"])
    check("エラーはトーストで知らせる", out["err"] == ["待ちがありません"], repr(out["err"]))
    print(f"\n{sum(results)}/{len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
