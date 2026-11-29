// Workspace: the list of computers, the live screen of one of them and the chat with the agent that drives it.
// noVNC 1.7.0 is served by the console itself. It is loaded only for the screen of a VM: on a page opened over
// plain HTTP it writes an error to the browser console, and a container desktop does not use it (first CI run).

const $ = (id) => document.getElementById(id);
const state = {
  csrf: "", machines: [], selected: null, rfb: null, settings: null,
  chatFor: null, seq: 0, running: false, poll: 0, lifecycle: {},
};
const STATE_LABEL = {
  running: "In esecuzione", stopped: "Arrestato", starting: "In avvio", paused: "In pausa",
  saved: "Senza container", error: "Errore", assente: "Assente", sconosciuto: "Sconosciuto",
};

function el(tag, attrs, children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value !== false && value != null) node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children || []) {
    if (child != null) node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

async function api(method, path, body) {
  const options = { method, credentials: "same-origin", headers: {} };
  if (method !== "GET") options.headers["X-CSRF-Token"] = state.csrf;
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(path, options);
  if (response.status === 401) {
    window.location.assign("/lab/login");
    throw new Error("Sessione scaduta.");
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || ("Errore " + response.status));
  return data;
}

const keyOf = (machine) => machine.kind + "/" + machine.id;
const isComputer = (machine) => machine && machine.kind === "computer";

// ------------------------------------------------------------------ machine list
function readMachines(overview) {
  const computers = ((overview.computers || {}).items || []).map((c) => ({
    kind: "computer", id: c.id, state: c.state, known: c.known, sizes: c,
    detail: (c.type_label || "Computer") + ", VM Proxmox" + (c.vmid ? " " + c.vmid : ""),
  }));
  const desktops = (overview.desktops || []).map((d) => ({
    kind: "desktop", id: d.id, state: d.state, known: true, detail: "Desktop leggero in container",
  }));
  state.lifecycle = (overview.computers || {}).lifecycle || {};
  state.quota = (overview.computers || {}).quota || {};
  return computers.concat(desktops);
}

function renderList() {
  const list = $("ws-list");
  list.replaceChildren(...state.machines.map((machine) => {
    const current = state.selected && keyOf(state.selected) === keyOf(machine);
    return el("li", {}, [
      el("a", { class: "ws-item" + (current ? " current" : ""), href: "#" + keyOf(machine), "aria-current": current ? "page" : null }, [
        el("span", { class: "mono ws-item-name", text: machine.id }),
        el("span", { class: "pill " + machine.state, text: STATE_LABEL[machine.state] || machine.state }),
        el("span", { class: "muted small ws-item-detail", text: machine.detail }),
      ]),
    ]);
  }));
  $("ws-empty").hidden = state.machines.length > 0;
}

function renderBar() {
  const machine = state.selected;
  $("ws-name").textContent = machine ? machine.id : "Nessun computer selezionato";
  const pill = $("ws-state");
  pill.hidden = !machine;
  if (machine) {
    pill.className = "pill " + machine.state;
    pill.textContent = STATE_LABEL[machine.state] || machine.state;
  }
  $("ws-kind").textContent = machine ? machine.detail : "";
  const power = $("ws-power");
  const canPower = isComputer(machine) && machine.known && (machine.state === "running" || machine.state === "stopped");
  power.hidden = !canPower;
  if (canPower) {
    const running = machine.state === "running";
    power.textContent = running ? "Spegni" : "Accendi";
    power.title = state.lifecycle[running ? "stop" : "start"] || "";
    power.className = running ? "" : "strong";
  }
  const full = $("ws-full");
  full.hidden = !machine || machine.state !== "running";
  if (machine) full.href = (isComputer(machine) ? "/lab/computer/" : "/lab/view/") + encodeURIComponent(machine.id);
  $("ws-cad").hidden = !isComputer(machine);
  $("ws-resize").hidden = !(canPower && machine.sizes.cores);
}

// ------------------------------------------------------------------------ screen
function screenStatus(text, failed) {
  $("ws-status").textContent = text;
  $("ws-reconnect").hidden = !failed;
}

function dropScreen() {
  if (state.rfb) {
    state.rfb.disconnect();
    state.rfb = null;
  }
  $("ws-cad").disabled = true;
}

function placeholder(text) {
  dropScreen();
  $("ws-screen").replaceChildren(el("p", { class: "ws-placeholder", text }));
}

async function showScreen() {
  const machine = state.selected;
  if (!machine) { placeholder("Scegliere un computer dall'elenco."); screenStatus("", false); return; }
  if (machine.state !== "running") {
    placeholder(machine.state === "stopped"
      ? (isComputer(machine) ? "Il computer è spento. Usare Accendi per avviarlo." : "Il desktop è arrestato. Avviarlo dalla dashboard.")
      : "Schermo non disponibile: " + (STATE_LABEL[machine.state] || machine.state) + ".");
    screenStatus("", false);
    return;
  }
  dropScreen();
  const screen = $("ws-screen");
  if (!isComputer(machine)) {
    // The upstream viewer page opens the stream on this same origin; the console forwards it for an operator only.
    screen.replaceChildren(el("iframe", {
      title: "Schermo del desktop " + machine.id, allow: "clipboard-read; clipboard-write",
      src: "/view?id=" + encodeURIComponent(machine.id),
    }));
    screenStatus("Stessa sessione che vede l'agente. Mouse e tastiera sono attivi.", false);
    return;
  }
  screenStatus("Connessione allo schermo...", false);
  let grant;
  try {
    grant = await api("POST", "/lab/api/computers/" + encodeURIComponent(machine.id) + "/vnc", {});
  } catch (err) {
    screenStatus(err.message || "Schermo non disponibile.", true);
    return;
  }
  let RFB;
  try {
    RFB = (await import("/lab/static/novnc/core/rfb.js")).default;
  } catch (err) {
    screenStatus("Il visualizzatore dello schermo non si carica. Ricaricare la pagina.", true);
    return;
  }
  if (!state.selected || keyOf(state.selected) !== keyOf(machine)) return;
  screen.replaceChildren();
  const scheme = window.location.protocol === "https:" ? "wss://" : "ws://";
  const rfb = new RFB(screen, scheme + window.location.host + grant.socket, {
    credentials: { password: grant.password }, wsProtocols: ["binary"], shared: true,
  });
  rfb.background = getComputedStyle(document.documentElement).getPropertyValue("--screen").trim();
  rfb.scaleViewport = true;
  rfb.resizeSession = false;
  rfb.focusOnClick = true;
  rfb.addEventListener("connect", () => {
    if (state.rfb !== rfb) return;
    screenStatus("Connesso. Mouse e tastiera sono attivi: è la stessa VM che usa l'agente.", false);
    $("ws-cad").disabled = false;
  });
  rfb.addEventListener("disconnect", (event) => {
    if (state.rfb !== rfb) return;
    $("ws-cad").disabled = true;
    screenStatus(event.detail.clean ? "Disconnesso." : "Connessione persa. La VM potrebbe essere spenta.", true);
  });
  rfb.addEventListener("securityfailure", () => { if (state.rfb === rfb) screenStatus("Accesso allo schermo rifiutato. Riprovare.", true); });
  state.rfb = rfb;
}

// -------------------------------------------------------------------------- chat
function describe(event) {
  const input = event.input || {};
  const at = (point) => Array.isArray(point) ? " (" + point[0] + ", " + point[1] + ")" : "";
  switch (event.name) {
    case "screenshot": return "Guarda lo schermo";
    case "left_click": return "Clic" + at(input.coordinate);
    case "right_click": return "Clic destro" + at(input.coordinate);
    case "middle_click": return "Clic centrale" + at(input.coordinate);
    case "double_click": return "Doppio clic" + at(input.coordinate);
    case "triple_click": return "Triplo clic" + at(input.coordinate);
    case "left_click_drag": return "Trascina da" + at(input.start_coordinate) + " a" + at(input.coordinate);
    case "mouse_move": return "Sposta il mouse" + at(input.coordinate);
    case "scroll": return "Scorre " + (input.scroll_direction === "up" ? "su" : "giù") + " di " + input.scroll_amount;
    case "type": return "Scrive: " + String(input.text || "");
    case "key": return "Tasto " + String(input.text || "") + (input.repeat > 1 ? " x" + input.repeat : "");
    case "wait": return "Attende " + input.duration + " s";
    default: return String(event.name);
  }
}

function eventNode(event) {
  if (event.type === "user") return el("div", { class: "ws-msg user", text: event.text });
  if (event.type === "assistant") return el("div", { class: "ws-msg agent", text: event.text });
  if (event.type === "note") return el("div", { class: "ws-note", text: event.text });
  if (event.type === "error") return el("div", { class: "ws-msg error", role: "alert", text: event.text });
  if (event.type === "status") return el("div", { class: "ws-note", text: event.text });
  if (event.type === "action") {
    return el("div", { class: "ws-action" + (event.ok ? "" : " failed") }, [
      el("span", { class: "ws-action-text", text: describe(event) }),
      event.ok ? null : el("span", { class: "ws-action-error", text: "Non riuscito: " + event.error }),
    ]);
  }
  return null;
}

function addEvents(events) {
  const log = $("ws-log");
  const pinned = log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  for (const event of events) {
    const node = eventNode(event);
    if (node) log.appendChild(node);
  }
  if (pinned) log.scrollTop = log.scrollHeight;
}

function renderChat() {
  const machine = state.selected;
  const computer = isComputer(machine) && machine.known;
  const configured = Boolean(state.settings && state.settings.configured);
  const modelLabel = state.settings ? (state.settings.models.find((m) => m.id === state.settings.model) || {}).label || "" : "";
  $("ws-model").textContent = configured ? modelLabel : "non configurato";
  const usable = computer && configured && machine.state === "running" && !state.running;
  $("ws-input").disabled = !usable;
  $("ws-send").disabled = !usable;
  $("ws-working").hidden = !state.running;
  // A light desktop has no agent chat: the reason is in the log, the message box would only repeat it.
  $("ws-form").hidden = Boolean(machine) && !computer;
  $("ws-clear").hidden = !computer || state.running || !$("ws-log").querySelector(".ws-msg");
  let notice = "";
  if (!machine) notice = "Scegliere un computer.";
  else if (!computer) notice = "La chat con l'agente funziona sui computer (VM Proxmox), non sui desktop leggeri.";
  else if (!configured) notice = "Impostare la chiave API in Impostazioni agente.";
  else if (machine.state !== "running") notice = "Accendere il computer per usare l'agente.";
  else notice = "Schermate e testo vanno ad Anthropic.";
  $("ws-notice").textContent = notice;
  // Without a key the way to it is a button here, next to where the task is written.
  $("ws-set-key").hidden = !(computer && !configured);
  $("ws-send").hidden = Boolean(computer && !configured);
  if ($("ws-log").childElementCount === 0) {
    $("ws-log").appendChild(el("p", { class: "ws-log-empty muted small", text: computer
      ? "Scrivere un compito: l'agente guarda lo schermo e usa mouse e tastiera di questo computer. Si vede tutto in diretta e si può fermare in ogni momento."
      : notice }));
  }
}

async function pollChat(token, wait) {
  const machine = state.selected;
  if (!isComputer(machine) || !machine.known) return;
  let data;
  try {
    data = await api("GET", "/lab/api/chat/" + encodeURIComponent(machine.id) + "?after=" + state.seq + (wait ? "&wait=1" : ""));
  } catch (err) {
    if (token !== state.poll) return;
    window.setTimeout(() => { if (token === state.poll) pollChat(token, false); }, 4000);
    return;
  }
  if (token !== state.poll) return;
  if (data.events.length) {
    const hint = $("ws-log").querySelector(".ws-log-empty");
    if (hint) hint.remove();
    addEvents(data.events);
  }
  state.seq = data.seq;
  state.running = data.running;
  renderChat();
  if (data.running) pollChat(token, true);
}

function openChat() {
  state.poll += 1;
  state.seq = 0;
  state.running = false;
  $("ws-log").replaceChildren();
  $("ws-error").textContent = "";
  renderChat();
  pollChat(state.poll, false);
}

async function send(event) {
  event.preventDefault();
  const machine = state.selected;
  const text = $("ws-input").value.trim();
  if (!text || !isComputer(machine)) return;
  $("ws-error").textContent = "";
  $("ws-send").disabled = true;
  try {
    await api("POST", "/lab/api/chat/" + encodeURIComponent(machine.id), { text });
    $("ws-input").value = "";
    state.poll += 1;
    state.running = true;
    renderChat();
    pollChat(state.poll, false);
  } catch (err) {
    $("ws-error").textContent = err.message;
    renderChat();
  }
}

// ---------------------------------------------------------------------- settings
function openSettings() {
  const s = state.settings;
  $("ws-settings-model").replaceChildren(...s.models.map((m) => el("option", { value: m.id, text: m.label, selected: m.id === s.model })));
  $("ws-settings-key").value = "";
  $("ws-settings-hint").textContent = s.configured ? "Impostata (termina con " + s.key_hint + "). Lasciare vuoto per tenerla." : "Non impostata.";
  $("ws-settings-remove").hidden = !s.configured;
  $("ws-settings-error").textContent = "";
  $("ws-settings").showModal();
}

async function saveSettings(body) {
  try {
    state.settings = await api("POST", "/lab/api/chat-settings", body);
    $("ws-settings").close();
    renderChat();
  } catch (err) {
    $("ws-settings-error").textContent = err.message;
  }
}

// ------------------------------------------------------------------------- start
function pick() {
  const wanted = decodeURIComponent(window.location.hash.slice(1));
  const found = state.machines.find((machine) => keyOf(machine) === wanted)
    || state.machines.find((machine) => isComputer(machine) && machine.state === "running")
    || state.machines[0] || null;
  const changed = !state.selected || !found || keyOf(found) !== keyOf(state.selected) || found.state !== state.selected.state;
  const other = !state.selected || !found || keyOf(found) !== keyOf(state.selected);
  state.selected = found;
  renderList();
  renderBar();
  if (changed) showScreen();
  if (other) openChat(); else renderChat();
}

async function refresh() {
  try {
    const overview = await api("GET", "/lab/api/overview");
    state.machines = readMachines(overview);
    $("ws-context").textContent = [overview.node && ("Nodo " + overview.node), overview.deployment && ("installazione " + overview.deployment)].filter(Boolean).join(", ");
    pick();
  } catch (err) {
    screenStatus(err.message, false);
  }
}

async function power() {
  const machine = state.selected;
  if (!isComputer(machine)) return;
  $("ws-power").disabled = true;
  try {
    await api("POST", "/lab/api/computers/" + encodeURIComponent(machine.id) + "/" + (machine.state === "running" ? "stop" : "start"), {});
  } catch (err) {
    screenStatus(err.message, false);
  }
  $("ws-power").disabled = false;
  await refresh();
}

async function main() {
  const session = await api("GET", "/lab/api/session");
  state.csrf = session.csrf;
  state.settings = await api("GET", "/lab/api/chat-settings");
  await refresh();
  window.setInterval(refresh, 8000);
}

window.addEventListener("hashchange", pick);
$("ws-form").addEventListener("submit", send);
$("ws-input").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    $("ws-form").requestSubmit();
  }
});
$("ws-stop").addEventListener("click", async () => {
  if (isComputer(state.selected)) await api("POST", "/lab/api/chat/" + encodeURIComponent(state.selected.id) + "/stop", {}).catch(() => {});
});
$("ws-clear").addEventListener("click", async () => {
  if (!isComputer(state.selected)) return;
  await api("POST", "/lab/api/chat/" + encodeURIComponent(state.selected.id) + "/clear", {}).catch(() => {});
  openChat();
});
$("ws-power").addEventListener("click", power);
$("ws-set-key").addEventListener("click", () => $("ws-open-settings").click());
$("ws-resize").addEventListener("click", () => {
  const machine = state.selected;
  if (isComputer(machine)) window.palResize.open({ computer: machine.sizes, quota: state.quota, csrf: state.csrf, done: () => refresh() });
});
$("ws-cad").addEventListener("click", () => { if (state.rfb) state.rfb.sendCtrlAltDel(); });
$("ws-reconnect").addEventListener("click", showScreen);
$("ws-open-settings").addEventListener("click", openSettings);
$("ws-settings-cancel").addEventListener("click", () => $("ws-settings").close());
$("ws-settings-remove").addEventListener("click", () => saveSettings({ api_key: "" }));
$("ws-settings-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const body = { model: $("ws-settings-model").value };
  if ($("ws-settings-key").value.trim()) body.api_key = $("ws-settings-key").value.trim();
  saveSettings(body);
});
main().catch((err) => screenStatus(err.message, false));
