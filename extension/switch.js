// 次の会議への切り替え待ち(pending_switch)を、バッジと通知にどう映すかを決める純関数。

export const SWITCH_BADGE = "⇄";

// status: /api/status の JSON。daemon に届かなかったときは null
export function switchView(status, notifiedId) {
  if (status === null || status === undefined) return { badge: "", notifyId: null, clearNotify: false };
  const p = status.pending_switch;
  if (!p || p.deferred) return { badge: "", notifyId: null, clearNotify: true };
  return { badge: SWITCH_BADGE, notifyId: p.event_id !== notifiedId ? p.event_id : null, clearNotify: false };
}
