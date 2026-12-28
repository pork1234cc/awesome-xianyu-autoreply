"use strict";
// 桌面界面：所有文本经 textContent 写入，避免买家消息注入页面脚本。

// 界面记忆项（主题、每页条数、折叠、商品同步账号）存数据目录 ui_prefs.json：桌面窗口端口随机且为无痕模式，
// 浏览器本地存储重启即丢。打开页面时服务端已写进 <html data-prefs>，这里同步读取；改动后存回，只有本人再改才变。
const prefs = (() => {
  try { return JSON.parse(document.documentElement.dataset.prefs || "{}"); } catch { return {}; }
})();
async function savePref(key, value) {
  prefs[key] = value;
  try {
    await api("/api/ui/prefs", { key, value });
    return true;
  } catch (error) {
    setMessage(`界面设置保存失败：${error.message}`, true);
    return false;
  }
}

// 主题：<html data-theme> 为 system / light / dark，system 时由 CSS 媒体查询跟随系统。
function applyTheme(theme) {
  const root = document.documentElement;
  root.dataset.theme = theme === "light" || theme === "dark" ? theme : "system";
  const current = root.dataset.theme;
  document.querySelectorAll("[data-theme-value]").forEach((b) => {
    b.classList.toggle("on", b.dataset.themeValue === current);
    b.setAttribute("aria-checked", String(b.dataset.themeValue === current));
  });
}
applyTheme(document.documentElement.dataset.theme);
document.querySelectorAll("[data-theme-value]").forEach((button) => button.addEventListener("click", async () => {
  const previous = document.documentElement.dataset.theme;
  applyTheme(button.dataset.themeValue);
  if (!(await savePref("theme", button.dataset.themeValue))) applyTheme(previous);
}));
// 跟随系统时 Windows 深浅色变了：页面由 CSS 自动跟随，再保存一次让桌面进程更新系统标题栏。
window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
  if (document.documentElement.dataset.theme === "system") savePref("theme", "system");
});

const token = new URLSearchParams(location.hash.slice(1)).get("token") || "";
const LABELS = {
  account: { ONLINE: "在线", STARTING: "启动中", RECONNECTING: "重连中", AUTH_REFRESHING: "认证恢复中",
             AUTH_REQUIRED: "需检查登录", RISK_PAUSED: "风控暂停", STOPPED: "已停止" },
  decision: { keyword: "关键词", ai: "AI", bargain_limit: "议价上限", default: "默认回复", skipped: "未回复" },
  detail: { PAUSED: "人工接管中", SUPERSEDED: "已合并到后续消息", STALE: "超时未处理", UNSUPPORTED_TYPE: "非文字消息",
            SYSTEM_NOTICE: "闲鱼系统提示", LOOP_GUARD: "同一内容重复过多，已跳过", HUMAN_REPLIED: "已人工回复",
            GLOBAL_PAUSED: "全部暂停", ACCOUNT_PAUSED: "账号暂停", AUTO_REPLY_OFF: "账号未开启自动回复",
            price: "议价", default: "",
            "命中但不回复": "命中但不回复", AI_DISABLED: "AI 未启用", AI_CLI: "本机 CLI 调用失败，请在 AI 模型页测试" },
  task: { QUEUED: "排队中", DISPATCHING: "发送中", SERVER_ACCEPTED: "已发送", FAILED: "发送失败",
          UNKNOWN: "结果待确认", EXPIRED: "已过期" },
  shipment: { QUEUED: "等待发货", DISPATCHING: "发货中", DONE: "已发货", FAILED: "发货失败",
              UNKNOWN: "结果待确认", RISK: "触发风控" },
  source: { auto: "自动", feishu: "飞书", local: "本地", app: "闲鱼 App" },
  scope: { global: "全局", account: "账号", item: "商品" },
  bridge: { start: "启动", stop: "停止", restart: "重启" },
  result: { RUNNING: "已就绪", PARTIAL_READY: "已启动，账号正在后台上线，请看左侧账号状态",
            ALREADY_RUNNING: "已在运行", STOPPED: "已停止", ALREADY_STOPPED: "已是停止状态" },
};
// 账号状态 → 账号栏圆点与状态标签颜色。
const STATE_LEVEL = { ONLINE: "ok", STARTING: "warn", RECONNECTING: "warn", AUTH_REFRESHING: "warn",
                      AUTH_REQUIRED: "bad", RISK_PAUSED: "bad", STOPPED: "idle" };
// 会话状态标签与闲鱼 App 会话筛选一致；交易成功、已关闭的会话只在“全部”中。待发货、退款中需要本人处理，数量标红。
const STAGE_TABS = ["全部", "待下单", "待付款", "待发货", "已发货", "退款中"];
const HOT_STAGES = ["待发货", "退款中"];
const STAGE_CLASS = { "待下单": "", "待刀成": "st-unpaid", "待确认": "st-unpaid", "待付款": "st-unpaid", "待发货": "st-toship", "已发货": "st-shipped",
                      "退款中": "st-refunding", "交易成功": "st-done", "已关闭": "st-closed" };
// 店铺头像底色：按账号编号取色，删除其他账号后颜色不变。
const AVATAR_COLORS = ["#c2410c", "#1d4ed8", "#7c3aed", "#0f766e", "#be185d", "#15803d", "#b45309", "#6d28d9",
                       "#334155", "#0369a1", "#4d7c0f", "#9f1239"];
const CHAT_LIMIT = 500;

const state = { status: null, chats: [], current: null, tab: "chats", account: "", stage: "全部", lastTranscript: "",
                ship: { chat: "", edited: false, armed: null }, pendingImage: null, railSig: "", lastResult: "",
                listFold: false, ctxHide: false };

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (value === true) el.setAttribute(key, "");
    else if (value !== false && value !== null && value !== undefined) el.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

async function api(path, payload) {
  const options = { headers: { "X-Token": token } };
  if (payload !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(payload);
  }
  const response = await fetch(path, options);
  let body;
  try { body = await response.json(); } catch { throw new Error(`HTTP ${response.status}`); }
  if (!body.ok) throw new Error(body.error || `HTTP ${response.status}`);
  return body;
}

const $ = (id) => document.getElementById(id);
const fmtTime = (seconds) => seconds ? new Date(seconds * 1000).toLocaleString("zh-CN", { hour12: false }) : "";
const label = (group, value) => (LABELS[group] && LABELS[group][value] !== undefined ? LABELS[group][value] : value);
const pad = (n) => String(n).padStart(2, "0");

