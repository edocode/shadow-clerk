"""/ の「今後の予定」モーダルを node で検証する

- その他メニューの 📅 で開き、今日のキャッシュ（/api/gcal-events）と翌日 0:00 から 7 日（?from=&days=7）を取る
- 同じ id は 1 回だけ（キャッシュ側の状態を使う）。終日の予定は出さない。日付ごとに見出し
- 「もっと見る」で前回の終わりから 7 日を足す。読み込み中は二重に取らない。失敗しても読み込み済みは残す
- 「設定」で予定の会議名（サーバーが返す meeting）の会議ごとの設定を開き、閉じたら予定モーダルに戻る（取り直さない）
- 連携していなければその旨

TZ=Asia/Tokyo で動かし、日本時間の早朝の予定がキャッシュと範囲取得の両方に入る場合を再現する

実行: uv run python tests/test_next_gcal_js.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

from shadow_clerk._daemon_dashboard_next_js import _NEXT_JS
from shadow_clerk.i18n import STRINGS

if shutil.which("node") is None:
    print("[SKIP] node が無いため実行しない")
    sys.exit(0)

results: list[bool] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {label} {detail}")
    results.append(ok)


_PRE = "const I18N=" + json.dumps(STRINGS["ja"], ensure_ascii=False) + ";const PATH_HINTS={};\n" + r"""
function mkEl(id){
  const el={id:id||'',_t:'',get textContent(){return this._t;},set textContent(v){this._t=String(v);this.children=[];},innerHTML:'',className:'',title:'',value:'',checked:false,disabled:false,hidden:false,
    style:{props:{},setProperty(k,v){this.props[k]=v;}},dataset:{},children:[],parentNode:null,
    scrollTop:0,scrollHeight:400,clientHeight:200,clientWidth:800,
    classList:{s:new Set(),add(c){this.s.add(c);},remove(c){this.s.delete(c);},
      toggle(c,f){(f===undefined?!this.s.has(c):f)?this.s.add(c):this.s.delete(c);return this.s.has(c);},contains(c){return this.s.has(c);}},
    handlers:{},addEventListener(t,f){(this.handlers[t]=this.handlers[t]||[]).push(f);},setAttribute(){},getAttribute(){return null;},
    appendChild(c){this.children.push(c);c.parentNode=this;return c;},insertAdjacentHTML(p,h){this.innerHTML+=h;},
    querySelectorAll(){return [];},querySelector(){return null;},closest(){return null;},contains(){return false;},
    focus(){},blur(){},select(){},remove(){},getBoundingClientRect(){return {left:0,top:0,right:800,bottom:40,width:800,height:200};}};
  return el;
}
const els={};
const document={getElementById:id=>els[id]||(els[id]=mkEl(id)),
  createElement:()=>mkEl(),querySelectorAll:()=>[],querySelector:()=>null,addEventListener(){},
  body:mkEl(),documentElement:mkEl(),visibilityState:'visible',createTreeWalker:()=>({nextNode:()=>null})};
const NodeFilter={SHOW_TEXT:4};
const store={};
const localStorage={getItem(k){return k in store?store[k]:null;},setItem(k,v){store[k]=String(v);}};
const location={hash:'',pathname:'/next',search:''};
const history={replaceState(){}};
const window={addEventListener(){},innerWidth:1200,innerHeight:800,getSelection:()=>''};
const navigator={userActivation:{hasBeenActive:true},sendBeacon(){return true;},clipboard:{writeText:async()=>{}}};
const speechSynthesis={getVoices:()=>[],speak(){},cancel(){},addEventListener(){}};
class SpeechSynthesisUtterance{constructor(t){this.text=t;}}
const getComputedStyle=()=>({paddingLeft:'8px'});
const confirm=()=>true;
const setTimeout=()=>0;const clearTimeout=()=>{};const setInterval=()=>0;
const sources=[];
class EventSource{constructor(){this.h={};sources.push(this);}addEventListener(t,f){(this.h[t]=this.h[t]||[]).push(f);}close(){}}
const fire=(t,d)=>(sources[sources.length-1].h[t]||[]).forEach(f=>f({data:JSON.stringify(d)}));
const posts=[],gets=[];
const STATUS={running:true,session:null,language:'ja',ptt:false,gcal_enabled:false,asr_backend:'reazonspeech-k2',
  asr_model_id:'reazonspeech-k2-ja',console_running:false,talk_console_running:false};
