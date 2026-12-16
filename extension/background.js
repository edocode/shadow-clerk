// ポップアップのボタンで、表示中のタブ、または画面全体を shadow-clerk に保存する。
// 保存とファイル名の決定はサーバー側が行う(会議名は .clerk_session を見ないと分からないため)。
// 画面全体はブラウザからは撮れない（chrome.desktopCapture は毎回選択画面を出す）ので、daemon に撮らせる。

import { getOrigin } from "./config.js";
import { SWITCH_BADGE, switchView } from "./switch.js";

// ポップアップが閉じて画面から消えるのを待つ時間。画面全体に写り込ませない
const POPUP_CLOSE_WAIT_MS = 300;

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg?.type !== "capture") return;
  // ポップアップは返事を受けたら閉じる。撮影はそのあとここで続ける
  sendResponse({ started: true });
  capture(msg);
});

async function capture({ source, windowId, title, url }) {
  try {
    let body;
    if (source === "screen") {
      await new Promise((resolve) => setTimeout(resolve, POPUP_CLOSE_WAIT_MS));
      body = { source: "screen", title };
    } else {
      // captureVisibleTab は activeTab 権限で動く。ポップアップを開いたこと自体が
      // 拡張の呼び出しなので、事前のホスト権限は要らない。
      const image = await chrome.tabs.captureVisibleTab(windowId, { format: "png" });
      body = { image, title, url };
    }
    const endpoint = `${await getOrigin()}/api/screenshot`;

    const res = await fetch(endpoint, {
      method: "POST",
      // application/json にすると preflight が飛ぶ。サーバーは Content-Type を見ずに
      // ボディを JSON として読むので、simple request になる text/plain で送る。
      headers: { "Content-Type": "text/plain;charset=UTF-8" },
      body: JSON.stringify(body),
    });

    if (!res.ok) {
      flash("!", "#c62828", `HTTP ${res.status} (${endpoint})`);
      return;
    }
    const json = await res.json();
    if (json.status !== "ok") {
      flash("!", "#c62828", json.message);
      return;
    }
    // 会議中でなければ transcript には残らない。それが分かるよう色を分ける。
    if (json.transcript_appended) {
      flash("OK", "#2e7d32", json.file);
    } else {
      flash("－", "#f9a825", `${json.file}(記録中ではないため transcript には残していません)`);
    }
  } catch (e) {
    // daemon が起きていない、ポート設定が違う場合もここに来る
    flash("!", "#c62828", String(e));
  }
}

function flash(text, color, detail) {
  if (detail) console.log("[shadow-clerk]", detail);
  chrome.action.setBadgeText({ text });
  chrome.action.setBadgeBackgroundColor({ color });
  setTimeout(() => {
    chrome.action.setBadgeText({ text: switchBadge });
    if (switchBadge) chrome.action.setBadgeBackgroundColor({ color: SWITCH_COLOR });
  }, 2500);
}

// 次の会議への切り替え待ち。daemon を 30 秒ごとに見て、バッジと通知で知らせる
const SWITCH_ALARM = "switch-poll";
const SWITCH_COLOR = "#1565c0";
const NOTIFIED_KEY = "notifiedSwitchId";
let switchBadge = "";

chrome.alarms.create(SWITCH_ALARM, { periodInMinutes: 0.5 });
chrome.runtime.onInstalled.addListener(pollSwitch);
chrome.runtime.onStartup.addListener(pollSwitch);
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === SWITCH_ALARM) pollSwitch();
});

async function fetchStatus() {
  try {
    const res = await fetch(`${await getOrigin()}/api/status`);
    return res.ok ? await res.json() : null;
  } catch {
    return null;
  }
}

async function pollSwitch() {
  const status = await fetchStatus();
  const notified = (await chrome.storage.session.get(NOTIFIED_KEY))[NOTIFIED_KEY] ?? null;
  const view = switchView(status, notified);
  switchBadge = view.badge;
  chrome.action.setBadgeText({ text: view.badge });
  if (view.badge === SWITCH_BADGE) chrome.action.setBadgeBackgroundColor({ color: SWITCH_COLOR });
  if (view.clearNotify && notified) {
    await chrome.notifications.clear(`switch-${notified}`);
    await chrome.storage.session.remove(NOTIFIED_KEY);
  }
  if (view.notifyId) {
    const p = status.pending_switch;
    await chrome.notifications.create(`switch-${view.notifyId}`, {
      type: "basic",
      iconUrl: "icons/icon128.png",
      title: chrome.i18n.getMessage("name"),
      message: chrome.i18n.getMessage("switch_notify", [p.summary || p.meeting]),
    });
    await chrome.storage.session.set({ [NOTIFIED_KEY]: view.notifyId });
  }
}

chrome.notifications.onClicked.addListener(async (id) => {
  if (!id.startsWith("switch-")) return;
  const origin = await getOrigin();
  const [tab] = await chrome.tabs.query({ url: `${origin}/*` });
  if (tab) {
    await chrome.tabs.update(tab.id, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  } else {
    await chrome.tabs.create({ url: `${origin}/` });
  }
});