// 会话列表时间：今天显示时分，昨天显示“昨天”，今年显示月-日，更早显示年-月-日。
function fmtShort(seconds) {
  if (!seconds) return "";
  const date = new Date(seconds * 1000), now = new Date();
  const day = (d) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime();
  const diff = Math.round((day(now) - day(date)) / 86400000);
  if (diff === 0) return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  if (diff === 1) return "昨天";
  const md = `${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
  return date.getFullYear() === now.getFullYear() ? md : `${date.getFullYear()}-${md}`;
}

function detailLabel(detail) {
  if (!detail) return "";
  if (detail.startsWith("NO_REPLY:")) return `无可用回复（${detailLabel(detail.slice(9))}）`;
  if (detail.startsWith("AI_") && !LABELS.detail[detail]) return `AI 失败：${detail.slice(3)}`;
  return label("detail", detail);
}

function decisionText(decision, detail) {
  const extra = detailLabel(detail);
  return decision ? label("decision", decision) + (extra ? ` · ${extra}` : "") : "";
}

// 模态框打开时，框外的元素无法接收点击，即使提高层级也会被遮罩挡住。
function overlay(id) {
  const element = $(id);
  const host = document.querySelector("dialog:modal") || document.querySelector(".app");
  if (element.parentElement !== host) host.append(element);
  return element;
}

// 操作结果与错误：在右下角提示几秒。
let toastTimer = null;
function setMessage(text, isError = false) {
  const toast = overlay("toast");
  clearTimeout(toastTimer);
  toast.textContent = text;
  toast.className = `toast${isError ? " error" : ""}${text ? "" : " hidden"}`;
  if (text) toastTimer = setTimeout(() => toast.classList.add("hidden"), isError ? 8000 : 5000);
}

function avatarColor(key) {
  let sum = 0;
  for (const ch of key) sum += ch.charCodeAt(0);
  return AVATAR_COLORS[sum % AVATAR_COLORS.length];
}

// ---------- 运行状态 ----------
function bridgeSummary(status) {
  const bridge = status.bridge;
  if (status.control.running) return [`正在${label("bridge", status.control.operation)}…`, "warn"];
  if (bridge.alive && bridge.heartbeat_fresh && bridge.phase === "RUNNING") return ["服务运行中", "ok"];
  if (bridge.alive) return ["服务无响应或启动中", "warn"];
  return ["服务未运行", "bad"];
}

// 账号当前状态：服务上报优先，服务未运行时一律视为已停止。
function accountState(account, status) {
  const live = (status.bridge.accounts || []).find((a) => a.key === account.account_key);
  return live ? live.state : (status.bridge.alive ? account.state : "STOPPED");
}

// 左侧账号栏：勾选了监控窗口，或服务正在运行该账号（运行中取消勾选，停止前仍显示）。
function inRail(account, status) {
  return account.monitored || (status.bridge.alive && (status.bridge.accounts || []).some((a) => a.key === account.account_key));
}

// “全部账号”的数量与开关开启数只算左侧账号栏里的账号；field 为 auto_reply_enabled 或 auto_ship_enabled。
function railAuto(status, field = "auto_reply_enabled") {
  const shown = status.accounts.filter((a) => inRail(a, status));
  return { enabled_count: shown.filter((a) => a[field]).length, account_count: shown.length };
}

const accountOf = (key) => (state.status ? state.status.accounts.find((a) => a.account_key === key) : null);
// 界面只显示账号名称（闲鱼昵称，取得前为比特窗口名）；编号 A1、A2 只在程序内部引用。
const accountName = (key) => accountOf(key)?.name || "";

// 服务启动或重启成功后，设置页里的“重启服务 / 重启生效”按钮和同一面板的保存提示都已过时，一并收起。
function clearRestartHints() {
  document.querySelectorAll("[data-panel] [data-bridge]:not(.hidden)").forEach((button) => {
    button.classList.add("hidden");
    button.closest("[data-panel]").querySelectorAll(".msg").forEach((msg) => footNote(msg.closest("form")));
  });
}

function renderStatus(status) {
  const [text, level] = bridgeSummary(status);
  $("bridge-pill").textContent = text;
  $("bridge-pill").className = `state ${level}`;
  $("bridge-nav-text").textContent = text;
  $("bridge-nav").className = `nav${level === "ok" ? "" : ` ${level}`}${$("bridge-pop").classList.contains("hidden") ? "" : " on"}`;
  document.querySelectorAll("[data-bridge]").forEach((button) => { button.disabled = status.control.running; });
  // 弹层按钮：服务进程在时只给重启/停止，不在时只给启动。
  $("bridge-pop").querySelectorAll("[data-bridge]").forEach((button) => {
    button.classList.toggle("hidden", (button.dataset.bridge === "start") === Boolean(status.bridge.alive));
  });
  const result = status.control.result;
  if (result && !status.control.running) {
    const message = result.ok ? `${label("bridge", status.control.operation)}：${label("result", result.code)}`
      : `${label("bridge", status.control.operation)}失败：${result.code} ${result.next_action || ""}`;
    // 同一结果每 3 秒轮询都会返回，只在变化时提示一次。
    if (message !== state.lastResult) {
      state.lastResult = message;
      setMessage(message, !result.ok);
      if (result.ok && status.control.operation !== "stop") clearRestartHints();
    }
  }
  const auto = railAuto(status);
  const globalSwitch = $("global-switch");
  // 全部开启时勾选，部分开启时显示半选；点击按当前勾选一键开启或关闭全部账号。
  globalSwitch.checked = auto.account_count > 0 && auto.enabled_count === auto.account_count;
  globalSwitch.indeterminate = auto.enabled_count > 0 && auto.enabled_count < auto.account_count;
  globalSwitch.disabled = auto.account_count === 0;

  const hints = [];
  if (status.ai.error) hints.push(`AI 配置错误：${status.ai.error}`);
  if (status.ai.notice) hints.push(`${status.ai.notice}；在“系统设置 → AI 模型”页填写保存后即可启用。`);
  $("config-hint").textContent = hints.join("\n");
  $("config-hint").classList.toggle("hidden", hints.length === 0);

  // 只列需要注意的情况；人工优先等待、AI、飞书等配置看设置页。
  const queue = status.queue || {};
  const pending = (queue.QUEUED || 0) + (queue.DISPATCHING || 0);
  const rows = [];
  if (globalSwitch.indeterminate) rows.push(["自动回复", `已开启 ${auto.enabled_count}/${auto.account_count} 个账号`]);
  // 开关已关但服务尚未重启时，飞书仍连着；开着却离线也提示。
  if (!status.feishu.enabled && status.bridge.feishu_online) rows.push(["飞书", "已关闭（重启后断开）"]);
  if (status.feishu.enabled && status.bridge.alive && !status.bridge.feishu_online) rows.push(["飞书", "离线"]);
  if (pending) rows.push(["待发送", `${pending} 条`]);
  $("runtime").replaceChildren(...rows.flatMap(([name, value]) => [h("span", { class: "k" }, name), h("span", {}, value)]));
  $("runtime").classList.toggle("hidden", rows.length === 0);

  // 所选账号已被删除或不在左侧账号栏：回到“全部账号”。
  if (state.account && !(accountOf(state.account) && inRail(accountOf(state.account), status))) selectAccount("", false);
  if (products.keys.length) {
    const keys = products.keys.filter(key => accountOf(key) && inRail(accountOf(key), status));
    if (keys.length !== products.keys.length) selectProductAccounts(keys);
  }
  renderRail(status);
  renderListHead();
  renderAccountSettings(status);
  if (state.current) renderModePanel(state.current);
}

// ---------- 左侧账号栏 ----------
function accountButton({ key, name, sub, level, unread, avatarUrl, extraClass, tip }) {
  const avatar = shopAvatar(key, name, avatarUrl);
  const active = state.tab === "products" ? products.keys.includes(key) : state.tab === "chats" && state.account === key;
  return h("button", { type: "button", class: `acc${extraClass ? ` ${extraClass}` : ""}${active ? " on" : ""}`,
                       title: tip, "aria-label": tip, "data-unread": unread > 0,
                       onclick: () => state.tab === "products" ? selectProductAccounts([key]) : selectAccount(key) },
    h("span", { class: "acc-av" }, avatar, unread > 0 ? h("span", { class: "badge" }, unread > 99 ? "99+" : unread) : null,
      level ? h("span", { class: `dot ${level}` }) : null),
    h("span", { class: "acc-text" }, h("span", { class: "acc-name" }, name),
      sub ? h("span", { class: `acc-sub${level === "warn" || level === "bad" ? ` ${level}` : ""}` }, sub) : null));
}

function renderRail(status) {
  // 只显示勾选监控或正在运行的账号；按账号编号自然排序（A2 在 A10 之前），接口按字符串排序。
  const accounts = status.accounts.filter((a) => inRail(a, status)).map((a) => ({ key: a.account_key, name: a.name, state: accountState(a, status),
    auto: a.auto_reply_enabled, unread: a.unread || 0, error: a.error || "", avatar: a.avatar_url || "" }))
    .sort((a, b) => a.key.localeCompare(b.key, "zh-CN", { numeric: true }));
  // 内容未变不重建，避免每 3 秒轮询打断悬停和滚动。
  const publishing = state.tab === "products";
  const signature = JSON.stringify([accounts, state.account, state.tab, products.keys, products.windows]);
  if (signature === state.railSig) return;
  state.railSig = signature;
  const box = $("rail-accs");
  const scroll = box.scrollTop;
  const total = accounts.reduce((sum, a) => sum + a.unread, 0);
  // 标题即“全部账号”入口：全部账号状态时高亮，右侧为全部店铺的未读合计。
  const all = $("rail-all");
  all.disabled = !accounts.length;
  const selectedAll = products.keys.length === accounts.length;
  all.title = publishing ? (selectedAll ? "取消全选" : "全选店铺") : "显示全部账号的会话";
  all.onclick = () => publishing ? selectProductAccounts(selectedAll ? [] : accounts.map(a => a.key)) : selectAccount("");
  all.classList.toggle("on", accounts.length > 0 && state.tab === "chats" && state.account === "");
  const caption = publishing ? all.title + "（" + products.keys.length + "/" + accounts.length + "）" : `店铺账号（${accounts.length}）`;
  all.replaceChildren(h("span", {}, accounts.length ? caption : "暂无账号：到“系统设置 → 监控窗口”勾选"),
    ...(total > 0 ? [h("span", { class: "count" }, total > 99 ? "99+" : total)] : []));
  box.replaceChildren(...accounts.map((a) => {
    const level = STATE_LEVEL[a.state] || "warn";
    const sub = a.state === "ONLINE" ? `在线 · 自动回复${a.auto ? "开" : "关"}` : label("account", a.state);
    const tip = [a.name, label("account", a.state), `自动回复${a.auto ? "开" : "关"}`,
                 a.unread ? `${a.unread} 个会话待回复` : "", a.error].filter(Boolean).join(" · ");
    const seq = publishing && products.windows[a.key];
    const button = accountButton({ key: a.key, name: a.name, sub: seq ? "窗口 " + seq : sub,
      level, unread: a.unread, avatarUrl: a.avatar, extraClass: a.auto ? "" : "off", tip });
    if (!publishing) return button;
    const checked = products.keys.includes(a.key);
    const checkbox = h("input", { type: "checkbox", checked, "aria-label": "勾选店铺 " + a.name,
      onchange: () => selectProductAccounts(checked ? products.keys.filter(k => k !== a.key) : [...products.keys, a.key]) });
    return h("div", { class: "publish-pick" }, checkbox, button);
  }));
  box.scrollTop = scroll;
  updateRailHint();
}

// 有未读但没有完整显示的店铺（被滚出或只露出一部分）：顶部/底部各一条提示，点击滚到最近的那个。
const railHint = { up: null, down: null };
function updateRailHint() {
  const box = $("rail-accs");
  const top = box.scrollTop, bottom = top + box.clientHeight;
  const above = [], below = [];
  box.querySelectorAll(".acc[data-unread]").forEach((el) => {
    if (el.offsetTop < top - 1) above.push(el);
    else if (el.offsetTop + el.offsetHeight > bottom + 1) below.push(el);
  });
  railHint.up = above[above.length - 1] || null;
  railHint.down = below[0] || null;
  for (const [id, list, word] of [["more-up", above, "↑ 上方"], ["more-down", below, "↓ 下方"]]) {
    $(id).hidden = !list.length;
    $(id).textContent = `${word} ${list.length} 个店铺有新消息`;
  }
}
$("rail-accs").addEventListener("scroll", updateRailHint);
window.addEventListener("resize", updateRailHint);
$("more-up").addEventListener("click", () => railHint.up?.scrollIntoView({ block: "nearest", behavior: "smooth" }));
$("more-down").addEventListener("click", () => railHint.down?.scrollIntoView({ block: "nearest", behavior: "smooth" }));

// 点击店铺：进入该账号的会话列表，筛选回到“全部”；open=false 只切换账号不跳转页面（所选账号被删除时）。
function selectAccount(key, open = true) {
  const changed = state.account !== key;
  state.account = key;
  if (changed) {
    state.stage = "全部";
    state.current = null;
    state.chats = [];
    state.lastTranscript = "";
    $("chat-name").value = "";
    clearPendingImage();
    showChat(null);
    renderStageTabs();
    renderChats();
  }
  if (open) switchTab("chats");
  renderListHead();
  refreshChats();
}

// ---------- 会话列表头：账号名、状态与本账号自动回复、自动发货开关 ----------
// 单个账号时显示该账号的开关；“全部账号”时一键全开全关，部分开启显示半选。
function renderHeadSwitch(toggle, account, field) {
  if (account) {
    toggle.checked = account[field];
    toggle.indeterminate = false;
    toggle.disabled = false;
    return;
  }
  const auto = state.status ? railAuto(state.status, field) : { enabled_count: 0, account_count: 0 };
  toggle.checked = auto.account_count > 0 && auto.enabled_count === auto.account_count;
  toggle.indeterminate = auto.enabled_count > 0 && auto.enabled_count < auto.account_count;
  toggle.disabled = auto.account_count === 0;
}

function renderListHead() {
  const status = state.status;
  const account = state.account ? accountOf(state.account) : null;
  $("shop-refunds").classList.toggle("hidden", !account);
  if (account) {
    const current = accountState(account, status);
    $("list-title").textContent = account.name;
    $("list-state").textContent = label("account", current);
    $("list-state").className = `state ${STATE_LEVEL[current] || "warn"}`;
    $("list-switch").title = "开启或关闭本账号的自动回复，人工回复不受影响";
    $("ship-switch").title = "本账号的自动发货总开关，只对商品资料里开了自动发货的商品生效";
  } else {
    $("list-title").textContent = "全部账号";
    $("list-state").textContent = `${status ? railAuto(status).account_count : 0} 个账号`;
    $("list-state").className = "state idle";
    $("list-switch").title = "一键开启或关闭全部账号的自动回复，人工回复不受影响";
    $("ship-switch").title = "一键开启或关闭全部账号的自动发货，只对商品资料里开了自动发货的商品生效";
  }
  renderHeadSwitch($("list-auto"), account, "auto_reply_enabled");
  renderHeadSwitch($("list-ship"), account, "auto_ship_enabled");
}

// 自动回复与飞书只开一种：开启自动回复时后端同时关闭飞书（重启服务后断开）。
async function switchAutoReply(payload) {
  try {
    const body = await api("/api/auto-reply", payload);
    if (body.feishu_disabled) {
      setMessage("已关闭飞书（自动回复与飞书只开一种），重启服务后生效。");
      refreshFeishu();
    }
  } catch (error) { setMessage(error.message, true); }
  refreshStatus();
}

$("list-auto").addEventListener("change", (event) => {
  const payload = { enabled: event.target.checked };
  if (state.account) payload.account = state.account;
  switchAutoReply(payload);
});
$("list-ship").addEventListener("change", async (event) => {
  const payload = { enabled: event.target.checked };
  if (state.account) payload.account = state.account;
  try { await api("/api/auto-ship", payload); } catch (error) { setMessage(error.message, true); }
  refreshStatus();
});

async function reconnectAccount(account) {
  try {
    await api("/api/accounts/reconnect", { account: account.account_key });
    setMessage(`已提交，「${account.name}」几秒内重新连接。`);
  } catch (error) { setMessage(error.message, true); }
  refreshStatus();
}

function openDeleteAccount(account) {
  state.deleting = account;
  $("account-summary").textContent = `确定删除账号「${account.name}」吗？`;
  $("account-error").textContent = "";
  $("account-dialog").showModal();
}

$("account-form").addEventListener("submit", async (event) => {
  if (event.submitter && event.submitter.value === "cancel") return;
  event.preventDefault();
  try {
    const key = state.deleting.account_key;
    const { deleted } = await api("/api/accounts/delete", { account: key });
    $("account-dialog").close();
    // 账号的会话已一并删除：正在查看的会话属于该账号时关闭。
    if (state.current && state.current.account_key === key) { state.current = null; showChat(null); }
    setMessage(`已删除账号 ${deleted.name}，取消未发回复 ${deleted.cancelled_replies} 条、发货 ${deleted.cancelled_shipments} 条`);
  } catch (error) { $("account-error").textContent = error.message; }
  refreshStatus();
});

async function refreshStatus() {
  try {
    state.status = await api("/api/status");
    renderStatus(state.status);
    // 账号名称取自状态：名称变化（首次加载、取得闲鱼昵称）时重绘用到名称的列表，未变不重绘以免打断操作。
    const names = JSON.stringify(state.status.accounts.map((a) => [a.account_key, a.name]));
    if (names !== state.accountNames) {
      state.accountNames = names;
      if (state.items) { renderItems(); renderSyncAccounts(); }
      if (state.rules) renderRules();
    }
  } catch (error) {
    $("bridge-nav-text").textContent = "界面连接异常";
    $("bridge-nav").className = "nav bad";
    $("bridge-pill").textContent = "界面连接异常";
    $("bridge-pill").className = "state bad";
    setMessage(error.message, true);
  }
}

// ---------- 会话 ----------
const chatKey = (chat) => `${chat.account_key}|${chat.cid}|${chat.customer_uid}`;
const pausedNow = (chat) => chat.paused_until * 1000 > Date.now();
// 关闭本会话自动回复：截止时间为状态接口给出的“一直关闭”值（store.PAUSE_FOREVER）。
const closedNow = (chat) => chat.paused_until >= (state.status?.auto_reply?.pause_forever ?? Infinity);
const humanWait = () => state.status?.auto_reply?.human_wait_seconds ?? 30;
const pauseMinutes = () => state.status?.auto_reply?.manual_pause_minutes ?? 30;
const stageClass = (stage) => `chip ${STAGE_CLASS[stage] ?? ""}`;

// 打开会话即标记已读；失败只提示，不影响查看。
async function markRead(chat) {
  if (!chat.unread) return;
  chat.unread = 0;
  try { await api("/api/chats/read", { account: chat.account_key, cid: chat.cid }); }
  catch (error) { setMessage(error.message, true); }
  // 已读后账号栏角标随状态刷新减少。
  refreshStatus();
}

function renderStageTabs() {
  $("stage-tabs").replaceChildren(...STAGE_TABS.map((stage) => {
    const count = state.chats.filter((c) => stage === "全部" || c.order_stage === stage).length;
    const cls = `stage-tab${state.stage === stage ? " on" : ""}${HOT_STAGES.includes(stage) && count ? " hot" : ""}`;
    return h("button", { type: "button", role: "tab", class: cls, "aria-selected": String(state.stage === stage),
                         onclick: () => { state.stage = stage; renderStageTabs(); renderChats(); } },
      stage, h("span", { class: "n" }, count));
  }));
}

function openChat(chat) {
  closeChatZoom();
  state.current = chat;
  state.lastTranscript = "";
  clearPendingImage();
  markRead(chat);
  renderChats();
  refreshTranscript();
}

// 本店头像图片：盖在首字上，没有地址或加载失败（移除图片）即显示首字。
// alicdn 对失效图片回 404 并附 1×1 透明 GIF，不触发 error，按加载后尺寸判定失败。
function avatarImage(url) {
  return url ? h("img", { src: url, alt: "", loading: "lazy", referrerpolicy: "no-referrer",
                          onerror: (event) => event.target.remove(),
                          onload: (event) => event.target.naturalWidth <= 1 && event.target.remove() }) : null;
}

// 买家头像只显示昵称首字（2026-11-26 不再查买家真实头像）。
function buyerAvatar(chat, ...extra) {
  return h("span", { class: "buyer-av" }, (chat.customer_name || "?").slice(0, 1).toUpperCase(), ...extra);
}

// 本店头像：真实头像（/api/status 的 avatar_url）盖在按编号取色的店铺名首字上。
function shopAvatar(key, name, url) {
  const avatar = h("span", { class: "avatar" }, avatarImage(url), (name || key).slice(0, 1));
  avatar.style.background = avatarColor(key);
  return avatar;
}

// 弹窗独立于会话列表。轮询重绘或新消息改变排序时，始终编辑右键点中的买家。
const flagNames = { red: "红色", orange: "橙色", yellow: "黄色", green: "绿色", blue: "蓝色", purple: "紫色" };
const flagIcon = () => $("flag-icon").content.cloneNode(true);
const noteDialog = $("note-dialog");
const selectedFlag = () => $("note-flags").querySelector('[aria-pressed="true"]')?.dataset.flag || "";
let noteTarget = null, noteRevision = 0;

function selectFlag(color) {
  for (const button of $("note-flags").children) {
    const selected = button.dataset.flag === color;
    button.setAttribute("aria-pressed", String(selected));
    button.title = button.getAttribute("aria-label") + (selected ? "，再次点击取消" : "");
  }
}

$("note-flags").replaceChildren(...Object.entries(flagNames).map(([color, name]) =>
  h("button", { type: "button", "data-flag": color, "aria-label": name + "小旗",
    onclick: (event) => {
      selectFlag(event.currentTarget.getAttribute("aria-pressed") === "true" ? "" : color);
      $("note-text").focus();
    } }, flagIcon())));

function openNote(event, chat) {
  event.preventDefault();
  if ($("note-save").disabled) return;
  closeChatMenu();
  // 保留直接标记买家的入口。点头像或空白处时默认复制昵称。
  const field = event.target.closest(".ci-name, .ci-note, .ci-prev, .ci-time, .chip")
    || event.currentTarget.querySelector(".ci-name");
  const name = field.matches(".ci-name") ? "昵称" : field.matches(".ci-note") ? "备注"
    : field.matches(".ci-prev") ? "消息" : field.matches(".ci-time") ? "时间" : "标签";
  const [label, copy] = textCopyItem(field, "复制" + name);
  $("note-copy").textContent = label;
  $("note-copy").onclick = () => {
    copy();
    // 已修改的小旗或备注仍可继续编辑，复制不丢弃草稿。
    if ($("note-text").value === chat.customer_note && selectedFlag() === chat.customer_flag) closeNote();
    else $("note-text").focus();
  };
  noteTarget = chat;
  selectFlag(chat.customer_flag);
  $("note-text").value = chat.customer_note;
  $("note-text").placeholder = `给${chat.customer_name}写备注`;
  noteDialog.setAttribute("aria-label", `${chat.account_name} · ${chat.customer_name}的备注`);
  noteDialog.show();
  positionMenu(event, noteDialog);
  $("note-text").focus();
}

function closeNote() {
  if (!noteDialog.open || $("note-save").disabled) return;
  noteDialog.close();
  $("note-copy").onclick = null;
  noteTarget = null;
}

$("note-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!noteTarget || $("note-save").disabled) return;
  const chat = noteTarget;
  const flag = selectedFlag();
  const note = $("note-text").value.trim();
  for (const field of event.target.elements) field.disabled = true;
  try {
    await api("/api/chats/note", { account: chat.account_key, account_uid: chat.account_uid,
      cid: chat.cid, customer: chat.customer_uid, flag, note });
  } catch {
    setMessage("备注保存失败，请重试。若会话已变更，请重新打开备注。", true);
    return;
  } finally {
    for (const field of event.target.elements) field.disabled = false;
    $("note-text").focus();
  }
  closeNote();
  noteRevision++;
  for (const row of state.chats) {
    if (row.account_key === chat.account_key && row.account_uid === chat.account_uid && row.customer_uid === chat.customer_uid) {
      row.customer_flag = flag;
      row.customer_note = note;
    }
  }
  renderChats();
  setMessage(flag || note ? "备注已保存" : "备注已移除");
});

function renderChats() {
  const current = state.current ? chatKey(state.current) : "";
  const shown = state.chats.filter((c) => state.stage === "全部" || c.order_stage === state.stage);
  // 排序：未读在前，其余保持接口的时间顺序；选中会话不挪位置，只切换高亮。
  const ordered = [...shown.filter((c) => c.unread), ...shown.filter((c) => !c.unread)];
  const showAccount = !state.account;
  $("chats").replaceChildren(...(ordered.length ? ordered.map((chat) => {
    const active = chatKey(chat) === current;
    const mode = closedNow(chat) ? "已关闭" : pausedNow(chat) ? "已暂停" : chat.manual_at ? "人工优先" : "";
    return h("button", { type: "button", class: `ci${active ? " on" : ""}${chat.unread ? " un" : ""}`,
                         title: state.listFold ? [chat.customer_name, chat.customer_note, chat.last_text].filter(Boolean).join("\n") : null,
                         oncontextmenu: (event) => openNote(event, chat),
                         onclick: () => openChat(chat) },
      buyerAvatar(chat, chat.unread ? h("span", { class: "ub", title: "待回复" }) : null,
        chat.customer_flag ? h("span", { "data-flag": chat.customer_flag, title: flagNames[chat.customer_flag] + "小旗" }, flagIcon()) : null),
      h("span", { class: "ci-body" },
        h("span", { class: "ci-top" }, h("span", { class: "ci-name", title: chat.customer_name }, chat.customer_name),
          chat.customer_note ? h("span", { class: "ci-note", title: chat.customer_note }, chat.customer_note) : null,
          h("span", { class: "ci-time", title: fmtTime(chat.last_at) }, fmtShort(chat.last_at))),
        h("span", { class: "ci-prev" }, chat.last_text),
        h("span", { class: "chips" },
          chat.order_stage ? h("span", { class: stageClass(chat.order_stage) }, chat.order_stage) : null,
          mode ? h("span", { class: "chip manual" }, mode) : null,
          showAccount ? h("span", { class: "chip line" }, chat.account_name) : null,
          chat.unread && chat.decision
            ? h("span", { class: "chip line" }, decisionText(chat.decision, chat.detail)) : null)));
  }) : [h("div", { class: "empty" }, state.stage === "全部" ? "暂无会话" : `暂无“${state.stage}”的会话`)]));
}

const chatFilter = () => new URLSearchParams({ account: state.account, name: $("chat-name").value.trim(),
                                               limit: CHAT_LIMIT });

async function refreshChats() {
  try {
    const params = chatFilter(), revision = noteRevision;
    const { chats } = await api(`/api/chats?${params}`);
    // 防止保存前发出的查询回包覆盖刚保存的备注。
    if (revision !== noteRevision || chatFilter().toString() !== params.toString()) return;
    state.chats = chats;
    if (state.current) state.current = state.chats.find((c) => chatKey(c) === chatKey(state.current)) || state.current;
    // 正在查看的会话来了新消息，直接算已读；窗口最小化或不在前台时保留未读。
    if (state.current && state.tab === "chats" && document.hasFocus()) markRead(state.current);
    renderStageTabs();
    renderChats();
  } catch (error) { setMessage(error.message, true); }
}

// 有无当前会话：切换聊天区与信息栏的空状态。
function showChat(chat) {
  const has = !!chat;
  $("chat-empty").classList.toggle("hidden", has);
  $("chat-header").classList.toggle("hidden", !has);
  $("transcript").classList.toggle("hidden", !has);
  $("reply-form").classList.toggle("hidden", !has);
  $("ctx-empty").classList.toggle("hidden", has);
  $("ctx-body").classList.toggle("hidden", !has);
  if (!has) {
    closeChatZoom();
    $("transcript").replaceChildren();
    $("tab-chats").classList.remove("ctx-open");
  }
}

function renderChatHeader(chat) {
  // 只显示昵称不放头像：会话列表和聊天记录里已有头像（2026-11-26 用户要求）。
  $("chat-header").replaceChildren(
    h("div", { class: "who" }, h("strong", {}, chat.customer_name)),
    chat.order_stage ? h("span", { class: stageClass(chat.order_stage) }, chat.order_stage) : null,
    // 窗口较窄时右侧信息栏收起为抽屉，由此按钮拉出；宽屏下订单栏收起后由此展开。
    h("button", { type: "button", class: "btn sm ctx-toggle", onclick: toggleCtx }, "订单/商品"));
}

// 会话列表与订单栏折叠：状态存数据目录（prefs.fold），保存失败时只在本次生效。宽屏阈值与 app.css 一致。
const NARROW = window.matchMedia("(max-width: 1359px)");
function applyFold() {
  $("tab-chats").classList.toggle("list-fold", state.listFold);
  $("tab-chats").classList.toggle("ctx-hide", state.ctxHide);
  const label = state.listFold ? "展开会话列表" : "收起会话列表";
  $("list-fold").setAttribute("aria-label", label);
  $("list-fold").title = label;
  // 打开页面时也会调用本函数，与已存状态（未存过即都展开）相同时不写回。
  if ((prefs.fold?.list === true) !== state.listFold || (prefs.fold?.ctx === true) !== state.ctxHide) {
    savePref("fold", { list: state.listFold, ctx: state.ctxHide });
  }
}

function toggleCtx() {
  if (NARROW.matches) $("tab-chats").classList.toggle("ctx-open");
  else { state.ctxHide = false; applyFold(); }
}

// 右侧“本会话自动回复”卡片与输入框上方的状态提示。
// 本会话开关默认跟随账号：账号未开启时显示为关且不能点；账号开启时，关掉只停本会话（一直关闭，直到打开），
// 限时暂停期间也显示为关，打开即恢复。人工优先期间仍算开着，超时由自动回复接手。
function renderModePanel(chat) {
  const paused = pausedNow(chat), closed = closedNow(chat);
  const account = accountOf(chat.account_key);
  const accountOff = Boolean(account && !account.auto_reply_enabled);
  // 开关已表明开或关，状态文字只在需要补充时显示（已关闭、暂停截止时间、人工优先）。
  $("ctx-mode").textContent = accountOff ? ""
    : closed ? "已关闭本会话自动回复。"
    : paused ? `已暂停自动回复，至 ${fmtTime(chat.paused_until)} 自动恢复。`
    : chat.manual_at ? `人工优先：买家新消息 ${humanWait()} 秒无人回复由自动回复接手。` : "";
  const toggle = $("chat-auto");
  toggle.checked = !accountOff && !paused;
  toggle.disabled = accountOff;
  // 开着时才能限时暂停；“恢复自动回复”只在人工优先时出现，用来取消人工优先。
  const on = toggle.checked;
  $("ctx-mode-actions").replaceChildren(...[
    on ? h("button", { type: "button", class: "btn sm", onclick: () => chatAction("/api/pause", { minutes: pauseMinutes() }) },
      `暂停 ${pauseMinutes()} 分钟`) : null,
    on && chat.manual_at ? h("button", { type: "button", class: "btn sm", onclick: () => chatAction("/api/resume") },
      "恢复自动回复") : null,
  ].filter(Boolean));
}
$("chat-auto").addEventListener("change", (event) => {
  chatAction(event.target.checked ? "/api/resume" : "/api/pause", event.target.checked ? {} : { forever: true });
});

function renderContext(chat) {
  renderModePanel(chat);
}

async function chatAction(path, extra = {}) {
  const chat = state.current;
  if (!chat) return;
  try { await api(path, { account: chat.account_key, cid: chat.cid, ...extra }); }
  catch (error) { setMessage(error.message, true); }
  await refreshChats();
  if (state.current) { renderChatHeader(state.current); renderContext(state.current); }
}

// 预览复用已加载的闲鱼图片或本地 blob 地址，不改变气泡尺寸和聊天记录的滚动位置。
const chatZoom = $("chat-zoom");
let chatZoomTimer;
function cancelChatZoomTimer() {
  clearTimeout(chatZoomTimer);
  chatZoomTimer = null;
}

function closeChatZoom() {
  cancelChatZoomTimer();
  chatZoom.classList.remove("pinned");
  chatZoom.replaceChildren();
}

function showChatZoom(img, pinned) {
  cancelChatZoomTimer();
  if (!img.isConnected || img.naturalWidth <= 1 || img.naturalHeight <= 1) return;
  if (chatZoom.firstChild?.src !== img.src) {
    const large = img.cloneNode();
    large.removeAttribute("loading");
    large.style.setProperty("--ratio", img.naturalWidth / img.naturalHeight);
    // 小图也放大，最多为原宽的三倍，避免图标铺满窗口。
    large.style.maxWidth = `${img.naturalWidth * 3}px`;
    chatZoom.replaceChildren(large);
  }
  chatZoom.classList.toggle("pinned", pinned);
  chatZoom.scrollTop = 0;
}

function hideHoverZoom() {
  if (!chatZoom.classList.contains("pinned")) closeChatZoom();
}

// 关闭固定大图时浏览器会重新触发缩略图的 pointerenter，等鼠标实际移动后才再次预览。
function scheduleChatZoom(event) {
  if (chatZoomTimer || chatZoom.firstChild || event.pointerType === "touch" || event.buttons) return;
  const img = event.target;
  if (!img.complete || !img.naturalWidth || !img.matches(":hover")) return;
  chatZoomTimer = setTimeout(() => {
    if (img.matches(":hover") && $("chat-menu").classList.contains("hidden")) showChatZoom(img, false);
    else chatZoomTimer = null;
  }, 180);
}

function chatImage(attrs) {
  return h("img", { class: "chat-image", ...attrs, onpointermove: scheduleChatZoom, onload: scheduleChatZoom,
                    onpointerleave: hideHoverZoom, oncontextmenu: hideHoverZoom, ondragstart: hideHoverZoom,
                    onclick: (event) => showChatZoom(event.target, true) });
}

chatZoom.addEventListener("click", closeChatZoom);
$("transcript").addEventListener("scroll", hideHoverZoom);
window.addEventListener("blur", closeChatZoom);

// 闲鱼图片（客户图片与本人在 App 发的图片）只显示图片 CDN 地址（与 CSP 一致）。
// data-fetch 是右键复制、另存时取图片的本地接口（CSP 不允许页面直连 CDN），data-at 用于另存文件名。
function messageBody(m, chat) {
  if (m.item_card) return shareCard(m.item_card, chat.account_key);
  // 早期版本未补到正文的卡片只存了摘要。
  if (m.text === "[卡片消息]") return "[卡片消息]（未取到正文，请到闲鱼查看）";
  if (m.image_source === "local" && m.image_ref) return outgoingThumb(m.image_ref, m.at);
  if (!(m.image_url || "").startsWith("https://img.alicdn.com/")) return m.text;
  return chatImage({ src: m.image_url, alt: m.role === "seller" ? "我方图片" : "客户图片", loading: "lazy",
                     referrerpolicy: "no-referrer", "data-fetch": `/api/chat-image?url=${encodeURIComponent(m.image_url)}`,
                     "data-at": m.at });
}

// 订单卡片和方括号系统提示（如“[我已付款，等待你发货]”）居中显示，与买家消息区分。
const isSystemMessage = (m) => m.role === "buyer" && !m.image_url && !m.item_card
  && (m.message_type === "card" || /^\[[^\n]*\]$/.test((m.text || "").trim()));

// 本地发送的图片：接口需令牌，不能直接作为 img 地址；带令牌取回后用 blob: 地址显示，按标识缓存。
const thumbs = new Map();
function outgoingThumb(ref, at) {
  const cached = thumbs.get(ref);
  if (cached === "") return "[图片]（已清理）";
  const path = `/api/outgoing-image?ref=${encodeURIComponent(ref)}`;
  const img = chatImage({ alt: "已发送图片", "data-fetch": path, "data-at": at });
  if (typeof cached === "string") { img.src = cached; return img; }
  const pending = cached || fetch(path, { headers: { "X-Token": token } })
    .then((response) => (response.ok ? response.blob() : null))
    .then((blob) => { const url = blob ? URL.createObjectURL(blob) : ""; thumbs.set(ref, url); return url; })
    .catch(() => { thumbs.delete(ref); return null; });
  if (!cached) thumbs.set(ref, pending);
  pending.then((url) => {
    if (url) img.src = url;
    else if (url === "") img.replaceWith("[图片]（已清理）");
  });
  return img;
}

// 桌面窗口关闭了 WebView2 默认菜单，各页共用同一个右键菜单。
function closeChatMenu() {
  const menu = $("chat-menu");
  if (menu.classList.contains("hidden")) return;
  menu.classList.add("hidden");
  menu.replaceChildren();
}

function openChatMenu(event, items) {
  event.preventDefault();
  const menu = overlay("chat-menu");
  menu.replaceChildren(...items.map(([text, run]) => h("button", { type: "button", class: "chat-menu-item", role: "menuitem",
    // 不抢走输入焦点，也不触发外层的“点击别处关闭”。
    onmousedown: (e) => e.preventDefault(),
    onclick: (e) => { e.stopPropagation(); closeChatMenu(); run(); } }, text)));
  menu.classList.remove("hidden");
  positionMenu(event, menu);
}

function positionMenu(event, menu) {
  // 靠近窗口右边或底边时向内收，菜单不超出窗口。
  menu.style.left = `${Math.max(0, Math.min(event.clientX, innerWidth - menu.offsetWidth - 4))}px`;
  menu.style.top = `${Math.max(0, Math.min(event.clientY, innerHeight - menu.offsetHeight - 4))}px`;
}

async function chatImageBlob(img) {
  const response = await fetch(img.dataset.fetch, { headers: { "X-Token": token } });
  if (!response.ok) {
    let error = "";
    try { error = (await response.json()).error; } catch { /* 非 JSON 响应用默认提示 */ }
    throw new Error(error || "图片已清理或获取失败");
  }
  return response.blob();
}

// 剪贴板只接受 PNG 图片：JPG 经 canvas 转换。
async function pngBlob(blob) {
  if (blob.type === "image/png") return blob;
  const bitmap = await createImageBitmap(blob);
  const canvas = h("canvas", { width: bitmap.width, height: bitmap.height });
  canvas.getContext("2d").drawImage(bitmap, 0, 0);
  bitmap.close();
  return new Promise((resolve, reject) => canvas.toBlob(
    (png) => (png ? resolve(png) : reject(new Error("图片转换失败"))), "image/png"));
}

const clipboardError = (error) => (error instanceof DOMException ? "剪贴板不可用，请稍后重试" : error.message);

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); setMessage("已复制"); }
  catch (error) { setMessage(`复制失败：${clipboardError(error)}`, true); }
}

async function copyChatImage(img) {
  try {
    const png = await pngBlob(await chatImageBlob(img));
    await navigator.clipboard.write([new ClipboardItem({ "image/png": png })]);
    setMessage("图片已复制");
  } catch (error) { setMessage(`复制图片失败：${clipboardError(error)}`, true); }
}

// 另存文件名取消息时间，如“闲鱼图片_20261125_153012.jpg”。
function imageFileName(img, type) {
  const d = new Date(Number(img.dataset.at || 0) * 1000 || Date.now());
  const stamp = `${d.getFullYear()}${pad(d.getMonth() + 1)}${pad(d.getDate())}_${pad(d.getHours())}${pad(d.getMinutes())}${pad(d.getSeconds())}`;
  return `闲鱼图片_${stamp}.${type === "image/png" ? "png" : "jpg"}`;
}

// 桌面窗口把下载交给保存对话框，浏览器模式按浏览器的下载设置保存。
async function saveChatImage(img) {
  try {
    const blob = await chatImageBlob(img);
    const url = URL.createObjectURL(blob);
    h("a", { href: url, download: imageFileName(img, blob.type) }).click();
    // 保存对话框确认后才读取内容，留足时间再释放。
    setTimeout(() => URL.revokeObjectURL(url), 10 * 60 * 1000);
  } catch (error) { setMessage(`图片另存失败：${error.message}`, true); }
}

// 只取点中字段的正文，避免带上同一格的状态标签、按钮或下拉框的其他选项。
function fieldText(target) {
  if (target.matches("select")) return target.selectedOptions[0]?.label || "";
  if (!target.childElementCount) return target.textContent;
  const text = [...target.childNodes].filter((node) => node.nodeType === Node.TEXT_NODE)
    .map((node) => node.textContent).join("").trim();
  // 教程等说明文字里的加粗、链接仍属于同一句话。
  return text && target.matches("p, li") ? target.innerText : text;
}

function textCopyItem(target, label = "复制", text = target.textContent) {
  // 打开时固定文本，防止点击菜单前轮询重绘。允许跨字段、跨消息选择。
  const selection = getSelection();
  const selected = selection && !selection.isCollapsed && selection.containsNode(target, true) ? selection.toString() : "";
  return [selected ? "复制所选" : label, () => copyText(selected || text)];
}

document.addEventListener("contextmenu", (event) => {
  const target = event.target;
  if (event.defaultPrevented || !(target instanceof HTMLElement) || target.closest("#chat-menu, #note-copy")) return;
  if (target.matches("input, textarea")) {
    if (!target.matches('[type="checkbox"], [type="radio"], [type="file"], [type="hidden"]')) inputMenu(event);
    return;
  }
  if (target.matches("img.chat-image")) {
    openChatMenu(event, [["复制图片", () => copyChatImage(target)], ["图片另存为…", () => saveChatImage(target)]]);
    return;
  }
  const text = fieldText(target);
  if (text.trim()) openChatMenu(event, [textCopyItem(target, "复制", text)]);
});
document.addEventListener("pointerdown", (event) => {
  if (event.target.closest("#chat-menu")) return;
  closeChatMenu();
  if (!noteDialog.contains(event.target)) closeNote();
});
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || event.isComposing) return;
  if ($("chat-menu").classList.contains("hidden")) {
    closeChatZoom();
    return closeNote();
  }
  event.preventDefault();
  closeChatMenu();
});
document.addEventListener("scroll", closeChatMenu, true);
document.addEventListener("close", (event) => {
  if (event.target.contains($("chat-menu"))) closeChatMenu();
  if (event.target.contains($("toast"))) $("toast").classList.add("hidden");
}, true);
window.addEventListener("blur", closeChatMenu);
window.addEventListener("resize", closeChatMenu);
window.addEventListener("resize", () => {
  if (noteDialog.open) positionMenu({ clientX: noteDialog.offsetLeft, clientY: noteDialog.offsetTop }, noteDialog);
});

async function refreshTranscript() {
  const chat = state.current;
  showChat(chat);
  if (!chat) return;
  renderChatHeader(chat);
  renderContext(chat);
  refreshShipment(chat);
  try {
    const params = new URLSearchParams({ account: chat.account_key, cid: chat.cid, customer: chat.customer_uid });
    const { messages } = await api(`/api/transcript?${params}`);
    // 请求期间已切换到其他会话：丢弃结果，避免把上一个会话的记录画到当前会话下。
    if (!state.current || chatKey(state.current) !== chatKey(chat)) return;
    const signature = JSON.stringify(messages);
    if (signature === state.lastTranscript) return;
    const box = $("transcript");
    hideHoverZoom();
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40 || !state.lastTranscript;
    state.lastTranscript = signature;
    // 气泡不带头像（2026-11-26 本人要求）：买家靠左白底，我方靠右黄底，系统提示居中。
    box.replaceChildren(...messages.map((m) => {
      const sys = isSystemMessage(m);
      return h("div", { class: `bubble ${sys ? "sys" : m.role}` },
        h("div", { class: "bcol" },
          h("div", { class: "bub" }, messageBody(m, chat)),
          h("div", { class: m.item_card && m.state === "FAILED" ? "meta send-error" : "meta" }, fmtTime(m.at), " ",
            m.role === "buyer" ? decisionText(m.decision, m.detail)
              : m.source === "app" ? "闲鱼 App 人工回复"
                : `${label("source", m.source)} · ${label("task", m.state)}${m.error ? ` · ${m.error}` : ""}`)));
    }));
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (error) { setMessage(error.message, true); }
}

// 商品卡片只打开固定商品地址，不直接使用对方提供的跳转链接。
async function openSharedItem(account, itemId, target = "bitbrowser") {
  setMessage(target === "system" ? "正在打开系统浏览器…" : "正在打开比特窗口…");
  try {
    await api("/api/items/open", { account, item_id: itemId, target });
    setMessage("");
  } catch (error) { setMessage(error.message, true); }
}

function shareContent(item, inChat) {
  const img = h("img", { alt: "", class: "hidden", referrerpolicy: "no-referrer" });
  const empty = h("span");
  const title = item.title || "商品 " + item.item_id;
  showItemImage(img, empty, item);
  return [
    h("span", { class: "share-pic" }, img, empty),
    h("span", { class: "share-info" },
      h("span", { class: "share-name", title }, title),
      h("span", { class: "share-line" },
        item.price ? h("span", { class: "share-price" }, "¥" + item.price) : null,
        h("span", { class: "muted" }, inChat ? "查看商品详情" : "ID " + item.item_id))),
  ];
}

function shareCard(item, account) {
  const id = item.item_id;
  return h("button", {
    type: "button", class: "share-card", title: "在当前店铺的比特窗口打开商品",
    onclick: () => openSharedItem(account, id),
    oncontextmenu: (event) => {
      const field = event.target.closest(".share-price, .share-name, .muted")
        || event.currentTarget.querySelector(".share-name");
      openChatMenu(event, [
        ["使用比特浏览器打开", () => openSharedItem(account, id)],
        ["使用系统浏览器打开", () => openSharedItem(account, id, "system")],
        ["复制商品链接", () => copyText("https://www.goofish.com/item?id=" + encodeURIComponent(id))],
        textCopyItem(field, field.matches(".share-price") ? "复制价格" : field.matches(".share-name") ? "复制商品标题" : "复制"),
      ]);
    },
  }, ...shareContent(item, true));
}

// 选品时固定买家与账号。弹窗内只发送选中商品，输入框中的草稿和待发图片留在原处。
let picker = null;
function shareStatus(text, error = false) {
  $("share-status").className = error ? "bad" : "muted";
  $("share-status").textContent = text;
}

function renderShareItems() {
  const current = picker;
  if (!current || current.busy) return;
  const query = $("share-search").value.trim().toLowerCase();
  const matches = current.items.filter((item) => item.title.toLowerCase().includes(query) || item.item_id.includes(query));
  shareStatus(matches.length ? "最近同步的在售商品 · " + matches.length + " 件"
    : current.items.length ? "没有匹配的商品，请换个关键词" : "暂无在售商品，请先同步商品");
  const list = $("share-list");
  list.replaceChildren();
  list.scrollTop = 0;
  let offset = 0;
  function more() {
    const batch = matches.slice(offset, offset + 30);
    for (const item of batch) {
      list.append(h("div", { class: "share-row" }, ...shareContent(item, false),
        h("button", { type: "button", class: "btn sm primary",
          onclick: () => sendShareItem(current, item) }, "发送")));
    }
    offset += batch.length;
    if (offset < matches.length) list.append(h("button", { type: "button", class: "link",
      onclick: (event) => { event.currentTarget.remove(); more(); } }, "显示更多"));
  }
  more();
}

function shareBusy(current, busy) {
  current.busy = busy;
  $("share-sync").disabled = $("share-search").disabled = busy;
  $("share-list").inert = busy;
}

async function loadShareItems(current, sync = false) {
  if (!current || current.busy) return;
  const key = current.chat.account_key;
  shareBusy(current, true);
  shareStatus(sync ? "正在同步本店在售商品…" : "正在读取商品…");
  try {
    if (sync) await api("/api/items/sync", { account_key: key });
    if (current !== picker) return;
    const { items } = await api("/api/share-items?account=" + encodeURIComponent(key));
    if (current !== picker) return;
    current.items = items;
    shareBusy(current, false);
    renderShareItems();
    $("share-search").focus();
  } catch (error) {
    if (current !== picker) return;
    shareBusy(current, false);
    shareStatus(error.message, true);
  }
}

async function sendShareItem(current, item) {
  if (current !== picker || current.busy) return;
  const chat = current.chat;
  if (!state.current || chatKey(chat) !== chatKey(state.current)) {
    shareStatus("会话已切换，请关闭后重新选择商品", true);
    return;
  }
  shareBusy(current, true);
  shareStatus("正在提交商品卡片…");
  try {
    await api("/api/reply-item", { account: chat.account_key, cid: chat.cid, customer: chat.customer_uid,
                                   item_id: item.item_id });
    if (current === picker) $("share-dialog").close();
    setMessage("商品卡片已加入发送队列");
  } catch (error) {
    if (current !== picker) setMessage(error.message, true);
    else { shareBusy(current, false); shareStatus(error.message, true); }
    return;
  }
  await refreshChats();
  refreshTranscript();
}

$("item-pick").addEventListener("click", () => {
  const chat = state.current;
  if (!chat || picker) return;
  picker = { chat, items: [], busy: false };
  $("share-to").textContent = (chat.account_name || chat.account_key) + " · 发给 " + chat.customer_name;
  $("share-search").value = "";
  $("share-list").replaceChildren();
  $("share-dialog").showModal();
  loadShareItems(picker);
});
$("share-dialog").addEventListener("close", () => { picker = null; });
$("share-close").addEventListener("click", () => $("share-dialog").close());
$("share-search").addEventListener("input", renderShareItems);
$("share-sync").addEventListener("click", () => loadShareItems(picker, true));

// 回车或“发送”按钮：有待发图片先发图片，再发文字；只有其一就只发其一。图片失败时保留文字不发。
let replySending = false;
$("reply-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const chat = state.current;
  const text = $("reply-text").value.trim();
  if (!chat || (!text && !state.pendingImage) || replySending) return;
  replySending = true;
  try {
    if (state.pendingImage) await sendPendingImage(chat);
    if (text) {
      await api("/api/reply", { account: chat.account_key, cid: chat.cid, customer: chat.customer_uid, text });
      $("reply-text").value = "";
    }
  } catch (error) { setMessage(error.message, true); }
  finally { replySending = false; }
  await refreshChats();
  refreshTranscript();
});
// Enter 发送，Shift+Enter 换行；输入法选字时的回车只用于上屏，不发送。
$("reply-text").addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  $("reply-form").requestSubmit();
});
// 昵称筛选：停止输入 300 毫秒后再查询；只筛选列表，不影响正在查看的会话。
let nameTimer = null;
$("chat-name").addEventListener("input", () => { clearTimeout(nameTimer); nameTimer = setTimeout(refreshChats, 300); });
$("ctx-close").addEventListener("click", () => {
  if (NARROW.matches) $("tab-chats").classList.remove("ctx-open");
  else { state.ctxHide = true; applyFold(); }
});
$("list-fold").addEventListener("click", () => { state.listFold = !state.listFold; applyFold(); renderChats(); });
state.listFold = prefs.fold?.list === true;
state.ctxHide = prefs.fold?.ctx === true;
applyFold();

// ---------- 图片回复 ----------
// 选择文件或在输入框 Ctrl+V 粘贴截图，先预览，点“发送图片”或在输入框按回车才上传；大小与格式先在本地校验。
const MAX_IMAGE_BYTES = 10 * 1024 * 1024;
function clearPendingImage() {
  if (state.pendingImage) URL.revokeObjectURL(state.pendingImage.url);
  state.pendingImage = null;
  $("image-preview").classList.add("hidden");
  $("reply-image").value = "";
}

function setPendingImage(file) {
  clearPendingImage();
  if (!file) return;
  if (!["image/png", "image/jpeg"].includes(file.type)) { setMessage("仅支持 PNG/JPG/JPEG 图片", true); return; }
  if (file.size > MAX_IMAGE_BYTES) { setMessage("图片超过 10 MiB，请缩小后重新发送", true); return; }
  state.pendingImage = { file, url: URL.createObjectURL(file) };
  $("image-preview-img").src = state.pendingImage.url;
  $("image-preview-name").textContent = `${file.name || "粘贴的截图"} · ${Math.ceil(file.size / 1024)} KB`;
  $("image-preview").classList.remove("hidden");
  // 选择文件或拖入后焦点回到输入框，可直接按回车发送。
  $("reply-text").focus();
}

$("image-pick").addEventListener("click", () => $("reply-image").click());
$("reply-image").addEventListener("change", (event) => setPendingImage(event.target.files[0]));
$("reply-text").addEventListener("paste", (event) => {
  const item = [...(event.clipboardData?.items || [])].find((i) => i.kind === "file" && i.type.startsWith("image/"));
  if (!item) return;
  event.preventDefault();
  setPendingImage(item.getAsFile());
});
$("image-cancel").addEventListener("click", clearPendingImage);

// 仅回复框接受图片，其他输入框只插入文字。
async function pasteInput(box) {
  box.focus();
  try {
    for (const item of await navigator.clipboard.read()) {
      const type = item.types.find((t) => t.startsWith("image/"));
      if (type && box === $("reply-text")) { setPendingImage(new File([await item.getType(type)], "", { type })); return; }
      if (item.types.includes("text/plain")) {
        // execCommand 插入可用 Ctrl+Z 撤销，并按 maxlength 截断。
        const text = await (await item.getType("text/plain")).text();
        if (document.activeElement === box) document.execCommand("insertText", false, text);
        return;
      }
    }
  } catch (error) { setMessage(`粘贴失败：${clipboardError(error)}`, true); }
}

function inputMenu(event) {
  event.preventDefault();
  const box = event.target;
  const editable = !box.readOnly && !box.disabled;
  const sensitive = box.matches('#set-ai-key, [type="password"]');
  const value = box.value;
  const { selectionStart: start, selectionEnd: end } = box;
  // 数字框不支持 setSelectionRange，仅复制所选数字或整个值。
  const selected = start !== null ? value.slice(start, end) : document.activeElement === box ? getSelection().toString() : "";
  const items = [];
  if (editable && !sensitive && selected && start !== null) {
    items.push(["剪切", async () => {
      // 复制失败时不删除，避免文字丢失。
      try { await navigator.clipboard.writeText(selected); }
      catch (error) { setMessage(`剪切失败：${clipboardError(error)}`, true); return; }
      if (document.activeElement !== box || box.value !== value) return;
      box.setSelectionRange(start, end);
      document.execCommand("delete");
    }]);
  }
  if (!sensitive && value) items.push(["复制", () => copyText(selected || value)]);
  if (editable) items.push(["粘贴", () => pasteInput(box)]);
  if (items.length) openChatMenu(event, items);
}

// 拖入图片：与选择文件、粘贴截图同一入口，仍需点“发送图片”；在窗口其他位置松手时拦截，防止 WebView 直接打开文件。
let dragDepth = 0;
const hasFiles = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
const canDrop = () => !!state.current;
window.addEventListener("dragover", (event) => { if (hasFiles(event)) event.preventDefault(); });
window.addEventListener("drop", (event) => { if (hasFiles(event)) event.preventDefault(); });
$("chat-view").addEventListener("dragenter", (event) => {
  if (!hasFiles(event) || !canDrop()) return;
  dragDepth += 1;
  $("chat-view").classList.add("dragging");
});
$("chat-view").addEventListener("dragleave", () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) $("chat-view").classList.remove("dragging");
});
$("chat-view").addEventListener("drop", (event) => {
  dragDepth = 0;
  $("chat-view").classList.remove("dragging");
  if (!hasFiles(event) || !canDrop()) return;
  event.preventDefault();
  const files = [...event.dataTransfer.files];
  setPendingImage(files.find((file) => file.type.startsWith("image/")) || files[0]);
  if (files.length > 1) setMessage("一次只能发送一张，已取第一张图片");
});
// 上传并发送待发图片，成功后清除预览；失败抛出异常由调用方提示。
async function sendPendingImage(chat) {
  const pending = state.pendingImage;
  $("image-send").disabled = true;
  try {
    const params = new URLSearchParams({ account: chat.account_key, cid: chat.cid, customer: chat.customer_uid });
    const response = await fetch(`/api/reply-image?${params}`, {
      method: "POST", body: pending.file, headers: { "X-Token": token, "Content-Type": pending.file.type } });
    let body;
    try { body = await response.json(); } catch { throw new Error(`HTTP ${response.status}`); }
    if (!body.ok) throw new Error(body.error || `HTTP ${response.status}`);
    if (state.pendingImage === pending) clearPendingImage();
  } finally { $("image-send").disabled = false; }
}

$("image-send").addEventListener("click", async () => {
  const chat = state.current;
  if (!chat || !state.pendingImage || replySending) return;
  replySending = true;
  try { await sendPendingImage(chat); } catch (error) { setMessage(error.message, true); }
  finally { replySending = false; }
  await refreshChats();
  refreshTranscript();
});

// ---------- 无需物流发货 ----------
// 订单号自动带出最近识别到的订单，本人修改后不再覆盖；点击两次确认，避免阻塞式对话框。
function resetShipButton() {
  clearTimeout(state.ship.armed);
  state.ship.armed = null;
  $("ship-button").textContent = "无需物流发货";
}

// 手工修改的发货说明按订单保留，切换订单时不沿用上一单的内容。
function renderShipOrder(chat) {
  const ship = state.ship;
  const number = $("ship-order").value.trim();
  const order = ship.orders.find((o) => o.order_id === number);
  const multiple = ship.orders.length > 1;
  $("ship-choice").classList.toggle("hidden", !multiple);
  $("ship-number").classList.toggle("hidden", multiple && !ship.manual);
  $("ship-select").value = ship.manual ? "manual" : order ? number : "";
  const shipment = ship.shipments.find((s) => s.order_id === number);
  const stage = order?.stage || (!number && !ship.orders.length ? chat.order_stage : "");
  $("ctx-stage").replaceChildren(stage ? h("span", { class: stageClass(stage) }, stage) : "");
  const itemId = order?.item_id || (multiple ? "" : chat.item_id);
  const text = ship.drafts.get(number) ?? ship.items[itemId]?.delivery_text ?? "";
  if ($("ship-text").value !== text || ship.lastStage !== stage) resetShipButton();
  ship.lastStage = stage;
  if ($("ship-text").value !== text) $("ship-text").value = text;
  const buyer = ship.role === "buyer";
  const blocked = ["退款中", "已关闭", "已发货", "交易成功"].includes(stage);
  const refunding = !buyer && stage === "退款中" && !!order;
  $("order-refund").classList.toggle("hidden", !refunding);
  $("ship-button").classList.toggle("hidden", buyer || refunding);
  $("ship-text-row").classList.toggle("hidden", buyer || refunding);
  $("ship-button").disabled = buyer || blocked || !number || ["DONE", "QUEUED", "DISPATCHING"].includes(shipment?.state);
  if ($("ship-button").disabled) resetShipButton();
  if (buyer) renderShipStatus(null, "", "你是买家，不用发货");
  else if (blocked && shipment?.state !== "DONE") renderShipStatus(null, "", "该订单" + stage + "，不能发货。");
  else {
    let hint = "";
    if (multiple && !number && !ship.manual) hint = "有多笔订单，请核对闲鱼订单号后选择。";
    else if (stage === "待刀成") hint = "请等刀成并确认闲鱼订单显示待发货后再发货。";
    else if (stage === "待确认") hint = "请等买家确认信息，核对闲鱼订单为待发货后再发货。";
    else if (multiple && !stage) hint = "未能关联订单状态，请在闲鱼确认该单待发货。";
    renderShipStatus(shipment, "", hint);
  }
  renderItemCard(chat);
}

function renderShipStatus(shipment, error = "", hint = "") {
  const box = $("ship-status");
  if (error || !shipment) {
    box.className = error ? "bad" : "muted";
    box.textContent = error || hint;
    return;
  }
  box.className = { DONE: "ok", FAILED: "bad", RISK: "bad", UNKNOWN: "warn" }[shipment.state] || "muted";
  box.textContent = [shipment.source === "auto" ? "自动" : "", label("shipment", shipment.state), shipment.note,
    shipment.error,
    fmtTime(shipment.finished_at || shipment.requested_at)].filter(Boolean).join(" · ");
}

async function refreshShipment(chat) {
  const key = chatKey(chat);
  if (state.ship.chat !== key) {
    resetShipButton();
    state.ship = { chat: key, edited: false, manual: false, armed: null, orders: [], items: {},
                   shipments: [], drafts: new Map() };
    $("ship-order").value = "";
    renderShipOrder(chat);
  }
  const ship = state.ship;
  try {
    const params = new URLSearchParams({ account: chat.account_key, cid: chat.cid });
    const { orders, shipments, items, role, default_order_id: suggested } = await api("/api/orders?" + params);
    if (state.ship !== ship) return;
    Object.assign(ship, { orders, shipments, items, role });
    const signature = JSON.stringify(orders.map((o) => [o.order_id, o.stage]));
    if (ship.signature !== signature) {
      ship.signature = signature;
      $("ship-select").replaceChildren(h("option", { value: "" }, "请选择订单"),
        ...orders.map((o) => h("option", { value: o.order_id }, o.order_id + " · " + (o.stage || "状态未知"))),
        h("option", { value: "manual" }, "手动填写订单号"));
    }
    if (!ship.edited && $("ship-order").value !== suggested) {
      resetShipButton();
      $("ship-order").value = suggested || "";
    }
    renderShipOrder(chat);
  } catch (error) { setMessage(error.message, true); }
}

// 退款只在本人查看时查询。弹窗锁定店铺和订单，不跟随会话轮询切换。
let refundView = null;
function refundStatus(message, level = "muted") {
  $("refund-status").className = level;
  $("refund-status").textContent = message;
}

function openRefunds(account, order = "") {
  if (!account || !accountOf(account)) return;
  refundView = { account, order, busy: false, rows: [] };
  $("refund-shop").textContent = accountName(account);
  $("refund-shop").title = accountName(account);
  $("refund-dialog").showModal();
  loadRefunds();
}

async function loadRefunds() {
  const view = refundView;
  if (!view || view.busy) return;
  view.busy = true;
  $("refund-refresh").disabled = true;
  $("refund-heading").textContent = view.order ? "订单退款" : "店铺退款";
  $("refund-list").replaceChildren();
  refundStatus("正在查询闲鱼退款记录…");
  try {
    const result = await api("/api/refunds", { account: view.account, order_id: view.order });
    if (refundView !== view) return;
    view.rows = result.refunds;
    view.more = result.more;
    renderRefunds(view);
  } catch (error) {
    if (refundView === view) refundStatus(error.message, "bad");
  } finally {
    view.busy = false;
    if (refundView === view) $("refund-refresh").disabled = false;
  }
}

function refundEntry(row) {
  const fields = [["订单号", row.order_id], ["退款单号", row.refund_id], ["申请时间", row.created],
                  ["申请原因", row.reason || "未填写"], ["退款状态", row.status]];
  return h("section", { class: "refund-entry" },
    h("div", { class: "share-head" }, h("strong", { class: "refund-title", title: row.title }, row.title),
      h("strong", { class: "refund-amount" }, "¥" + row.amount)),
    h("dl", { class: "refund-info" }, fields.flatMap(([key, text]) => [h("dt", {}, key), h("dd", {}, text)])));
}

function renderRefunds(view) {
  $("refund-heading").textContent = view.order ? "订单退款" : "店铺退款";
  const messages = [];
  if (!view.rows.length) messages.push(view.order ? "近期记录中未找到该订单的退款，请在闲鱼核对。" : "暂无退款记录。");
  if (view.more) messages.push("仅显示闲鱼退款管理首页的记录，更早的申请请在闲鱼查看。");
  refundStatus(messages.join(" "));
  $("refund-list").replaceChildren(...view.rows.map((row) => {
    const box = refundEntry(row);
    if (row.confirmation) {
      box.append(h("div", { class: "actions" }, h("span", { class: "muted" }, row.hint),
        h("button", { type: "button", class: "btn danger", onclick: () => confirmRefund(view, row) }, "同意退款")));
    } else if (row.eligible) {
      box.append(h("span", { class: "muted" }, "已进入退款流程，请在闲鱼核对结果。"));
    }
    return box;
  }));
}

function confirmRefund(view, row) {
  if (view !== refundView || view.busy) return;
  $("refund-heading").textContent = "确认仅退款";
  refundStatus("");
  const box = refundEntry(row);
  const back = h("button", { type: "button", class: "btn", onclick: () => renderRefunds(view) }, "取消");
  const approve = h("button", { type: "button", class: "btn danger", onclick: () => submitRefund(view, row) },
                    "确认退回 ¥" + row.amount);
  box.append(h("div", { class: "notice" }, "确认后款项将退给买家，无法撤回。如需支付宝核验，请在闲鱼窗口完成。"),
             h("div", { class: "actions" }, back, approve));
  $("refund-list").replaceChildren(box);
  back.focus();
}

async function submitRefund(view, row) {
  if (view !== refundView || view.busy) return;
  view.busy = true;
  view.submitting = true;
  $("refund-close").disabled = $("refund-refresh").disabled = true;
  $("refund-list").replaceChildren(refundEntry(row));
  refundStatus("正在核对最新申请并打开闲鱼确认窗口…");
  try {
    const result = await api("/api/refunds/agree", { account: view.account, order_id: row.order_id,
      refund_id: row.refund_id, amount: row.amount, confirmation: row.confirmation, confirmed: true });
    if (result.state === "DONE") {
      $("refund-heading").textContent = "退款成功";
      $("refund-list").replaceChildren(refundEntry({ ...row, status: "退款成功" }));
      refundStatus("闲鱼已确认退款成功。", "ok");
    } else if (result.state === "VERIFY") {
      $("refund-heading").textContent = "等待核验";
      refundStatus("请在比特浏览器的闲鱼窗口完成支付宝核验和确认，再点「刷新」核对结果。", "notice");
    } else {
      refundStatus("结果待确认，请在闲鱼核对，切勿重复提交。", "bad");
    }
  } catch (error) {
    refundStatus(error.message + " 请先在闲鱼核对结果。", "bad");
  } finally {
    view.busy = view.submitting = false;
    $("refund-close").disabled = $("refund-refresh").disabled = false;
  }
}

$("shop-refunds").addEventListener("click", () => openRefunds(state.account));
$("order-refund").addEventListener("click", () => {
  const number = $("ship-order").value.trim();
  if (state.current && state.ship.chat === chatKey(state.current) && state.ship.role !== "buyer"
      && state.ship.orders.some((o) => o.order_id === number && o.stage === "退款中")) {
    openRefunds(state.current.account_key, number);
  }
});
$("refund-refresh").addEventListener("click", loadRefunds);
$("refund-close").addEventListener("click", () => $("refund-dialog").close());
$("refund-dialog").addEventListener("cancel", (event) => { if (refundView?.submitting) event.preventDefault(); });
$("refund-dialog").addEventListener("close", () => { refundView = null; $("refund-list").replaceChildren(); });

// ---------- 商品 ----------
// 优先显示订单号输入框当前订单的商品；订单未关联商品或订单号为手填时，退回会话当前商品。
function detailItemId(chat) {
  const order = (state.ship.orders || []).find((o) => o.order_id === $("ship-order").value.trim());
  return (order && order.item_id) || chat.item_id || "";
}

function detailItem(chat) {
  const itemId = detailItemId(chat);
  const item = (state.ship.items || {})[itemId] || {};
  return { ...item, item_id: itemId, account_key: chat.account_key,
           title: item.title || (itemId === chat.item_id ? chat.item_title : "") || "" };
}

// 商品主图按本地、同步地址、聊天地址依次尝试。轮询时相同版本不重复请求。
const itemImageKeys = new WeakMap();
async function showItemImage(img, empty, item) {
  const { item_id: id, cache_version: version, sync_pic: synced, pic: chatPic } = item;
  const key = JSON.stringify([id, version, synced, chatPic]);
  if (itemImageKeys.get(img) === key) return;
  itemImageKeys.set(img, key);
  img.classList.add("hidden");
  img.removeAttribute("src");
  empty.classList.remove("hidden");
  empty.textContent = !id ? "会话未关联商品" : (version || synced || chatPic) ? "加载中" : "暂无主图";
  if (!id) return;
  const sources = [...new Set([synced, chatPic].filter(Boolean))];
  if (version) sources.unshift(null);
  for (const source of sources) {
    let local = "";
    try {
      if (!source) {
        const response = await fetch("/api/item-image?item_id=" + encodeURIComponent(id), {
          headers: { "X-Token": token }
        });
        if (!response.ok) continue;
        local = URL.createObjectURL(await response.blob());
      }
      if (itemImageKeys.get(img) !== key) return;
      img.src = local || source;
      await img.decode();
      if (itemImageKeys.get(img) !== key) return;
      if (img.naturalWidth <= 1 || img.naturalHeight <= 1) continue;
      img.classList.remove("hidden");
      empty.classList.add("hidden");
      return;
    } catch {
      // 缓存缺失或在线地址失效，继续尝试下一来源。
      if (itemImageKeys.get(img) !== key) return;
    } finally {
      if (local) URL.revokeObjectURL(local);
    }
  }
  if (itemImageKeys.get(img) === key) empty.textContent = "暂无主图";
}

function showItemDetail(item) {
  showItemImage($("detail-pic"), $("detail-empty"), item);
  $("detail-info").textContent = (item.title || "（无标题）") + " · 商品 ID " + item.item_id;
  state.detailItem = item;
  $("detail-dialog").showModal();
}

function itemThumbnail(note) {
  const img = h("img", { class: "hidden", alt: "商品主图", referrerpolicy: "no-referrer" });
  const empty = h("span");
  const button = h("button", { type: "button", class: "item-thumb", title: "查看商品详情",
                               onclick: () => showItemDetail(note) }, img, empty);
  showItemImage(img, empty, note);
  return button;
}

// 右侧商品卡片和详情弹窗共用同一份商品信息。
function renderItemCard(chat) {
  const item = detailItem(chat);
  const { item_id: itemId, title, price } = item;
  showItemImage($("ctx-pic"), $("ctx-pic-empty"), item);
  $("item-detail-button").disabled = !itemId;
  $("ctx-item-title").textContent = itemId ? (title || "（无标题）") : "";
  $("ctx-item-title").title = itemId && title ? title : "";
  $("ctx-item-price").textContent = itemId && price ? "¥" + price : "";
  $("ctx-item-edit").disabled = !itemId;
}

$("item-detail-button").addEventListener("click", () => {
  if (!state.current) return;
  const item = detailItem(state.current);
  if (item.item_id) showItemDetail(item);
});

$("ctx-item-edit").addEventListener("click", () => {
  if (!state.current) return;
  const item = detailItem(state.current);
  if (item.item_id) editItem(item);
});

$("detail-edit").addEventListener("click", () => {
  $("detail-dialog").close();
  editItem(state.detailItem);
});

$("ship-select").addEventListener("change", (event) => {
  const selected = event.target.value;
  state.ship.manual = selected === "manual";
  state.ship.edited = true;
  resetShipButton();
  $("ship-order").value = state.ship.manual ? "" : selected;
  renderShipOrder(state.current);
  if (state.ship.manual) $("ship-order").focus();
});
$("ship-order").addEventListener("input", () => {
  state.ship.edited = true;
  state.ship.manual = true;
  resetShipButton();
  if (state.current) renderShipOrder(state.current);
});
$("ship-text").addEventListener("input", () => {
  state.ship.drafts.set($("ship-order").value.trim(), $("ship-text").value);
  resetShipButton();
});
$("ship-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const chat = state.current;
  const order = $("ship-order").value.trim();
  if (!chat || $("ship-button").disabled) return;
  if (!/^\d{6,25}$/.test(order)) { renderShipStatus(null, "订单号只能是 6～25 位数字"); return; }
  if (!state.ship.armed) {
    $("ship-button").textContent = `确认发货 ${order}`;
    state.ship.armed = setTimeout(resetShipButton, 4000);
    return;
  }
  resetShipButton();
  try { await api("/api/ship", { account: chat.account_key, cid: chat.cid, order_id: order,
                                 trade_text: $("ship-text").value }); }
  catch (error) { renderShipStatus(null, error.message); return; }
  refreshShipment(chat);
});

// ---------- 规则 ----------
function scopeText(rule) {
  if (rule.scope === "account") return `账号 ${accountName(rule.account_key)}`;
  if (rule.scope === "item") return `商品 ${rule.item_id}${rule.account_key ? `（${accountName(rule.account_key)}）` : ""}`;
  return "全局";
}

function deleteButton(onConfirm, text = "删除") {
  // 两次点击确认，避免弹出阻塞式对话框。
  const button = h("button", { class: "btn sm danger" }, text);
  let armed = null;
  button.addEventListener("click", async () => {
    if (!armed) {
      button.textContent = `确认${text}`;
      armed = setTimeout(() => { armed = null; button.textContent = text; }, 3000);
      return;
    }
    clearTimeout(armed);
    await onConfirm();
  });
  return button;
}

// 关键词回复与默认回复合并为一张表，按类型标签筛选，在页面内分页；每页条数记在本机浏览器。
const PAGE_SIZES = [10, 20, 50];
const RULE_KINDS = [["all", "全部"], ["keyword", "关键词回复"], ["default", "默认回复"]];
const SCOPE_ORDER = { item: 0, account: 1, global: 2 };
const rulePager = { page: 0, size: 10, kind: "all" };
if (PAGE_SIZES.includes(prefs.rulePageSize)) rulePager.size = prefs.rulePageSize;
$("rules-size").value = String(rulePager.size);

function ruleRows() {
  // 关键词规则按创建先后在前，默认回复按生效顺序（商品、账号、全局）在后。
  const defaults = [...state.rules.defaults].sort((a, b) => SCOPE_ORDER[a.scope] - SCOPE_ORDER[b.scope]);
  return [...state.rules.keyword.map((rule) => ({ kind: "keyword", rule })),
          ...defaults.map((rule) => ({ kind: "default", rule }))];
}

function ruleRow({ kind, rule }) {
  const keyword = kind === "keyword";
  const remove = keyword
    ? () => mutate("/api/rules/keyword/delete", { rule_id: rule.rule_id })
    : () => mutate("/api/rules/default/delete", { scope: rule.scope, account_key: rule.account_key, item_id: rule.item_id });
  return h("tr", { class: rule.enabled ? "" : "disabled" },
    h("td", {}, h("span", { class: `chip kind-${kind}` }, keyword ? "关键词回复" : "默认回复")),
    h("td", {}, h("span", { class: "chip line" }, scopeText(rule))),
    h("td", { class: "wrap" }, keyword ? rule.keywords.join("、") : "—"),
    h("td", {}, keyword ? (rule.match_mode === "exact" ? "精确" : "包含") : "—"),
    h("td", { class: "wrap" }, rule.reply || "（命中但不回复）"),
    h("td", {}, keyword ? "—" : (rule.once_per_chat ? "是" : "否")), h("td", {}, rule.enabled ? "启用" : "停用"),
    h("td", { class: "ops" }, h("button", { class: "btn sm", onclick: () => openRule(kind, rule) }, "编辑"),
      deleteButton(remove)));
}

function renderRules() {
  const all = ruleRows();
  $("rule-tabs").replaceChildren(...RULE_KINDS.map(([kind, label]) => {
    const on = rulePager.kind === kind;
    return h("button", { type: "button", role: "tab", class: `stage-tab${on ? " on" : ""}`, "aria-selected": String(on),
                         onclick: () => { rulePager.kind = kind; rulePager.page = 0; renderRules(); } },
      label, h("span", { class: "n" }, kind === "all" ? all.length : all.filter((row) => row.kind === kind).length));
  }));
  const rows = rulePager.kind === "all" ? all : all.filter((row) => row.kind === rulePager.kind);
  const pages = Math.max(1, Math.ceil(rows.length / rulePager.size));
  // 删除后总数变少时，停在仍存在的最后一页。
  rulePager.page = Math.min(rulePager.page, pages - 1);
  const start = rulePager.page * rulePager.size;
  $("rules").replaceChildren(...(rows.length ? rows.slice(start, start + rulePager.size).map(ruleRow)
    : [h("tr", {}, h("td", { colspan: 8, class: "muted" }, "暂无规则，可点“新增规则”"))]));
  $("rules-page").textContent = `第 ${rulePager.page + 1} / ${pages} 页`;
  $("rules-total").textContent = `共 ${rows.length} 条`;
  $("rules-prev").disabled = rulePager.page === 0;
  $("rules-next").disabled = rulePager.page >= pages - 1;
}
$("rules-prev").addEventListener("click", () => { rulePager.page -= 1; renderRules(); });
$("rules-next").addEventListener("click", () => { rulePager.page += 1; renderRules(); });
$("rules-size").addEventListener("change", (event) => {
  rulePager.size = Number(event.target.value);
  rulePager.page = 0;
  savePref("rulePageSize", rulePager.size);
  if (state.rules) renderRules();
});

async function refreshRules() {
  try { state.rules = await api("/api/rules"); renderRules(); } catch (error) { setMessage(error.message, true); }
}

async function mutate(path, payload) {
  try { await api(path, payload); } catch (error) { setMessage(error.message, true); }
  refreshRules();
}

let ruleMode = "keyword";
function syncRuleFields() {
  const form = $("rule-form");
  const scope = form.scope.value;
  ruleMode = form.kind.value;
  $("rule-title").textContent = `${form.kind.disabled ? "编辑" : "新增"}${ruleMode === "keyword" ? "关键词回复" : "默认回复"}`;
  form.querySelectorAll(".scope-account").forEach((el) => el.classList.toggle("hidden", scope === "global"));
  form.querySelectorAll(".scope-item").forEach((el) => el.classList.toggle("hidden", scope !== "item"));
  form.querySelectorAll(".keyword-only").forEach((el) => el.classList.toggle("hidden", ruleMode !== "keyword"));
  form.querySelectorAll(".default-only").forEach((el) => el.classList.toggle("hidden", ruleMode !== "default"));
}

function openRule(mode, rule = null) {
  const form = $("rule-form");
  form.reset();
  $("rule-error").textContent = "";
  // 新增时在弹窗里选类型；编辑时类型固定。
  form.kind.value = mode;
  form.kind.disabled = !!rule;
  form.account_key.replaceChildren(...state.rules.accounts.map((key) => h("option", { value: key }, accountName(key))));
  form.rule_id.value = rule && rule.rule_id ? rule.rule_id : "";
  form.scope.value = rule ? rule.scope : "global";
  form.account_key.value = rule ? rule.account_key : (state.rules.accounts[0] || "");
  form.item_id.value = rule ? rule.item_id : "";
  form.keywords.value = rule && rule.keywords ? rule.keywords.join("、") : "";
  form.match_mode.value = rule && rule.match_mode ? rule.match_mode : "contains";
  form.reply.value = rule ? rule.reply : "";
  form.once_per_chat.checked = rule ? rule.once_per_chat !== false : true;
  form.enabled.checked = rule ? rule.enabled : true;
  // 默认回复以范围为主键，编辑时不允许改范围，避免误建新记录。
  form.scope.disabled = mode === "default" && !!rule;
  form.account_key.disabled = form.item_id.disabled = form.scope.disabled;
  syncRuleFields();
  $("rule-dialog").showModal();
}

$("rule-form").scope.addEventListener("change", syncRuleFields);
$("rule-form").kind.addEventListener("change", syncRuleFields);
$("rule-form").addEventListener("submit", async (event) => {
  const form = $("rule-form");
  if (event.submitter && event.submitter.value === "cancel") return;
  event.preventDefault();
  const scope = form.scope.value;
  const base = { scope, account_key: scope === "global" ? "" : form.account_key.value,
                 item_id: scope === "item" ? form.item_id.value.trim() : "", reply: form.reply.value,
                 enabled: form.enabled.checked };
  try {
    if (ruleMode === "keyword") {
      await api("/api/rules/keyword", { ...base, rule_id: form.rule_id.value, keywords: form.keywords.value,
                                        match_mode: form.match_mode.value });
    } else {
      await api("/api/rules/default", { ...base, once_per_chat: form.once_per_chat.checked });
    }
    $("rule-dialog").close();
    refreshRules();
  } catch (error) { $("rule-error").textContent = error.message; }
});
// 新增时类型默认跟随当前筛选标签。
$("new-rule").addEventListener("click", () => openRule(rulePager.kind === "default" ? "default" : "keyword"));

// ---------- 商品资料 ----------
async function refreshItems() {
  try { state.items = await api("/api/items"); renderItems(); renderSyncAccounts(); }
  catch (error) { setMessage(error.message, true); }
}

// 商品列表在页面内分页；每页条数记在本机浏览器，下次打开沿用。
const itemPager = { page: 0, size: 10 };
if (PAGE_SIZES.includes(prefs.itemPageSize)) itemPager.size = prefs.itemPageSize;
$("items-size").value = String(itemPager.size);

function renderItems() {
  const query = $("items-search").value.trim();
  const notes = query ? state.items.notes.filter((note) => note.item_id.includes(query)) : state.items.notes;
  const pages = Math.max(1, Math.ceil(notes.length / itemPager.size));
  // 删除或重新同步后总数变少时，停在仍存在的最后一页。
  itemPager.page = Math.min(itemPager.page, pages - 1);
  const start = itemPager.page * itemPager.size;
  $("item-notes").replaceChildren(...(notes.length ? notes.slice(start, start + itemPager.size).map((note) => h("tr", {},
    h("td", {}, itemThumbnail(note)), h("td", {}, note.item_id),
    h("td", { class: "wrap" }, note.title || "—", note.auto_ship ? h("span", { class: "chip auto-ship" }, "自动发货") : null),
    h("td", {}, note.price || "—"),
    h("td", { class: "wrap item-notes-cell" }, note.notes || "—"),
    h("td", {}, (note.account_key && accountName(note.account_key)) || "—"), h("td", {}, fmtTime(note.updated_at)),
    h("td", { class: "ops" }, h("button", { class: "btn sm", onclick: () => openItem(note) }, "编辑"),
      deleteButton(async () => {
        try { await api("/api/items/delete", { item_id: note.item_id }); } catch (error) { setMessage(error.message, true); }
        refreshItems();
      }))))
    : [h("tr", {}, h("td", { colspan: 8, class: "muted" },
      query ? "没有匹配的商品，请检查商品 ID" : "暂无商品，可点“同步商品”或“新增商品资料”"))]));
  $("items-count").textContent = `${notes.length} 个`;
  $("items-page").textContent = `第 ${itemPager.page + 1} / ${pages} 页`;
  $("items-total").textContent = `共 ${notes.length} 个商品`;
  $("items-prev").disabled = itemPager.page === 0;
  $("items-next").disabled = itemPager.page >= pages - 1;
}
$("items-search").addEventListener("input", () => {
  itemPager.page = 0;
  if (state.items) renderItems();
});
$("items-prev").addEventListener("click", () => { itemPager.page -= 1; renderItems(); });
$("items-next").addEventListener("click", () => { itemPager.page += 1; renderItems(); });
$("items-size").addEventListener("change", (event) => {
  itemPager.size = Number(event.target.value);
  itemPager.page = 0;
  savePref("itemPageSize", itemPager.size);
  if (state.items) renderItems();
});

function openItem(note = {}) {
  const form = $("item-form");
  form.reset();
  $("item-error").textContent = "";
  // 已有资料以库中记录为准；从会话进入时只预填商品 ID、账号与闲鱼商品标题。
  const existing = note.item_id && state.items ? state.items.notes.find((n) => n.item_id === note.item_id) : null;
  const data = existing || note;
  $("item-title").textContent = existing ? "编辑商品资料" : "新增商品资料";
  form.account_key.replaceChildren(h("option", { value: "" }, "不指定"),
    ...((state.items && state.items.accounts) || []).map((key) => h("option", { value: key }, accountName(key))));
  form.item_id.value = data.item_id || "";
  form.item_id.readOnly = !!existing;
  form.title.value = data.title || "";
  form.price.value = data.price || "";
  form.account_key.value = data.account_key || "";
  form.notes.value = data.notes || "";
  form.delivery_text.value = data.delivery_text || "";
  form.auto_ship.checked = !!data.auto_ship;
  // 闲鱼描述由“同步商品”读取，只读；没有时不显示。
  $("item-desc").value = (existing && existing.description) || "";
  $("item-desc-row").classList.toggle("hidden", !$("item-desc").value);
  $("item-dialog").showModal();
}

async function editItem(note) {
  switchTab("items");
  await refreshItems();
  openItem(note);
}

$("item-form").addEventListener("submit", async (event) => {
  if (event.submitter && event.submitter.value === "cancel") return;
  event.preventDefault();
  const form = $("item-form");
  try {
    await api("/api/items", { item_id: form.item_id.value.trim(), title: form.title.value,
                              price: form.price.value, account_key: form.account_key.value, notes: form.notes.value,
                              delivery_text: form.delivery_text.value, auto_ship: form.auto_ship.checked });
    $("item-dialog").close();
    refreshItems();
  } catch (error) { $("item-error").textContent = error.message; }
});
$("new-item").addEventListener("click", () => openItem());
// 同步商品：页头多选闲鱼账号（即其绑定的比特窗口），点“同步商品”按顺序逐个同步。
// 勾选记在本机浏览器；从未选过（null）时默认全选。
let itemSyncing = false;
let syncSelected = null;
if (Array.isArray(prefs.syncAccounts)) syncSelected = new Set(prefs.syncAccounts);
const syncKeys = () => (state.items && state.items.accounts) || [];
const chosenSyncKeys = () => (syncSelected ? syncKeys().filter((key) => syncSelected.has(key)) : syncKeys());

function chooseSync(keys) {
  syncSelected = new Set(keys);
  savePref("syncAccounts", [...syncSelected]);
  renderSyncAccounts();
}

function renderSyncAccounts() {
  const keys = syncKeys(), chosen = chosenSyncKeys(), menu = $("sync-menu");
  // 状态每 3 秒刷新；名称与勾选未变不重建。
  const signature = JSON.stringify([keys.map(accountName), chosen]);
  if (menu.dataset.signature !== signature) {
    menu.dataset.signature = signature;
    const all = h("input", { type: "checkbox", checked: keys.length > 0 && chosen.length === keys.length,
                             onchange: (event) => chooseSync(event.target.checked ? keys : []) });
    all.indeterminate = chosen.length > 0 && chosen.length < keys.length;
    menu.replaceChildren(...(keys.length ? [h("label", { class: "picker-all" }, all, "全选"),
      ...keys.map((key) => h("label", {}, h("input", { type: "checkbox", checked: chosen.includes(key),
        onchange: (event) => chooseSync(event.target.checked ? [...chosen, key] : chosen.filter((k) => k !== key)) }),
      accountName(key)))] : [h("div", { class: "muted" }, "暂无账号")]));
  }
  $("sync-pick").textContent = chosen.length === 1 ? accountName(chosen[0])
    : chosen.length ? `已选 ${chosen.length} 个账号` : "选择账号";
  $("sync-pick").disabled = itemSyncing || !keys.length;
  $("sync-items").disabled = itemSyncing || !chosen.length;
}

function toggleSyncMenu(open) {
  $("sync-menu").classList.toggle("hidden", !open);
  $("sync-pick").setAttribute("aria-expanded", String(open));
}
$("sync-pick").addEventListener("click", () => toggleSyncMenu($("sync-menu").classList.contains("hidden")));
// 点击下拉外任意位置或按 Esc 收起。
document.addEventListener("click", (event) => { if (!event.target.closest("#sync-picker")) toggleSyncMenu(false); });
document.addEventListener("keydown", (event) => { if (event.key === "Escape") toggleSyncMenu(false); });

// 多个账号逐个同步（每个都要打开一次比特窗口，并发易让比特接口超时）；单个失败不影响其余账号。
$("sync-items").addEventListener("click", async () => {
  const keys = chosenSyncKeys();
  if (!keys.length) return;
  toggleSyncMenu(false);
  itemSyncing = true;
  renderSyncAccounts();
  const failed = [], stopped = [];
  let ok = 0, total = 0, added = 0, updated = 0, described = 0, left = 0;
  let images = 0, imageFailures = 0, missing = 0;
  for (const [index, key] of keys.entries()) {
    $("sync-items").textContent = keys.length > 1 ? `同步中 ${index + 1}/${keys.length}…` : "同步中…";
    try {
      const result = await api("/api/items/sync", { account_key: key });
      ok += 1; total += result.total; added += result.added; updated += result.updated;
      images += result.images_saved;
      imageFailures += result.images_failed;
      missing += result.images_missing;
      described += result.described; left += result.description_left;
      if (result.description_error) stopped.push(`${accountName(key)}（${result.description_error}）`);
    } catch (error) { failed.push(`${accountName(key)}（${error.message.replace(/^同步商品失败：/, "")}）`); }
  }
  itemSyncing = false;
  $("sync-items").textContent = "同步商品";
  setMessage([ok ? `同步完成：成功 ${ok} 个账号，在售 ${total} 个，新增 ${added} 个，更新 ${updated} 个，读取描述 ${described} 个` : "",
              images ? "已缓存主图 " + images + " 张" : "",
              imageFailures ? imageFailures + " 张主图缓存失败，已有缓存不变，下次同步重试" : "",
              missing ? missing + " 个商品未获取到主图地址" : "",
              left ? `还有 ${left} 个商品的描述下次同步再读` : "",
              stopped.length ? stopped.join("；") : "",
              failed.length ? `同步失败：${failed.join("；")}` : ""].filter(Boolean).join("\n"),
             failed.length > 0 || stopped.length > 0 || imageFailures > 0);
  await refreshItems();
});

// ---------- 知识库 ----------
// 待补充列表：点“整理”时由 AI 从没答上的问题和本人回复中整理；答案可改，采纳后写入知识库或商品资料。
// 页面不随 3 秒轮询刷新，避免打断正在填写的答案。
const kbPager = { page: 0, size: 10 };
if (PAGE_SIZES.includes(prefs.kbPageSize)) kbPager.size = prefs.kbPageSize;
$("kb-size").value = String(kbPager.size);

async function refreshKnowledge() {
  if (!state.kb) $("kb-suggestions").replaceChildren(h("tr", {}, h("td", { colspan: 5, class: "muted" }, "读取中…")));
  try { state.kb = await api("/api/knowledge/suggestions"); renderKnowledge(); }
  catch (error) { setMessage(error.message, true); }
}

function kbTarget(s) {
  if (s.target === "knowledge") return "知识库";
  const name = s.item_title || s.item_id;
  return h("span", { class: "kb-item", title: `商品资料：${name}` }, `商品：${name}`);
}

function kbRow(s) {
  // 改过的答案记回数据，其他行采纳或忽略后重绘时不丢。
  const answer = h("textarea", { class: "field kb-answer", rows: 2, maxlength: 500, placeholder: "填写答案后才能采纳",
                                 oninput: (event) => { s.answer = event.target.value; } }, s.answer);
  const adopt = h("button", { class: "btn sm", onclick: async () => {
    adopt.disabled = true;
    try {
      await api("/api/knowledge/adopt", { id: s.id, question: s.question, answer: answer.value });
      setMessage(s.target === "knowledge" ? "已写入知识库" : "已写入商品资料");
      removeSuggestion(s.id);
    } catch (error) { setMessage(error.message, true); adopt.disabled = false; }
  } }, "采纳");
  const ignore = h("button", { class: "btn sm", onclick: async () => {
    try { await api("/api/knowledge/ignore", { id: s.id }); removeSuggestion(s.id); }
    catch (error) { setMessage(error.message, true); }
  } }, "忽略");
  return h("tr", {},
    h("td", { class: "wrap kb-question" }, s.question),
    h("td", { class: "kb-answer-cell" }, answer,
      s.conflict ? h("div", { class: "kb-conflict" }, h("span", { class: "chip manual" }, "与现有内容不一致"), " ", s.conflict) : null),
    h("td", {}, kbTarget(s)),
    h("td", {}, String(s.asked)),
    h("td", { class: "ops" }, adopt, ignore));
}

function removeSuggestion(id) {
  state.kb.suggestions = state.kb.suggestions.filter((s) => s.id !== id);
  renderKnowledge();
}

function renderKnowledge() {
  const list = (state.kb && state.kb.suggestions) || [];
  const pages = Math.max(1, Math.ceil(list.length / kbPager.size));
  kbPager.page = Math.min(kbPager.page, pages - 1);
  const start = kbPager.page * kbPager.size;
  $("kb-suggestions").replaceChildren(...(list.length ? list.slice(start, start + kbPager.size).map(kbRow)
    : [h("tr", {}, h("td", { colspan: 5, class: "muted" }, "暂无待补充内容"))]));
  $("kb-count").textContent = `${list.length} 条`;
  $("kb-page").textContent = `第 ${kbPager.page + 1} / ${pages} 页`;
  $("kb-total").textContent = `共 ${list.length} 条`;
  $("kb-prev").disabled = kbPager.page === 0;
  $("kb-next").disabled = kbPager.page >= pages - 1;
}
$("kb-prev").addEventListener("click", () => { kbPager.page -= 1; renderKnowledge(); });
$("kb-next").addEventListener("click", () => { kbPager.page += 1; renderKnowledge(); });
$("kb-size").addEventListener("change", (event) => {
  kbPager.size = Number(event.target.value);
  kbPager.page = 0;
  savePref("kbPageSize", kbPager.size);
  if (state.kb) renderKnowledge();
});

$("knowledge-organize").addEventListener("click", async () => {
  const button = $("knowledge-organize");
  button.disabled = true;
  button.textContent = "整理中…";
  try {
    const result = await api("/api/knowledge/organize", {});
    setMessage(result.candidates ? `整理完成：新增 ${result.added} 条待补充` : "没有新的聊天记录需要整理");
    await refreshKnowledge();
  } catch (error) { setMessage(error.message, true); }
  button.disabled = false;
  button.textContent = "整理";
});

// ---------- 记录 ----------
async function refreshDecisions() {
  try {
    const { decisions } = await api("/api/decisions?limit=200");
    // 每 3 秒刷新一次；内容未变不重绘，以免打断“确认删除”的第二次点击。
    const signature = JSON.stringify(decisions);
    if (signature === state.lastDecisions) return;
    state.lastDecisions = signature;
    state.decisions = decisions;
    renderDecisions();
  } catch (error) { setMessage(error.message, true); }
}

// 回复记录在页面内分页，做法同商品列表；每页条数单独记在本机浏览器。
const decisionPager = { page: 0, size: 10 };
if (PAGE_SIZES.includes(prefs.decisionPageSize)) decisionPager.size = prefs.decisionPageSize;
$("decisions-size").value = String(decisionPager.size);

function renderDecisions() {
  const decisions = state.decisions || [];
  const pages = Math.max(1, Math.ceil(decisions.length / decisionPager.size));
  // 删除或清空后总数变少时，停在仍存在的最后一页。
  decisionPager.page = Math.min(decisionPager.page, pages - 1);
  const start = decisionPager.page * decisionPager.size;
  $("decisions").replaceChildren(...(decisions.length ? decisions.slice(start, start + decisionPager.size).map((d) => h("tr", {},
    h("td", {}, fmtTime(d.created_at)), h("td", {}, d.account_name), h("td", {}, d.customer_name),
    h("td", { class: "wrap" }, d.text), h("td", {}, decisionText(d.decision, d.detail)),
    h("td", { class: "ops" }, deleteButton(() => hideDecisions("/api/decisions/delete", { inbox_message_id: d.inbox_message_id })))))
    : [h("tr", {}, h("td", { colspan: 6, class: "muted" }, "暂无记录"))]));
  $("decisions-page").textContent = `第 ${decisionPager.page + 1} / ${pages} 页`;
  $("decisions-total").textContent = `共 ${decisions.length} 条`;
  $("decisions-prev").disabled = decisionPager.page === 0;
  $("decisions-next").disabled = decisionPager.page >= pages - 1;
}
$("decisions-prev").addEventListener("click", () => { decisionPager.page -= 1; renderDecisions(); });
$("decisions-next").addEventListener("click", () => { decisionPager.page += 1; renderDecisions(); });
$("decisions-size").addEventListener("change", (event) => {
  decisionPager.size = Number(event.target.value);
  decisionPager.page = 0;
  savePref("decisionPageSize", decisionPager.size);
  renderDecisions();
});

// 删除只从记录页隐藏，会话聊天记录里的决策照常显示。
async function hideDecisions(path, payload) {
  try { await api(path, payload); } catch (error) { setMessage(error.message, true); }
  refreshDecisions();
}
$("clear-decisions").replaceWith(deleteButton(() => hideDecisions("/api/decisions/clear", {}), "清空记录"));

// ---------- 设置 ----------
// 账号分区：按账号开关自动回复与删除账号（原概览页账号卡片）。
// 在页面内分页，做法同商品列表；每页条数单独记在本机浏览器。
const accountPager = { page: 0, size: 10 };
if (PAGE_SIZES.includes(prefs.accountPageSize)) accountPager.size = prefs.accountPageSize;
$("accounts-size").value = String(accountPager.size);

function renderAccountSettings(status) {
  // 删除账号要移走账号目录，只在服务停止时允许。
  const deleteBlocked = status.bridge.alive || status.control.running;
  // 重新连接只对服务正在监控的账号有效。
  const monitored = new Set(status.bridge.alive ? (status.bridge.accounts || []).map((a) => a.key) : []);
  const accounts = [...status.accounts].sort((a, b) => a.account_key.localeCompare(b.account_key, "zh-CN", { numeric: true }));
  const pages = Math.max(1, Math.ceil(accounts.length / accountPager.size));
  // 删除后总数变少时，停在仍存在的最后一页。
  accountPager.page = Math.min(accountPager.page, pages - 1);
  const start = accountPager.page * accountPager.size;
  const shown = accounts.slice(start, start + accountPager.size);
  const signature = JSON.stringify([deleteBlocked, [...monitored], accountPager, accounts.length, shown.map((a) => [a.account_key,
    a.name, a.error, a.auto_reply_enabled, accountState(a, status), a.avatar_url])]);
  // 内容未变不重绘，以免打断开关点击。
  if (signature === state.accountsSig) return;
  state.accountsSig = signature;
  $("accounts-page").textContent = `第 ${accountPager.page + 1} / ${pages} 页`;
  $("accounts-total").textContent = `共 ${accounts.length} 个账号`;
  $("accounts-prev").disabled = accountPager.page === 0;
  $("accounts-next").disabled = accountPager.page >= pages - 1;
  $("accounts").replaceChildren(...(shown.length ? shown.map((account) => {
    const current = accountState(account, status);
    const toggle = h("input", { type: "checkbox", onchange: (event) => {
      switchAutoReply({ account: account.account_key, enabled: event.target.checked });
    } });
    toggle.checked = account.auto_reply_enabled;
    return h("div", { class: "acc-row" }, shopAvatar(account.account_key, account.name, account.avatar_url),
      h("div", {}, h("div", { class: "name" }, account.name),
        h("div", { class: "muted" }, [label("account", current), account.error].filter(Boolean).join(" · "))),
      h("label", { class: "switch" }, toggle, h("span", {}, "自动回复")),
      h("button", { class: "btn sm", disabled: !monitored.has(account.account_key),
                    title: monitored.has(account.account_key) ? "只重启这个账号；登录过期时会打开一次原比特窗口"
                      : status.bridge.alive ? "账号未在监控中" : "服务运行中才能重新连接",
                    onclick: () => reconnectAccount(account) }, "重新连接"),
      h("button", { class: "btn sm danger", disabled: deleteBlocked, title: deleteBlocked ? "请先停止服务再删除账号" : null,
                    onclick: () => openDeleteAccount(account) }, "删除"));
  }) : [h("p", { class: "empty" }, "暂无账号：在“监控窗口”勾选比特窗口并重启服务后自动接入。")]));
}
$("accounts-prev").addEventListener("click", () => { accountPager.page -= 1; if (state.status) renderAccountSettings(state.status); });
$("accounts-next").addEventListener("click", () => { accountPager.page += 1; if (state.status) renderAccountSettings(state.status); });
$("accounts-size").addEventListener("change", (event) => {
  accountPager.size = Number(event.target.value);
  accountPager.page = 0;
  savePref("accountPageSize", accountPager.size);
  if (state.status) renderAccountSettings(state.status);
});

document.querySelectorAll("[data-section]").forEach((button) => button.addEventListener("click", () => {
  const section = button.dataset.section;
  document.querySelectorAll("[data-section]").forEach((b) => b.classList.toggle("on", b === button));
  document.querySelectorAll("[data-panel]").forEach((panel) => panel.classList.toggle("hidden", panel.dataset.panel !== section));
  if (section === "guide") showGuide(null);
  if (section === "ai") refreshLocalClis();
}));

// 使用教程：每个 section 生成一张卡片；index 为 null 时回到卡片列表。
const guideSections = [...document.querySelectorAll("#guide-detail section")];
function showGuide(index) {
  $("guide-cards").classList.toggle("hidden", index !== null);
  $("guide-detail").classList.toggle("hidden", index === null);
  guideSections.forEach((section, i) => section.classList.toggle("hidden", i !== index));
  if (index !== null) $("guide-title").textContent = guideSections[index].querySelector(".group-title").textContent;
}
guideSections.forEach((section, i) => {
  const card = document.createElement("button");
  card.type = "button";
  card.className = "guide-card";
  card.textContent = section.querySelector(".group-title").textContent;
  card.addEventListener("click", () => showGuide(i));
  $("guide-cards").append(card);
});
$("guide-back").addEventListener("click", () => showGuide(null));

// 设置面板底栏左侧（比特地址在本行按钮后）：平时显示 data-hint 提示，保存后显示结果或错误。
function footNote(form, text = "", tone = "") {
  const msg = form.querySelector(".msg");
  msg.className = tone ? `msg ${tone}` : "msg";
  msg.textContent = text || msg.dataset.hint;
}
document.querySelectorAll("form.sp").forEach((form) => footNote(form));

// 比特浏览器、AI 模型、消息同步三个表单共用 /api/settings：接口每次都要求比特地址，
// 保存时用上次读取的值补齐；保存后只回填本页，不覆盖其他页未保存的修改。
const RUNTIME_FORMS = ["bitbrowser-form", "ai-form", "sync-form"];
const RUNTIME_FIELDS = ["bitbrowser_api_url", "sync_concurrency", "history_days", "retention_days"];
const OTHER_MODEL = "__other";
const runtime = { settings: null, clis: null, testing: false };

function renderCliOptions() {
  const select = $("set-ai-provider");
  for (const option of select.querySelectorAll("optgroup[data-cli] option")) {
    const cli = runtime.clis?.find((item) => item.command === option.value);
    option.disabled = !cli?.detected;
    option.textContent = option.dataset.name + (cli ? (cli.detected ? "" : "（未检测到）") : "（待检测）");
  }
  const missing = select.selectedOptions[0]?.disabled;
  $("ai-test").disabled = runtime.testing || missing || select.value === "off";
  $("ai-save").disabled = runtime.testing || missing;
  $("cli-refresh").disabled = runtime.testing || $("cli-list").getAttribute("aria-busy") === "true";
}

function renderSettings(settings, forms = RUNTIME_FORMS) {
  runtime.settings = settings;
  for (const id of forms) {
    const form = $(id);
    for (const name of RUNTIME_FIELDS) if (form.elements[name]) form.elements[name].value = settings[name];
  }
  if (!forms.includes("ai-form")) return;
  const options = (providers) => providers.map((p) => h("option", { value: p.id, "data-name": p.name }, p.name));
  $("set-ai-provider").replaceChildren(
    h("option", { value: "off" }, "不使用 AI"),
    h("optgroup", { label: "API 服务商" }, options(settings.ai_providers.filter((p) => !p.cli))),
    h("optgroup", { label: "本机模型 CLI", "data-cli": true }, options(settings.ai_providers.filter((p) => p.cli))));
  $("set-ai-provider").value = settings.ai_provider;
  renderAiProvider(settings.ai_provider);
}

// 切换服务商只换本页显示，模型名和密钥回到该服务商保存过的值，点保存才生效。
function renderAiProvider(id) {
  const form = $("ai-form"), pick = $("set-ai-model-pick");
  const off = id === "off", custom = id === "custom";
  const p = off ? {} : runtime.settings.ai_providers.find((item) => item.id === id);
  renderCliOptions();
  $("ai-test").classList.toggle("hidden", off);
  $("ai-model-row").classList.toggle("hidden", off);
  $("ai-cli-row").classList.toggle("hidden", !p.cli);
  $("ai-key-row").classList.toggle("hidden", off || !!p.cli);
  form.ai_api_key.disabled = off || !!p.cli;
  form.ai_api_key.value = "";
  form.ai_model.placeholder = p.cli ? "留空使用 CLI 默认模型" : "模型名";
  $("ai-url-row").classList.toggle("hidden", !custom);
  form.ai_base_url.disabled = !custom;
  form.ai_base_url.value = p.base_url || "";
  if (off) {
    form.ai_model.value = "";
    return;
  }
  if (p.cli) {
    $("ai-cli-login").textContent = `使用 ${p.name} 的登录状态，无需填写 API 密钥。`;
    pick.classList.add("hidden");
    form.ai_model.value = p.model;
    renderAiModel();
    return;
  }
  const model = p.model || p.models[0] || "";
  pick.replaceChildren(...p.models.map((m) => h("option", { value: m }, m)), h("option", { value: OTHER_MODEL }, "其他模型"));
  pick.value = p.models.includes(model) ? model : OTHER_MODEL;
  pick.classList.toggle("hidden", custom);
  form.ai_model.value = model;
  renderAiModel();
  form.ai_api_key.placeholder = p.key_set ? "留空表示不修改" : "";
  $("settings-key-current").textContent = p.key_set ? `当前：${p.key_masked}` : "当前未设置";
}

function renderAiModel() {
  const pick = $("set-ai-model-pick"), input = $("ai-form").ai_model;
  const typed = pick.classList.contains("hidden") || pick.value === OTHER_MODEL;
  input.classList.toggle("hidden", !typed);
  if (!typed) input.value = pick.value;
}

$("set-ai-provider").addEventListener("change", (event) => {
  renderAiProvider(event.target.value);
  footNote($("ai-form"));
});
$("set-ai-model-pick").addEventListener("change", () => {
  renderAiModel();
  if (!$("ai-form").ai_model.classList.contains("hidden")) $("ai-form").ai_model.focus();
});

// 重新检测只更新本机命令列表，保留表单里尚未保存的模型和密钥。
async function refreshLocalClis() {
  const button = $("cli-refresh"), list = $("cli-list");
  if (button.disabled) return;
  button.disabled = true;
  list.setAttribute("aria-busy", "true");
  list.textContent = "正在检测…";
  try {
    const { clis } = await api("/api/settings/local-clis");
    runtime.clis = clis;
    list.replaceChildren(...clis.map(({ name, command, detected }) =>
      h("div", { class: "inline" }, name, h("code", { class: "muted" }, command),
        h("span", { class: detected ? "state ok" : "state idle" }, detected ? "已检测到" : "未检测到"))));
  } catch {
    runtime.clis = null;
    list.replaceChildren(h("span", { class: "bad" }, "检测失败，请重新检测。"));
  } finally {
    list.setAttribute("aria-busy", "false");
    renderCliOptions();
  }
}
$("cli-refresh").addEventListener("click", refreshLocalClis);

async function refreshSettings() {
  if (!$("ai-form").classList.contains("hidden")) refreshLocalClis();
  try { renderSettings((await api("/api/settings")).settings); }
  catch (error) { RUNTIME_FORMS.forEach((id) => footNote($(id), error.message, "bad")); }
  refreshWindows();
  refreshFeishu();
}

// 勾选状态保存在集合中，与当前页面的复选框无关，翻页、切换分组都不丢失。
// 每页条数记在本机浏览器，与商品列表、回复记录分开记。
const win = { all: [], selected: new Set(), saved: new Set(), filters: [], filter: "全部分组", page: 0, size: 10, pageIds: [] };
if (PAGE_SIZES.includes(prefs.windowPageSize)) win.size = prefs.windowPageSize;
$("windows-size").value = String(win.size);

function sameSet(a, b) {
  return a.size === b.size && [...a].every((id) => b.has(id));
}

function windowFilters() {
  const groups = [...new Set(win.all.map((w) => w.group).filter(Boolean))].sort((a, b) => a.localeCompare(b, "zh-CN"));
  const filters = [{ label: "全部分组", test: () => true }, ...groups.map((g) => ({ label: g, test: (w) => w.group === g }))];
  if (win.all.some((w) => !w.group)) filters.push({ label: "无分组", test: (w) => !w.group });
  return filters;
}

function renderWindowPage() {
  const current = win.filters.find((f) => f.label === win.filter) || win.filters[0];
  const shown = current ? win.all.filter(current.test) : [];
  const pages = Math.max(1, Math.ceil(shown.length / win.size));
  win.page = Math.min(Math.max(win.page, 0), pages - 1);
  const list = $("windows-list");
  list.replaceChildren();
  if (!win.all.length && !$("windows-error").textContent) list.append(windowNote("比特浏览器中没有窗口。"));
  const rows = shown.slice(win.page * win.size, (win.page + 1) * win.size);
  win.pageIds = rows.map((w) => w.id);
  for (const w of rows) {
    const toggle = (event) => {
      if (event.target.checked) win.selected.add(w.id); else win.selected.delete(w.id);
      renderWindowCount();
    };
    list.append(h("tr", {},
      h("td", {}, h("input", { type: "checkbox", value: w.id, checked: win.selected.has(w.id), onchange: toggle,
                               "aria-label": `选择 ${w.name || "未命名窗口"}` })),
      h("td", {}, w.seq !== null ? w.seq : "—"),
      h("td", {}, w.name || "（未命名）"),
      h("td", {}, w.group || "无分组"),
      h("td", {}, w.account ? h("span", { class: "state ok" }, "已绑定")
                            : h("span", { class: "state idle" }, "未绑定"))));
  }
  $("windows-page").textContent = `第 ${win.page + 1} / ${pages} 页`;
  $("windows-total").textContent = `共 ${shown.length} 个窗口`;
  $("windows-prev").disabled = win.page === 0;
  $("windows-next").disabled = win.page >= pages - 1;
  renderWindowCount();
}

function renderWindowCount() {
  const dirty = !sameSet(win.selected, win.saved);
  $("windows-count").textContent = `已勾选 ${win.selected.size} 个` + (dirty ? " · 有未保存的勾选" : "");
  // 表头全选框只管当前页：本页全部勾选才显示选中，部分勾选不显示半选。
  const all = $("windows-all");
  all.disabled = !win.pageIds.length;
  all.checked = win.pageIds.length > 0 && win.pageIds.every((id) => win.selected.has(id));
}

// 读取中、读取失败、没有窗口等提示占满表格一行。
function windowNote(text) {
  return h("tr", {}, h("td", { colspan: 5, class: "muted" }, text));
}

function renderWindows(body) {
  const notes = [];
  // 后端已按超时、限流、连接失败等给出原因和处理建议，原样显示。
  if (body.error) notes.push(body.error);
  $("windows-error").textContent = notes.join(" ");
  // 读取失败且没有缓存时列表为空，禁止保存以免误清空已有勾选；刷新失败但有缓存时仍按缓存保存。
  $("windows-save").disabled = Boolean(body.error) && !body.profiles.length;
  win.all = body.profiles;
  // 已删除的窗口无法保存，只统计列表中仍存在的勾选。
  const existing = new Set(win.all.map((w) => w.id));
  win.saved = new Set(body.selected.filter((id) => existing.has(id)));
  win.selected = new Set(win.saved);
  win.filters = windowFilters();
  if (!win.filters.some((f) => f.label === win.filter)) { win.filter = "全部分组"; win.page = 0; }
  $("windows-group").replaceChildren(...win.filters.map((f) => h("option", { value: f.label }, f.label)));
  $("windows-group").value = win.filter;
  renderWindowPage();
}

let windowsLoad = 0;
// 比特列表接口常要十几秒：切到设置页默认显示缓存，点“刷新列表”（refresh）才访问比特。
async function refreshWindows(refresh = false) {
  // 读取期间再次刷新时，只采用最后一次的结果。
  const run = ++windowsLoad;
  const path = `/api/bitbrowser/profiles${refresh ? "?refresh=1" : ""}`;
  $("windows-error").textContent = "";
  if (refresh || !win.all.length) {
    $("windows-list").replaceChildren(windowNote("正在读取比特窗口…"));
    $("windows-all").disabled = true;
  }
  try {
    let body = await api(path);
    if (body.error && run === windowsLoad) {
      // 比特一时忙（超时、限流）通常过一会儿就恢复：自动再试一次，仍失败才显示原因。
      $("windows-list").replaceChildren(windowNote("比特暂未响应，2 秒后自动重试…"));
      await new Promise((resolve) => { setTimeout(resolve, 2000); });
      if (run !== windowsLoad) return;
      body = await api(path);
    }
    if (run === windowsLoad) renderWindows(body);
  } catch (error) {
    if (run !== windowsLoad) return;
    $("windows-list").replaceChildren();
    $("windows-all").disabled = true;
    $("windows-error").textContent = error.message;
    $("windows-save").disabled = true;
  }
}

$("windows-refresh").addEventListener("click", () => refreshWindows(true));
$("windows-all").addEventListener("change", (event) => {
  for (const id of win.pageIds) {
    if (event.target.checked) win.selected.add(id); else win.selected.delete(id);
  }
  renderWindowPage();
});
$("windows-group").addEventListener("change", (event) => {
  win.filter = event.target.value;
  win.page = 0;
  renderWindowPage();
});
$("windows-prev").addEventListener("click", () => { win.page -= 1; renderWindowPage(); });
$("windows-next").addEventListener("click", () => { win.page += 1; renderWindowPage(); });
$("windows-size").addEventListener("change", (event) => {
  win.size = Number(event.target.value);
  win.page = 0;
  savePref("windowPageSize", win.size);
  renderWindowPage();
});
$("windows-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("windows-error").textContent = "";
  const ids = [...win.selected];
  try {
    renderWindows(await api("/api/bitbrowser/selection", { profile_ids: ids }));
    $("windows-restart").classList.remove("hidden");
  } catch (error) { $("windows-error").textContent = error.message; }
});

const RUNTIME_BODY = {
  "bitbrowser-form": (form) => ({ bitbrowser_api_url: form.bitbrowser_api_url.value }),
  "ai-form": (form) => ({ ai_provider: form.ai_provider.value, ai_base_url: form.ai_base_url.value,
                          ai_api_key: form.ai_api_key.value, ai_model: form.ai_model.value }),
  "sync-form": (form) => ({ sync_concurrency: Number(form.sync_concurrency.value), history_days: Number(form.history_days.value),
                            retention_days: Number(form.retention_days.value) }),
};
RUNTIME_FORMS.forEach((id) => $(id).addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target, before = runtime.settings;
  if (!before) return footNote(form, "设置尚未读取成功，请稍后再试", "bad");
  try {
    const { settings } = await api("/api/settings", { bitbrowser_api_url: before.bitbrowser_api_url,
                                                      ...RUNTIME_BODY[id](form) });
    renderSettings(settings, [id]);
    // 比特地址改动后本页窗口列表立即按新地址读取，运行中的服务仍用旧地址，需重启；
    // AI 设置由服务自动跟上 .env，立即生效；同步天数与保留天数立即生效，只有同步并发数改动时才需要重启。
    const address = id === "bitbrowser-form" && settings.bitbrowser_api_url !== before.bitbrowser_api_url;
    const concurrency = id === "sync-form" && settings.sync_concurrency !== before.sync_concurrency;
    footNote(form, address ? "已保存，重启服务后生效"
      : concurrency ? "已保存；同步并发数重启服务后生效" : "已保存", "ok");
    if (address) {
      $("windows-restart").classList.remove("hidden");
      refreshWindows(true);
    }
    if (concurrency) form.querySelector("[data-bridge]").classList.remove("hidden");
    refreshStatus();
  } catch (error) { footNote(form, error.message, "bad"); }
}));
$("bitbrowser-test").addEventListener("click", async () => {
  const form = $("bitbrowser-form"), button = $("bitbrowser-test");
  button.disabled = true;
  footNote(form, "正在测试…");
  try {
    const body = await api("/api/settings/test-bitbrowser", { bitbrowser_api_url: form.bitbrowser_api_url.value });
    footNote(form, body.message, body.reachable ? "ok" : "bad");
  } catch (error) { footNote(form, error.message, "bad"); }
  button.disabled = false;
});
$("ai-test").addEventListener("click", async () => {
  const form = $("ai-form");
  if (!form.reportValidity()) return;
  const payload = RUNTIME_BODY["ai-form"](form);
  runtime.testing = true;
  renderCliOptions();
  form.ai_provider.disabled = true;
  form.ai_model.readOnly = true;
  $("set-ai-model-pick").disabled = true;
  footNote(form, "正在测试…");
  try {
    const body = await api("/api/settings/test-ai", payload);
    footNote(form, body.message, body.reachable ? "ok" : "bad");
  } catch (error) { footNote(form, error.message, "bad"); }
  finally {
    runtime.testing = false;
    form.ai_provider.disabled = false;
    form.ai_model.readOnly = false;
    $("set-ai-model-pick").disabled = false;
    renderCliOptions();
  }
});
$("knowledge-open").addEventListener("click", async () => {
  try {
    await api("/api/knowledge/open", {});
  } catch (error) {
    setMessage(error.message, true);
  }
});
$("knowledge-import").addEventListener("click", () => $("knowledge-file").click());
$("knowledge-file").addEventListener("change", async (event) => {
  const file = event.target.files[0];
  event.target.value = "";
  if (!file) return;
  const button = $("knowledge-import");
  button.disabled = true;
  try {
    const response = await fetch(`/api/knowledge/import?${new URLSearchParams({ name: file.name })}`, {
      method: "POST", body: file, headers: { "X-Token": token, "Content-Type": "application/octet-stream" } });
    let body;
    try { body = await response.json(); } catch { throw new Error(`HTTP ${response.status}`); }
    if (!body.ok) throw new Error(body.error || `HTTP ${response.status}`);
    setMessage(`已导入 ${body.sections} 段`);
  } catch (error) {
    setMessage(`导入失败：${error.message}`, true);
  }
  button.disabled = false;
});

$("settings-key-toggle").addEventListener("click", (event) => {
  const input = $("ai-form").ai_api_key, show = input.type === "password";
  input.type = show ? "text" : "password";
  event.target.textContent = show ? "隐藏" : "显示";
});

// ---------- 飞书推送：扫码创建 → 自动绑定 → 启用 ----------
const BINDING_LABELS = { none: ["未绑定", "warn"], ok: ["已绑定", "ok"], mismatch: ["需重新绑定", "bad"] };
const feishu = { settings: null, bind: { state: "idle" }, register: { state: "idle" }, bindTimer: null, registerTimer: null };
const FEISHU_STEPS = ["feishu-step-cred", "feishu-step-bind", "feishu-step-enable"];

function renderFeishu(settings) {
  if (feishu.settings && feishu.settings.app_id !== settings.app_id) resetProducts();
  feishu.settings = settings;
  $("feishu-form").enabled.checked = settings.enabled;
  $("feishu-app").textContent = settings.app_id ? `当前机器人：${settings.app_id}` : "";
  $("feishu-register-start").textContent = settings.app_id ? "重新扫码" : "扫码创建";
  const [text, tone] = BINDING_LABELS[settings.binding] || BINDING_LABELS.none;
  $("feishu-binding").textContent = text;
  $("feishu-binding").className = `state ${tone}`;
  renderBind(feishu.bind);
  renderFeishuSteps();
}

// 三步按已保存的状态标记：完成打对勾，第一个未完成的为当前步。
function renderFeishuSteps() {
  const settings = feishu.settings;
  const done = [Boolean(settings.app_id && settings.app_secret_set), settings.binding === "ok", settings.enabled];
  const current = done.indexOf(false);
  FEISHU_STEPS.forEach((id, index) => {
    const step = $(id);
    step.classList.toggle("done", done[index]);
    step.classList.toggle("current", index === current);
    step.querySelector(".num").textContent = done[index] ? "✓" : String(index + 1);
  });
  // 未绑定时不能开启（后端同样拒绝）；已开启的仍可关闭。
  const enable = $("feishu-form").enabled, locked = settings.binding !== "ok" && !enable.checked;
  enable.disabled = locked;
  $("feishu-step-enable").classList.toggle("locked", locked);
}

// 扫码创建后后端自动开始绑定：机器人私聊本人，本人回复任意内容即完成。
function renderBind(bind) {
  const previous = feishu.bind.state, settings = feishu.settings;
  feishu.bind = bind;
  if (!settings) return;
  const waiting = bind.state === "waiting", bound = settings.binding === "ok";
  const textEl = $("feishu-bind-text");
  textEl.className = bind.state === "error" ? "bad" : "muted";
  if (waiting) {
    textEl.textContent = bind.prompted === null ? "正在连接飞书…"
      : bind.prompted ? "机器人已私聊你，请在飞书里回复任意内容" : "请在飞书里给机器人发任意消息";
  } else if (bind.state === "error") {
    textEl.textContent = bind.error;
  } else if (bound) {
    textEl.textContent = "";
  } else {
    textEl.textContent = settings.owner ? "" : settings.app_id ? "请重新扫码创建" : "扫码创建后自动绑定";
  }
  $("feishu-bind-start").classList.toggle("hidden", waiting || bound || !settings.owner);
  $("feishu-bind-cancel").classList.toggle("hidden", !waiting);
  // 已绑定且没有进行中的操作时不显示空框。
  $("feishu-bind-box").classList.toggle("hidden", !textEl.textContent && !waiting && (bound || !settings.owner));
  if (bind.state === "done" && previous === "waiting") {
    footNote($("feishu-form"), "绑定成功，可以开启飞书推送并保存", "ok");
    refreshFeishu();
  }
  clearTimeout(feishu.bindTimer);
  if (waiting) feishu.bindTimer = setTimeout(pollBind, 1500);
}

async function pollBind() {
  try { renderBind((await api("/api/feishu/bind")).bind); }
  catch (error) { footNote($("feishu-form"), error.message, "bad"); }
}

function renderRegister(next) {
  const form = $("feishu-form"), previous = feishu.register.state;
  feishu.register = next;
  const active = next.state === "starting" || next.state === "waiting";
  $("feishu-register").classList.toggle("hidden", !active);
  $("feishu-register-start").classList.toggle("hidden", active);
  $("feishu-register-qr").innerHTML = next.qr || "";
  $("feishu-register-text").textContent = next.state === "waiting"
    ? `用飞书 App 扫码，按页面提示创建（剩余 ${Math.max(1, Math.ceil(next.remaining / 60))} 分钟）` : "正在获取二维码…";
  if (active && previous !== next.state) footNote(form);
  if (next.state === "error" && previous !== "error") footNote(form, next.error, "bad");
  if (next.state === "done" && (previous === "starting" || previous === "waiting")) {
    footNote(form, "机器人已创建", "ok");
    refreshFeishu();
  }
  clearTimeout(feishu.registerTimer);
  if (active) feishu.registerTimer = setTimeout(pollRegister, 2000);
}

async function pollRegister() {
  try { renderRegister((await api("/api/feishu/register")).register); }
  catch (error) { footNote($("feishu-form"), error.message, "bad"); }
}

async function refreshFeishu() {
  try {
    const [{ settings }, { bind }, { register: scan }] = await Promise.all([
      api("/api/settings/feishu"), api("/api/feishu/bind"), api("/api/feishu/register")]);
    renderFeishu(settings);
    renderBind(bind);
    renderRegister(scan);
    refreshProducts();
  } catch (error) { footNote($("feishu-form"), error.message, "bad"); }
}

// 扫码与绑定按钮：执行后按返回结果刷新对应状态。
async function feishuAction(path, button) {
  footNote($("feishu-form"));
  button.disabled = true;
  try {
    const body = await api(path, {});
    if (body.register) renderRegister(body.register);
    if (body.bind) renderBind(body.bind);
  } catch (error) { footNote($("feishu-form"), error.message, "bad"); }
  button.disabled = false;
}
$("feishu-register-start").addEventListener("click", (event) => feishuAction("/api/feishu/register/start", event.target));
$("feishu-register-cancel").addEventListener("click", (event) => feishuAction("/api/feishu/register/cancel", event.target));
$("feishu-bind-start").addEventListener("click", (event) => feishuAction("/api/feishu/bind/start", event.target));
$("feishu-bind-cancel").addEventListener("click", (event) => feishuAction("/api/feishu/bind/cancel", event.target));

$("feishu-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.target;
  try {
    const { settings, auto_reply_disabled: autoOff } = await api("/api/settings/feishu", { enabled: form.enabled.checked });
    renderFeishu(settings);
    footNote(form, autoOff ? "已保存，已关闭全部账号自动回复；飞书在重启服务后生效" : "已保存，重启服务后生效", "ok");
    form.querySelector("[data-bridge]").classList.remove("hidden");
    refreshStatus();
  } catch (error) { footNote(form, error.message, "bad"); }
});

// 飞书建表与待发布列表分开。店铺选择和预演都不改变当前会话。
const products = {
  info: {}, timer: null, request: 0, keys: [], windows: {}, rows: [], plan: null, page: 0,
  reading: false, error: "", generation: 0, settingsVersion: 0, debounce: null,
};

function renderProductTable() {
  const info = products.info;
  const labels = {
    unconfigured: ["未连接飞书", "idle"], idle: ["待建表", "warn"], running: ["正在准备", "warn"],
    ready: ["已建表", "ok"], error: ["需检查", "bad"],
  };
  const [text, tone] = labels[info.state] || ["正在检查", "idle"];
  $("products-state").className = "state " + tone;
  $("products-state").textContent = text;
  $("products-error").textContent = info.error || "";
  $("products-ensure").textContent = info.state === "idle" ? "新建数据表" : "检查并补齐";
  $("products-ensure").disabled = !info.state || ["running", "unconfigured"].includes(info.state);
  $("products-open").disabled = !info.openable;
}

async function refreshProducts(ensure = false) {
  const id = ++products.request;
  clearTimeout(products.timer);
  if (ensure) {
    resetProducts();
    products.info = { state: "running" };
    renderProductTable();
  }
  try {
    const result = await (ensure ? api("/api/feishu/products/ensure", {}) : api("/api/feishu/products"));
    if (id !== products.request) return;
    products.info = result.products;
    if (products.info.state === "running") products.timer = setTimeout(refreshProducts, 1200);
  } catch (error) {
    if (id !== products.request) return;
    products.info = { state: "error", error: error.message };
  }
  renderProductTable();
}
$("products-ensure").onclick = () => refreshProducts(true);
$("products-open").onclick = async () => {
  try { await api("/api/feishu/products/open", {}); }
  catch (error) { $("products-error").textContent = error.message; }
};

function productRow(list, { fields: f, issues }, task) {
  const title = f.商品名称 || f.宝贝描述 || "未填写商品名称";
  const toggle = h("button", { type: "button", "aria-expanded": "false", title }, title);
  const detail = h("div", { class: "product-detail" });
  if (issues.length) detail.append(h("span", { class: "product-issues" }, issues.join("，")));
  for (const [label, value] of Object.entries(f)) {
    const display = Array.isArray(value) ? value.join("、") : typeof value === "boolean" ? (value ? "是" : "否") : value;
    if (!display && ["宝贝视频", "原价", "邮费", "运费模板"].includes(label)) continue;
    detail.append(h("span", { class: "muted" }, label), h("span", {}, display || (label === "服务" ? "未指定" : "—")));
  }
  const extra = h("tr", { class: "hidden" }, h("td", { colspan: 7, class: "product-extra" }, detail));
  const cell = value => h("td", { title: value }, value || "—");
  const status = task ? "第 " + task.position + " 件" : issues.length ? "待检查" : "待发布";
  const row = h("tr", { class: "product-row", onclick: () => {
    toggle.setAttribute("aria-expanded", String(!extra.classList.toggle("hidden")));
  } }, cell(f.比特窗口序号), h("td", {}, toggle),
    cell(task ? "第 " + task.batch + " 批" : f.分类), cell(task ? "+" + task.offset + " 秒" : f.规格),
    cell(f.价格 ? "¥" + f.价格 : ""), cell(f.库存),
    h("td", {}, h("span", { class: "state " + (issues.length ? "warn" : "ok") }, status)));
  list.append(row, extra);
}

function renderProducts() {
  const { keys, windows, reading, rows, plan, error } = products;
  const list = $("products-list");
  list.replaceChildren();
  const shops = keys.map(key => accountName(key) + (windows[key] ? " · 窗口 " + windows[key] : ""));
  $("publish-shop").title = shops.join("、");
  $("publish-shop").textContent = shops.length > 1 ? "已选 " + shops.length + " 家店铺" : shops[0] || "请在左侧选择店铺";
  $("products-read").disabled = reading || !keys.length;
  $("products-read").textContent = reading ? "读取中…" : "刷新";
  $("products-plan").disabled = reading || !keys.length || !!error || (!plan && !rows.length);
  $("products-plan").textContent = plan ? "返回待发布" : "预演队列";
  $("products-title").textContent = plan ? "队列预演" : "待发布";
  $("products-category").textContent = plan ? "并发批次" : "类目";
  $("products-spec").textContent = plan ? "批内间隔累计" : "规格";
  $("products-status").textContent = plan ? "店内顺序" : "状态";
  $("products-pager").classList.add("hidden");
  const warnings = rows.filter(row => row.issues.length).length;
  const count = plan ? plan.length : rows.length;
  const summary = plan ? `${plan.at(-1)?.batch || 0} 批 · ${count} 件` + (warnings ? ` · 跳过 ${warnings} 件待检查` : "")
    : "共 " + count + " 件" + (warnings ? " · " + warnings + " 件待检查" : "");
  $("products-count").textContent = reading || error || !keys.length ? "" : summary;
  if (!count) {
    const message = error || (reading ? "正在从飞书读取商品…" : !keys.length ? "点击左侧店铺查看商品，勾选可多选。"
      : plan && rows.length ? "没有通过检查的商品，请返回待发布列表展开查看原因。" : "没有待发布的商品");
    const cell = h("td", { colspan: 7, class: "product-empty" }, h("span", { class: error ? "error" : "" }, message));
    if (error) {
      const windowsError = /比特|监控窗口/.test(error);
      cell.append(h("button", { type: "button", class: "btn sm", onclick: () => {
        switchTab("settings");
        document.querySelector(windowsError ? '[data-section="windows"]' : '[data-section="feishu"]').click();
        refreshSettings();
      } }, windowsError ? "监控窗口" : "飞书推送"));
    }
    list.append(h("tr", {}, cell));
    return;
  }
  const size = Number($("products-size").value), pages = Math.ceil(count / size);
  products.page = Math.max(0, Math.min(products.page, pages - 1));
  for (let i = products.page * size; i < Math.min(count, (products.page + 1) * size); i++) {
    const task = plan?.[i];
    productRow(list, rows[task?.index ?? i], task);
  }
  $("products-pager").classList.remove("hidden");
  $("products-page").textContent = `第 ${products.page + 1} / ${pages} 页`;
  $("products-total").textContent = `共 ${count} 件`;
  $("products-prev").disabled = !products.page;
  $("products-next").disabled = products.page >= pages - 1;
}

function resetProducts(reading = false) {
  clearTimeout(products.debounce);
  products.generation++;
  Object.assign(products, { reading, rows: [], windows: {}, error: "", plan: null, page: 0 });
  renderProducts();
}

function selectProductAccounts(keys) {
  products.keys = keys;
  resetProducts(state.tab === "products" && !!keys.length);
  if (state.tab !== "products") return;
  renderRail(state.status);
  if (!keys.length) return;
  // 连续勾选时合并读取，旧请求即使晚到也不能替换新店铺的商品。
  products.debounce = setTimeout(() => readProducts(), 220);
}

async function readProducts(settings) {
  resetProducts(!!products.keys.length);
  if (!products.keys.length) return;
  const generation = products.generation;
  const version = products.settingsVersion;
  try {
    const result = await api("/api/feishu/products/preview", { account_keys: products.keys, settings });
    if (generation !== products.generation) return;
    products.rows = result.rows;
    products.windows = result.windows;
    if (version === products.settingsVersion) products.plan = result.plan || null;
  } catch (error) {
    if (generation !== products.generation) return;
    products.error = error.message;
  }
  products.reading = false;
  renderProducts();
  if (state.status) renderRail(state.status);
}

function publishSettings() {
  const settings = { headless: $("publish-headless").checked };
  for (const key of ["quantity", "interval", "parallel"]) {
    const input = $("publish-" + key);
    if (!input.reportValidity()) return null;
    settings[key] = input.valueAsNumber;
  }
  return settings;
}

function showPendingProducts() {
  products.plan = null;
  products.page = 0;
  renderProducts();
}

for (const key of ["quantity", "interval", "parallel", "headless"]) {
  const input = $("publish-" + key);
  if (key !== "headless") input.max = String(Number.MAX_SAFE_INTEGER);
  if (prefs.publishSettings) input[key === "headless" ? "checked" : "value"] = prefs.publishSettings[key];
  input.onchange = () => {
    const settings = publishSettings();
    if (settings) savePref("publishSettings", settings);
    products.settingsVersion++;
    if (products.plan) showPendingProducts();
  };
}
$("products-plan").onclick = () => {
  if (products.plan) return showPendingProducts();
  const settings = publishSettings();
  if (settings) readProducts(settings);
};
$("publish-chat").onclick = () => { switchTab("chats"); refreshTab(); };
$("products-read").onclick = () => readProducts(products.plan ? publishSettings() : undefined);
if (PAGE_SIZES.includes(prefs.productPageSize)) $("products-size").value = String(prefs.productPageSize);
$("products-size").onchange = () => {
  savePref("productPageSize", Number($("products-size").value));
  products.page = 0;
  renderProducts();
};
$("products-prev").onclick = () => { products.page--; renderProducts(); };
$("products-next").onclick = () => { products.page++; renderProducts(); };

// ---------- 运行状态弹层与导航 ----------
document.querySelectorAll("[data-bridge]").forEach((button) => button.addEventListener("click", async () => {
  try {
    setMessage("");
    state.lastResult = "";
    await api("/api/bridge", { operation: button.dataset.bridge });
  } catch (error) { setMessage(error.message, true); }
  refreshStatus();
}));
$("global-switch").addEventListener("change", (event) => switchAutoReply({ enabled: event.target.checked }));

function toggleBridgePop(open) {
  $("bridge-pop").classList.toggle("hidden", !open);
  $("bridge-nav").classList.toggle("on", open);
}
$("bridge-nav").addEventListener("click", () => toggleBridgePop($("bridge-pop").classList.contains("hidden")));
$("bridge-pop-close").addEventListener("click", () => toggleBridgePop(false));
// 点击弹层外任意位置收起。
document.addEventListener("click", (event) => {
  if ($("bridge-pop").classList.contains("hidden")) return;
  if (!event.target.closest("#bridge-pop, #bridge-nav")) toggleBridgePop(false);
});

function switchTab(name) {
  closeChatZoom();
  if (name === "products" && state.tab === "chats") products.keys = state.account ? [state.account] : [];
  state.tab = name;
  document.querySelectorAll(".nav[data-tab]").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
  document.querySelectorAll(".tab").forEach((tab) => tab.classList.toggle("active", tab.id === `tab-${name}`));
  // 会话和商品预览各自保留当前店铺。
  if (state.status) renderRail(state.status);
}

document.querySelectorAll(".nav[data-tab]").forEach((button) => button.addEventListener("click", () => {
  switchTab(button.dataset.tab);
  refreshTab();
}));

function refreshTab() {
  if (state.tab === "chats") return Promise.all([refreshChats(), refreshTranscript()]);
  if (state.tab === "rules") return refreshRules();
  if (state.tab === "items") return refreshItems();
  if (state.tab === "products") return readProducts();
  if (state.tab === "knowledge") return refreshKnowledge();
  if (state.tab === "decisions") return refreshDecisions();
  if (state.tab === "settings") return refreshSettings();
  return Promise.resolve();
}

// 定时轮询：上一轮请求未完成时跳过本轮，避免界面服务变慢时请求越积越多、旧结果覆盖新结果。
function exclusive(task) {
  let running = false;
  return async () => {
    if (running) return;
    running = true;
    try { await task(); } finally { running = false; }
  };
}

renderStageTabs();
renderChats();
showChat(null);
if (!token) {
  $("config-hint").textContent = "缺少访问令牌，请通过桌面程序打开本界面。";
  $("config-hint").classList.remove("hidden");
} else {
  refreshStatus();
  refreshChats();
  setInterval(exclusive(refreshStatus), 3000);
  // 规则页不自动刷新，避免打断编辑。
  setInterval(exclusive(() => (state.tab === "chats" || state.tab === "decisions" ? refreshTab() : null)), 3000);
}
