"""Shadow-clerk daemon: / ダッシュボード JavaScript — 次の会議への切り替え確認モーダル"""
from __future__ import annotations

# pending_switch は /api/status（nxState.status.pending_switch）と SSE switch_pending で届く。null か deferred なら閉じる
_NEXT_JS_SWITCH = r"""
/* --- 次の会議への切り替え確認 --- */
const nxSw={seq:0,key:''};
function nxSwClose(){nxSw.seq++;nxSw.key='';nxModal('nxSwModal',false);}
async function nxSwRender(p){
  if(!p||p.deferred){nxSwClose();return;}
  const key=p.event_id+'|'+p.start;
  if(key===nxSw.key)return;
  const seq=++nxSw.seq;nxSw.key=key;
  const cfg=await nxApi('/api/config').catch(()=>null)||{};
  if(seq!==nxSw.seq)return;
  const cur=nxSessionInfo(nxState.session).name||I18N['nx.no_name'];
  nxEl('nxSwEvent').textContent=nxFmt('nx.sw_event',{name:p.summary||p.meeting,start:nxExHmOf(p.start),end:nxExHmOf(p.end)});
  nxEl('nxSwAsk').textContent=nxFmt('nx.sw_ask',{name:cur});
  nxEl('nxSwAuto').textContent=nxFmt('nx.sw_auto',{min:cfg.gcal_switch_window_minutes??3,chars:cfg.gcal_switch_max_chars??30});
  nxModal('nxSwModal',true);
}
async function nxSwAnswer(action){
  nxSwClose();
  try{
    const d=await nxApi('/api/meeting',{action});
    if(d.status!=='ok')nxToast(d.message||I18N['nx.cmd_failed']);
  }catch(e){nxToast(I18N['nx.cmd_failed']);}
  await nxFetchStatus();
}
function nxSwInit(){
  nxEl('nxSwOk').addEventListener('click',()=>nxSwAnswer('switch'));
  nxEl('nxSwDefer').addEventListener('click',()=>nxSwAnswer('defer'));
  nxRenderers.push(()=>nxSwRender(nxState.status&&nxState.status.pending_switch));
  nxOn('switch_pending',d=>{if(nxState.status)nxState.status.pending_switch=d;nxSwRender(d);});
}
nxSwInit();
"""
