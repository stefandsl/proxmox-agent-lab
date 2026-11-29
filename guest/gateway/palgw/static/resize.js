// The "Ridimensiona" dialog of a computer, shared by the dashboard and the workspace.
// window.palResize.open({ computer, quota, csrf, done }): computer is an item of the overview, quota its quota block.
(function () {
  "use strict";

  let dialog = null;
  let current = null;

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      if (key === "text") node.textContent = attrs[key];
      else if (attrs[key] !== false && attrs[key] != null) node.setAttribute(key, attrs[key] === true ? "" : attrs[key]);
    });
    (children || []).forEach(function (child) {
      if (child != null) node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
    return node;
  }
  function $(id) { return document.getElementById(id); }

  function number(id, label) {
    return el("label", {}, [label + " ", el("span", { class: "hint", id: id + "-hint" }),
      el("input", { type: "number", id: id, inputmode: "numeric", step: "1", min: "1", required: true })]);
  }

  function build() {
    dialog = el("dialog", { id: "dlg-resize", "aria-labelledby": "resize-title" }, [
      el("form", { method: "dialog", id: "resize-form", novalidate: true }, [
        el("div", { class: "dialog-body" }, [
          el("h2", { id: "resize-title" }),
          el("p", { class: "muted small", id: "resize-intro" }),
          el("div", { class: "fields", id: "resize-fields" }, [
            number("resize-cores", "CPU"), number("resize-memory", "RAM in GB"), number("resize-disk", "Disco in GB"),
          ]),
          el("ul", { class: "resize-result", id: "resize-result", hidden: true }),
          el("div", { class: "field-error", id: "resize-error", role: "alert" }),
        ]),
        el("div", { class: "dialog-foot" }, [
          el("button", { type: "button", id: "resize-cancel", text: "Annulla" }),
          el("button", { type: "submit", class: "primary", id: "resize-submit", text: "Applica" }),
        ]),
      ]),
    ]);
    document.body.appendChild(dialog);
    $("resize-cancel").addEventListener("click", function () { dialog.close(); });
    $("resize-form").addEventListener("submit", submit);
  }

  // The most this computer can get: the limit of the lab less what the other computers use.
  function room(quota, key, own) {
    const q = quota && quota[key];
    return q ? Math.max(own, q.max - q.used + own) : null;
  }

  function open(options) {
    if (!dialog) build();
    current = options;
    const c = options.computer;
    const linux = c.os === "linux";
    const running = c.state === "running";
    $("resize-title").textContent = "Ridimensiona " + c.id;
    $("resize-intro").textContent = !running
      ? "Il computer è spento: le nuove dimensioni valgono dalla prossima accensione."
      : linux
        ? "CPU e RAM cambiano mentre il computer è acceso, senza riavvio. Il disco si può solo allargare."
        : "Su questo sistema CPU e RAM cambiano alla prossima accensione (Spegni, poi Accendi). Il disco si allarga subito e si può solo allargare.";
    const top = { cores: room(options.quota, "cores", c.cores), memory: room(options.quota, "memory_mb", c.memory_mb), disk: room(options.quota, "disk_gb", c.disk_gb) };
    const perComputer = options.quota && options.quota.max_cores_per_computer;
    if (top.cores != null && perComputer) top.cores = Math.max(c.cores, Math.min(top.cores, perComputer));
    const fields = [
      ["resize-cores", c.cores, 1, top.cores, ""],
      ["resize-memory", Math.round(c.memory_mb / 1024), 1, top.memory != null ? Math.floor(top.memory / 1024) : null, " GB"],
      ["resize-disk", c.disk_gb, c.disk_gb, top.disk, " GB"],
    ];
    fields.forEach(function (f) {
      const input = $(f[0]);
      input.value = f[1];
      input.min = f[2];
      if (f[3] != null) input.max = f[3]; else input.removeAttribute("max");
      $(f[0] + "-hint").textContent = "Ora " + f[1] + f[4] + (f[3] != null ? ", massimo " + f[3] + f[4] : "") + ".";
    });
    $("resize-fields").hidden = false;
    $("resize-result").hidden = true;
    $("resize-error").textContent = "";
    $("resize-submit").hidden = false;
    $("resize-submit").disabled = false;
    $("resize-cancel").textContent = "Annulla";
    dialog.showModal();
  }

  const GUEST_HINT = {
    cores: "Le nuove CPU sono collegate, ma il sistema del computer non le ha ancora attivate: si attivano con un riavvio del sistema, o da sole se il template ha la regola udev descritta nella guida.",
    disk_gb: "Il disco è più grande, ma il sistema del computer non ha ancora allargato la sua partizione: lo fa al prossimo riavvio del sistema, oppure con growpart e resize2fs.",
  };

  function lines(answer) {
    const names = { cores: ["CPU", answer.cores], memory_mb: ["RAM", Math.round(answer.memory_mb / 1024) + " GB"], disk_gb: ["Disco", answer.disk_gb + " GB"] };
    return Object.keys(answer.applied || {}).map(function (key) {
      const how = answer.applied[key];
      const left = (answer.guest || {})[key] === "manual";
      let text;
      if (how === "same") text = "invariato.";
      else if (how === "restart") text = "attivo dopo Spegni e poi Accendi. Un riavvio fatto da dentro il computer non basta.";
      else if (!answer.running) text = "impostato: vale dalla prossima accensione.";
      else if (left) text = GUEST_HINT[key];
      else text = "in uso da subito.";
      return el("li", { class: how === "restart" || left ? "wait" : "" }, [el("strong", { text: names[key][0] + " " + names[key][1] }), ": " + text]);
    });
  }

  async function submit(event) {
    event.preventDefault();
    const c = current.computer;
    const asked = { cores: Number($("resize-cores").value), memory_mb: Number($("resize-memory").value) * 1024, disk_gb: Number($("resize-disk").value) };
    const body = {};
    Object.keys(asked).forEach(function (key) {
      if (asked[key] !== c[key]) body[key] = asked[key];
    });
    const error = $("resize-error");
    error.textContent = "";
    if (Object.keys(asked).some(function (key) { return !Number.isInteger(asked[key]) || asked[key] < 1; })) {
      error.textContent = "Servono numeri interi maggiori di zero.";
      return;
    }
    if (!Object.keys(body).length) {
      error.textContent = "Nessuna dimensione è cambiata.";
      return;
    }
    $("resize-submit").disabled = true;
    try {
      const response = await fetch("/lab/api/computers/" + encodeURIComponent(c.id) + "/resize", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": current.csrf },
        body: JSON.stringify(body),
      });
      if (response.status === 401) {
        window.location.assign("/lab/login");
        return;
      }
      const answer = await response.json().catch(function () { return {}; });
      if (!response.ok) throw new Error(answer.error || ("Errore " + response.status));
      const result = $("resize-result");
      result.replaceChildren.apply(result, lines(answer));
      result.hidden = false;
      $("resize-fields").hidden = true;
      $("resize-submit").hidden = true;
      $("resize-cancel").textContent = "Chiudi";
      $("resize-cancel").focus();
      if (current.done) current.done(answer);
    } catch (err) {
      error.textContent = err.message;
      $("resize-submit").disabled = false;
    }
  }

  window.palResize = { open: open };
})();
