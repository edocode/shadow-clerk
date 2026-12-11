"""Shadow-clerk daemon: / ダッシュボード JavaScript — 今後の予定モーダル（Google Calendar の予定から会議ごとの設定を開く）"""
from __future__ import annotations

# ポーリングのキャッシュ（GET /api/gcal-events、🔴/✅ の状態つき）は UTC の日付の終わりまでしか持たない
# （日本時間なら 9:00 まで）ので、範囲取得はローカルの今日 0:00 から 8 日（今日＋7 日）を
# GET /api/gcal-events?from=&days= でその場で取り、「もっと見る」で 7 日ずつ足す。
# 両方に入る予定は id で 1 回にし、キャッシュ側（状態つき）を残す。
# 「設定」はサーバーが返す会議名 meeting で会議ごとの設定モーダルを開き、閉じたらこのモーダルに戻る（取り直さない）
_NEXT_JS_GCAL = r"""
const nxGc={events:new Map(),until:null,loading:false,enabled:true,err:''};
const nxGcDays=7;
function nxGcDay(d,off){const x=new Date(d);x.setHours(0,0,0,0);x.setDate(x.getDate()+(off||0));return x;}
function nxGcDate(d){return d.toLocaleDateString([],{month:'numeric',day:'numeric',weekday:'short'});}
function nxGcTime(d){return d.toLocaleTimeString([],{hour:'2-digit',minute:'2-digit'});}
/* 終日の予定（start に時刻が無い）は出さない。先に入った方（キャッシュ）を残す */
function nxGcAdd(list){
  (list||[]).forEach(ev=>{if(String(ev.start||'').includes('T')&&!nxGc.events.has(ev.id))nxGc.events.set(ev.id,ev);});
}
async function nxGcFetch(from,days){
  const d=await nxApi('/api/gcal-events?from='+encodeURIComponent(from.toISOString())+'&days='+days);
  if(!d||!Array.isArray(d.events))throw new Error(d&&d.message||'');
  return d.events;
}
function nxGcRow(ev){
  const s=new Date(ev.start),e=new Date(ev.end),att=ev.attendees||[];
  return '<div class="gc-ev"><span class="gc-st">'+(ev.status==='started'?'🔴':ev.status==='ended'?'✅':'🔵')+'</span>'
    +'<div class="gc-main"><b>'+nxEsc(ev.summary)+'</b><div class="muted">'+nxEsc(nxGcTime(s)+' – '+nxGcTime(e))+'</div>'
    +(att.length?'<div class="muted">'+nxEsc(I18N['dash.attendees']+': '+att.join(', '))+'</div>':'')+'</div>'
    +'<button class="lbtn sm" data-mtg="'+nxEsc(ev.meeting)+'">'+nxEsc(I18N['nx.gc_settings'])+'</button></div>';
}
function nxGcRender(){
  const body=nxEl('nxGcBody'),more=nxEl('nxGcMore'),today=nxGcDay(new Date());
  nxEl('nxGcErr').textContent=nxGc.err;
  more.hidden=!nxGc.enabled;more.disabled=nxGc.loading;
  nxEl('nxGcUntil').textContent=nxGc.enabled&&nxGc.until>today?nxFmt('nx.gc_until',{date:nxGcDate(nxGcDay(nxGc.until,-1))}):'';
  if(!nxGc.enabled){body.innerHTML='<div class="hint">'+nxEsc(I18N['nx.gc_disabled'])+'</div>';return;}
  const evs=[...nxGc.events.values()].filter(ev=>new Date(ev.end)>=today).sort((a,b)=>new Date(a.start)-new Date(b.start));
  if(!evs.length){body.innerHTML='<div class="hint">'+nxEsc(I18N[nxGc.loading?'nx.gc_loading':'nx.gc_none'])+'</div>';return;}
  let day='';
  body.innerHTML=evs.map(ev=>{
    const s=new Date(ev.start),k=s.toDateString(),head=k===day?'':'<div class="gc-day">'
      +nxEsc(k===today.toDateString()?I18N['nx.gc_today']:nxGcDate(s))+'</div>';
    day=k;
    return head+nxGcRow(ev);
  }).join('');
}
async function nxOpenGcal(){
  const from=nxGcDay(new Date());
  Object.assign(nxGc,{events:new Map(),until:from,loading:true,enabled:true,err:''});
  nxGcRender();nxModal('nxGcModal',true);
  const [cache,range]=await Promise.all([nxApi('/api/gcal-events').catch(()=>null),nxGcFetch(from,nxGcDays+1).catch(()=>null)]);
  nxGc.loading=false;
  if(cache&&cache.enabled===false)nxGc.enabled=false;
  else{
    nxGcAdd(cache&&cache.events);
    if(range){nxGcAdd(range);nxGc.until=nxGcDay(from,nxGcDays+1);}else nxGc.err=I18N['nx.gc_failed'];
  }
  nxGcRender();
}
/* 前回の終わりから 7 日を足す。読み込み中は何もしない。失敗しても読み込み済みは残し、次はまた同じ所から */
async function nxGcMore(){
  if(nxGc.loading)return;
  nxGc.loading=true;nxGc.err='';nxGcRender();
  try{nxGcAdd(await nxGcFetch(nxGc.until,nxGcDays));nxGc.until=nxGcDay(nxGc.until,nxGcDays);}
  catch(e){nxGc.err=I18N['nx.gc_failed'];}
  nxGc.loading=false;nxGcRender();
}
function nxGcalInit(){
  nxEl('nxGcMore').addEventListener('click',nxGcMore);
  nxEl('nxGcClose').addEventListener('click',()=>nxModal('nxGcModal',false));
  nxEl('nxGcBody').addEventListener('click',e=>{
    const b=e.target.closest&&e.target.closest('[data-mtg]');
    if(!b)return;
    nxModal('nxGcModal',false);
    nxOpenMeetingSettings(b.dataset.mtg,()=>nxModal('nxGcModal',true));
  });
}
nxGcalInit();
"""