const fetch=async (url,opt)=>{
  const ok=v=>({json:async()=>JSON.parse(JSON.stringify(v)),text:async()=>''});
  if(opt&&opt.method==='POST'){posts.push([url,JSON.parse(opt.body)]);return ok({status:'ok'});}
  gets.push(url);
  if(url.startsWith('/api/status'))return ok(STATUS);
  if(url.startsWith('/api/files'))return ok({files:[],file_info:{}});
  if(url.startsWith('/api/skill-status'))return ok({bundled:'1.0.0',targets:[]});
  if(url.startsWith('/api/config'))return ok({welcome_dismissed:false,auto_analyze:true});
  if(url.startsWith('/api/gcal-events?')){
    if(GC.hold)return new Promise(r=>{GC.release=()=>r(ok(GC.range()));});
    return ok(GC.range());
  }
  if(url.startsWith('/api/gcal-events'))return ok(GC.cache);
  if(url.startsWith('/api/meeting-settings'))return ok({status:'ok',path:'/x/meeting.yaml',categories:[],meetings:
    (url.split('?')[1]||'').split('&').filter(p=>p.startsWith('meeting=')).map(p=>({name:decodeURIComponent(p.slice(8)),
      matched:'(defaults)',shared:false,analyze:null,publish:true,workdir:'',publish_to:'artifact',notion_url:'',publish_advice:false}))});
  return ok({lines:[]});
};
const tick=()=>new Promise(r=>setImmediate(r));
const settle=async()=>{for(let i=0;i<12;i++)await tick();};
const click=id=>(els[id].handlers.click||[]).forEach(f=>f({preventDefault(){},stopPropagation(){},target:els[id]}));
const change=(id,v)=>{els[id].value=v;(els[id].handlers.change||[]).forEach(f=>f({target:els[id]}));};
"""

_BODY = r"""
/* 予定: 日付は実行時の「明日」基準（ローカル = 日本時間） */
const at=(dayOff,h,m)=>{const d=new Date();d.setHours(0,0,0,0);d.setDate(d.getDate()+dayOff);d.setHours(h,m||0);return d.toISOString();};
const ev=(id,summary,dayOff,h,status,meeting)=>({id,summary,start:at(dayOff,h),end:at(dayOff,h+1),status:status||'pending',
  attendees:['alice'],meeting:meeting||summary});
const GC={hold:false,release:null,n:0,cache:{enabled:true,events:[ev('t1','今日の会議',0,23,'started'),ev('e1','早朝の会議',1,7,'started')]},
  chunks:[[ev('g1','午後の会議',0,15),ev('e1','早朝の会議',1,7),ev('d1','週次定例',2,10),{id:'ad',summary:'休暇',start:'2026-12-02',end:'2026-12-03',status:'pending',meeting:'休暇'}],
          [ev('d2','acme 打ち合わせ',9,14,'pending','acme_打ち合わせ')]],
  range(){const c=this.fail?{status:'error',message:'boom'}:{enabled:true,events:this.chunks[this.n]||[]};if(!this.fail)this.n++;return c;}};
