// Screen of one computer (Proxmox VM) through the lab console. noVNC 1.7.0 is served by the console itself.
import RFB from "/lab/static/novnc/core/rfb.js";

const $ = (id) => document.getElementById(id);
const computerId = window.location.pathname.split("/").filter(Boolean).pop();
let rfb = null;

function status(text, failed) {
  $("view-status").textContent = text;
  $("view-reconnect").hidden = !failed;
}

async function connect() {
  status("Connessione allo schermo...", false);
  $("view-cad").disabled = true;
  const session = await (await fetch("/lab/api/session", { credentials: "same-origin" })).json();
  const response = await fetch("/lab/api/computers/" + encodeURIComponent(computerId) + "/vnc", {
    method: "POST", credentials: "same-origin",
    headers: { "X-CSRF-Token": session.csrf, "Content-Type": "application/json" }, body: "{}",
  });
  if (response.status === 401) { window.location.assign("/lab/login"); return; }
  const grant = await response.json().catch(() => ({}));
  if (!response.ok) { status(grant.error || "Schermo non disponibile.", true); return; }
  const scheme = window.location.protocol === "https:" ? "wss://" : "ws://";
  const screen = $("view-screen");
  screen.replaceChildren();
  rfb = new RFB(screen, scheme + window.location.host + grant.socket, {
    credentials: { password: grant.password }, wsProtocols: ["binary"], shared: true,
  });
  rfb.background = getComputedStyle(document.documentElement).getPropertyValue("--screen").trim();
  rfb.scaleViewport = true;
  rfb.resizeSession = false;
  rfb.focusOnClick = true;
  rfb.addEventListener("connect", () => { status("Connesso. Mouse e tastiera sono attivi: è la stessa VM che usa l'agente.", false); $("view-cad").disabled = false; });
  rfb.addEventListener("disconnect", (event) => {
    $("view-cad").disabled = true;
    status(event.detail.clean ? "Disconnesso." : "Connessione persa. La VM potrebbe essere spenta.", true);
  });
  rfb.addEventListener("securityfailure", () => status("Accesso allo schermo rifiutato. Riprovare.", true));
  // The tab keeps the computer's own name: the console's desktop name is "QEMU (pal-lab-<id>)" on Proxmox.
}

$("view-title").textContent = "Computer " + computerId;
document.title = "Computer " + computerId + " - Lab agenti";
$("view-cad").addEventListener("click", () => { if (rfb) rfb.sendCtrlAltDel(); });
$("view-reconnect").addEventListener("click", () => { connect().catch((err) => status(err.message, true)); });
connect().catch((err) => status(err.message, true));