(async()=>{
const out={};
await settle();
const gcGets=()=>gets.filter(u=>u.startsWith('/api/gcal-events'));
const shown=id=>els[id].classList.contains('show');
gets.length=0;click('nxMiGcal');await settle();
out.open={shown:shown('nxGcModal'),gets:gcGets(),body:els.nxGcBody.innerHTML,until:els.nxGcUntil.textContent};
const today0=new Date();today0.setHours(0,0,0,0);out.todayIso=today0.toISOString();
/* もっと見る */
gets.length=0;click('nxGcMore');await settle();
out.more={gets:gcGets(),body:els.nxGcBody.innerHTML};
const t8=new Date(today0);t8.setDate(t8.getDate()+8);out.t8Iso=t8.toISOString();
/* 連打: 応答を止めたまま 2 回 */
gets.length=0;GC.hold=true;click('nxGcMore');await settle();click('nxGcMore');await settle();
out.double={gets:gcGets().length,disabled:els.nxGcMore.disabled};
GC.release();GC.hold=false;await settle();
/* 失敗: 読み込み済みは残す */
GC.fail=true;click('nxGcMore');await settle();
out.fail={err:els.nxGcErr.textContent,body:els.nxGcBody.innerHTML};GC.fail=false;
/* 設定: 予定の meeting で開き、閉じたら戻る（予定は取り直さない） */
gets.length=0;
const btn={dataset:{mtg:'acme_打ち合わせ'}};
(els.nxGcBody.handlers.click||[]).forEach(f=>f({target:{closest:s=>s==='[data-mtg]'?btn:null}}));await settle();
out.settings={gc:shown('nxGcModal'),mc:shown('nxMcModal'),gets:gets.filter(u=>u.startsWith('/api/meeting-settings')),
  sel:[...nxMc.sel]};
gets.length=0;click('nxMcCancel');await settle();
out.back={gc:shown('nxGcModal'),mc:shown('nxMcModal'),gcGets:gcGets().length};
/* 連携していない */
GC.cache={enabled:false,events:[]};click('nxMiGcal');await settle();
out.disabled={body:els.nxGcBody.innerHTML,moreHidden:els.nxGcMore.hidden};
console.log(JSON.stringify(out));
})().catch(e=>{console.log(JSON.stringify({bodyErr:String(e&&e.stack||e)}));});
"""


def main() -> int:
    r = subprocess.run(["node", "-e", "eval(require('fs').readFileSync(0,'utf8'))"], input=_PRE + _NEXT_JS + _BODY,
                       capture_output=True, text=True, timeout=60, env={**os.environ, "TZ": "Asia/Tokyo"})
    lines = r.stdout.strip().splitlines()
    try:
        out = json.loads(lines[-1])
    except (IndexError, ValueError):
        out = {}
    check("node で実行できる", r.returncode == 0 and "bodyErr" not in out and bool(out), (r.stderr + r.stdout)[-800:])
    if not all(results):
        return 1
    ja = STRINGS["ja"]
    o = out["open"]
    check("open: メニューで開く", o["shown"] is True)
    check("open: キャッシュと今日 0:00 から 8 日の 2 本", sorted(o["gets"]) == sorted([
        "/api/gcal-events", "/api/gcal-events?from=" + out["todayIso"].replace(":", "%3A") + "&days=8"]), repr(o["gets"]))
    body = o["body"]
    check("dedupe: 早朝の会議は 1 回だけ", body.count("<b>早朝の会議</b>") == 1, body[:600])
    check("dedupe: 状態はキャッシュ側（🔴 は今日の会議と早朝の会議の 2 つ）", body.count("🔴") == 2, body[:600])
    check("allday: 終日の予定は出さない", "休暇" not in body)
    check("today gap: キャッシュに無い今日の午後の予定も出る（今日の見出しの下）",
          "<b>午後の会議</b>" in body and body.index("今日の会議") > body.index("午後の会議") > body.index(ja["nx.gc_today"])
          and body.index("午後の会議") < body.index("早朝の会議"), body[:600])
    check("今日の見出し", ja["nx.gc_today"] in body)
    check("日付順", body.index("今日の会議") < body.index("早朝の会議") < body.index("週次定例"))
    check("設定ボタンは meeting を持つ", 'data-mtg="週次定例"' in body and ja["nx.gc_settings"] in body)
    check("参加予定者", "alice" in body)
    check("いつまで表示したか", o["until"] != "", repr(o["until"]))
    m = out["more"]
    check("more: 前回の終わりから 7 日", m["gets"] == [
        "/api/gcal-events?from=" + out["t8Iso"].replace(":", "%3A") + "&days=7"], repr(m["gets"]))
    check("more: 追記される", "acme 打ち合わせ" in m["body"] and "週次定例" in m["body"])
    check("doubleMore: 読み込み中は 1 本だけ", out["double"]["gets"] == 1 and out["double"]["disabled"] is True,
          repr(out["double"]))
    check("moreError: エラーを出して既存は残す", out["fail"]["err"] == ja["nx.gc_failed"]
          and "週次定例" in out["fail"]["body"], repr(out["fail"]["err"]))
    s = out["settings"]
    check("settingsOpen: 予定モーダルを閉じて設定を開く", s["gc"] is False and s["mc"] is True
          and s["sel"] == ["acme_打ち合わせ"], repr(s))
    check("settingsOpen: その会議名で設定を取る", len(s["gets"]) == 1 and "meeting=acme_" in s["gets"][0], repr(s["gets"]))
    b = out["back"]
    check("閉じたら予定モーダルに戻り、取り直さない", b["gc"] is True and b["mc"] is False and b["gcGets"] == 0, repr(b))
    d = out["disabled"]
    check("disabled: 連携していない旨", ja["nx.gc_disabled"] in d["body"] and d["moreHidden"] is True, repr(d))
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
