"use strict";
(function () {
  const $ = function (id) { return document.getElementById(id); };
  const state = { csrf: "", overview: null, keyDesktop: null, confirm: null, timer: null, shotTick: 0 };

  const STATE_LABEL = {
    running: "In esecuzione", stopped: "Arrestato", starting: "In avvio", paused: "In pausa",
    saved: "Senza container", error: "Errore", assente: "Assente",
  };
  const ROLE_LABEL = {
    app: "VM applicazione (Docker, dashboard, desktop)", service: "VM di servizio",
    diagnostic: "VM diagnostica usa e getta", "full-desktop": "Desktop completo (clone di template)",
  };

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (key) {
      if (key === "class") node.className = attrs[key];
      else if (key === "text") node.textContent = attrs[key];
      else if (key.indexOf("on") === 0) node.addEventListener(key.slice(2), attrs[key]);
      else if (attrs[key] !== false && attrs[key] != null) node.setAttribute(key, attrs[key] === true ? "" : attrs[key]);
    });
    (children || []).forEach(function (child) {
      if (child != null) node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
    return node;
  }

  async function api(method, path, body) {
    const options = { method: method, credentials: "same-origin", headers: {} };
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
    const data = await response.json().catch(function () { return {}; });
    if (!response.ok) {
      const error = new Error(data.error || ("Errore " + response.status));
      error.data = data;
      throw error;
    }
    return data;
  }

  function formatDate(seconds) {
    if (!seconds) return "";
    return new Date(seconds * 1000).toLocaleString("it-IT", { dateStyle: "short", timeStyle: "short" });
  }
  function formatSize(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1048576) return (bytes / 1024).toFixed(1) + " kB";
    return (bytes / 1048576).toFixed(1) + " MB";
  }

  // ------------------------------------------------------------- rendering
  function renderDesktop(d) {
    const running = d.state === "running";
    const stopped = d.state === "stopped";
    const thumb = el("div", { class: "thumb" });
    if (running) {
      thumb.appendChild(el("img", {
        alt: "Schermo attuale del desktop " + d.id,
        src: "/lab/api/desktops/" + d.id + "/screenshot?t=" + state.shotTick,
        loading: "lazy",
        onerror: function () { thumb.replaceChildren(el("span", { class: "placeholder", text: "Schermo non ancora disponibile" })); },
      }));
    } else {
      thumb.appendChild(el("span", { class: "placeholder", text: stopped ? "Desktop arrestato. I file su disco sono conservati." : (STATE_LABEL[d.state] || d.state) }));
    }
    const title = el("div", { class: "card-title" }, [
      el("span", { class: "name", text: d.id, title: d.id }),
      el("span", { class: "pill " + d.state, text: STATE_LABEL[d.state] || d.state }),
    ]);
    const kind = el("div", { class: "kind" }, [
      el("span", {}, [
        el("strong", { text: d.resource_type_label }),
        " nella VM " + d.host_vm + ". Non e una VM Proxmox.",
      ]),
    ]);
    const meta = el("div", { class: "actions" }, [
      d.scoped ? el("span", { class: "tag", text: "Agente dedicato" }) : el("span", { class: "tag warn", text: "Agente non assegnato" }),
      d.resolution ? el("span", { class: "tag", text: d.resolution }) : null,
    ]);
    const actions = el("div", { class: "actions" }, [
      el("a", { class: "button primary grow", href: "/lab/view/" + d.id, target: "_blank", rel: "noopener", text: "Apri",
                "aria-disabled": running ? null : "true", hidden: !running }),
      running ? el("button", { type: "button", text: "Arresta", title: state.overview.lifecycle.stop, onclick: function () { simple(d.id, "stop", this); } }) : null,
      stopped ? el("button", { type: "button", class: "primary grow", text: "Avvia", title: state.overview.lifecycle.start, onclick: function () { simple(d.id, "start", this); } }) : null,
      el("button", { type: "button", text: "Accesso agente", onclick: function () { openKey(d); } }),
      running ? el("button", { type: "button", text: "Esporta", title: state.overview.lifecycle.export, onclick: function () { simple(d.id, "export", this); } }) : null,
      el("button", { type: "button", class: "danger", text: "Reset", title: state.overview.lifecycle.reset, disabled: !(running || stopped), onclick: function () { openConfirm("reset", d); } }),
      el("button", { type: "button", class: "danger", text: "Elimina", title: state.overview.lifecycle.destroy, onclick: function () { openConfirm("destroy", d); } }),
    ]);
    const body = el("div", { class: "card-body" }, [
      title,
      d.label ? el("p", { class: "muted small", text: d.label }) : null,
      kind, meta, actions,
    ]);
    return el("article", { class: "card", "data-desktop": d.id, "data-state": d.state }, [thumb, body]);
  }

  function render() {
    const o = state.overview;
    $("context").textContent = o.node ? "Nodo " + o.node + " · installazione " + o.deployment : "";
    $("release").textContent = "Rilascio " + o.release;
    const error = $("backend-error");
    error.hidden = o.backend_ok;
    error.textContent = o.backend_ok ? "" : "Il backend dei desktop non risponde: " + o.backend_error + ". Eseguire 'diagnose' dal nodo.";
    const active = o.desktops.filter(function (d) { return d.state === "running" || d.state === "starting" || d.state === "paused"; }).length;
    $("desktops-sub").textContent = active + " attivi su " + o.limits.max_desktops + " · " + o.limits.desktop_memory_mb + " MB di RAM per desktop";
    $("open-create").disabled = !o.backend_ok;

    const grid = $("desktops");
    const signature = JSON.stringify(o.desktops) + state.shotTick;
    if (grid.dataset.signature !== signature) {
      grid.dataset.signature = signature;
      if (o.desktops.length) grid.replaceChildren.apply(grid, o.desktops.map(renderDesktop));
      else grid.replaceChildren(el("div", { class: "empty", text: "Nessun desktop. Premere \"Crea desktop\" per avviarne uno." }));
    }

    const vms = $("vms");
    vms.replaceChildren.apply(vms, o.vms.length ? o.vms.map(function (vm) {
      return el("tr", {}, [
        el("td", { class: "mono", text: String(vm.vmid) }),
        el("td", { class: "mono", text: vm.name }),
        el("td", {}, [el("span", { class: "tag vm", text: vm.resource_type_label })]),
        el("td", { text: ROLE_LABEL[vm.role] || vm.role }),
        el("td", { class: "mono", text: vm.ip || "" }),
      ]);
    }) : [el("tr", {}, [el("td", { colspan: "5", class: "muted", text: "Inventario Proxmox non disponibile." })])]);

    const exportsBody = $("exports");
    exportsBody.replaceChildren.apply(exportsBody, o.exports.length ? o.exports.map(function (item) {
      return el("tr", {}, [
        el("td", { class: "mono", text: item.name }),
        el("td", { class: "mono", text: item.desktop_id }),
        el("td", { text: formatDate(item.created) + (item.note ? " · " + item.note : "") }),
        el("td", { text: formatSize(item.bytes) }),
        el("td", { class: "right" }, [
          el("a", { class: "button", href: "/lab/api/exports/" + encodeURIComponent(item.name), text: "Scarica" }),
          " ",
          el("button", { type: "button", class: "quiet", text: "Elimina", onclick: function () { removeExport(item.name); } }),
        ]),
      ]);
    }) : [el("tr", {}, [el("td", { colspan: "5", class: "muted", text: "Nessun file esportato." })])]);

    const legend = $("legend");
    const names = { stop: "Arresta", start: "Avvia", export: "Esporta", reset: "Reset", destroy: "Elimina" };
    legend.replaceChildren.apply(legend, Object.keys(names).reduce(function (list, key) {
      list.push(el("dt", { text: names[key] }), el("dd", { text: o.lifecycle[key] }));
      return list;
    }, []));
  }

  async function refresh() {
    try {
      state.overview = await api("GET", "/lab/api/overview");
      render();
    } catch (err) {
      if (err.data && err.data.must_change) return;
      const error = $("backend-error");
      error.hidden = false;
      error.textContent = "Impossibile aggiornare: " + err.message;
    }
  }

  // --------------------------------------------------------------- actions
  async function simple(id, action, button) {
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Attendere...";
    try {
      await api("POST", "/lab/api/desktops/" + id + "/" + action, {});
    } catch (err) {
      window.alert(err.message);
    }
    button.disabled = false;
    button.textContent = original;
    await refresh();
  }

  async function removeExport(name) {
    if (!window.confirm("Eliminare definitivamente " + name + "?")) return;
    try { await api("DELETE", "/lab/api/exports/" + encodeURIComponent(name)); } catch (err) { window.alert(err.message); }
    await refresh();
  }

  function renderSteps(list, job) {
    list.replaceChildren.apply(list, job.stages.map(function (name, index) {
      let cls = "";
      if (job.state === "failed" && index === job.stage) cls = "failed";
      else if (index < job.stage || job.state === "done") cls = "done";
      else if (index === job.stage) cls = "active";
      return el("li", { class: cls, text: name });
    }));
  }

  async function follow(job, list, onUpdate) {
    for (;;) {
      renderSteps(list, job);
      if (onUpdate) onUpdate(job);
      if (job.state !== "running") return job;
      await new Promise(function (resolve) { setTimeout(resolve, 1500); });
      job = await api("GET", "/lab/api/jobs/" + job.id);
    }
  }

  function showKey(desktopId, key) {
    $("key-secret").hidden = false;
    $("key-value").textContent = key;
    const url = window.location.origin + "/mcp";
    const servers = {};
    servers["lab-" + desktopId] = { url: url, headers: { "X-API-Key": key } };
    $("key-config").textContent = JSON.stringify({ mcpServers: servers }, null, 2);
    $("key-intro").textContent = "Desktop " + desktopId + ". Endpoint per l'agente: " + url;
  }

  function openKey(d) {
    state.keyDesktop = d.id;
    $("key-secret").hidden = true;
    $("key-error").textContent = "";
    $("key-intro").textContent = "Desktop " + d.id + ". Endpoint per l'agente: " + window.location.origin + "/mcp. "
      + (d.has_agent_key ? "La chiave attuale non si puo rileggere: se e andata persa, generarne una nuova (la precedente smette di funzionare)." : "Nessuna chiave ancora generata.");
    $("dlg-key").showModal();
  }

  function openConfirm(kind, d) {
    state.confirm = { kind: kind, id: d.id };
    const reset = kind === "reset";
    $("confirm-title").textContent = (reset ? "Reset del desktop " : "Elimina il desktop ") + d.id;
    $("confirm-text").textContent = state.overview.lifecycle[kind];
    $("confirm-export-row").hidden = !(reset && d.state === "running");
    $("confirm-export").checked = reset && d.state === "running";
    $("confirm-submit").textContent = reset ? "Esegui il reset" : "Elimina";
    $("confirm-submit").disabled = false;
    $("confirm-cancel").textContent = "Annulla";
    $("confirm-input").value = "";
    $("confirm-input").closest("label").hidden = false;
    $("confirm-progress").hidden = true;
    $("confirm-error").textContent = "";
    $("dlg-confirm").showModal();
    $("confirm-input").focus();
  }

  // ---------------------------------------------------------------- wiring
  $("open-create").addEventListener("click", function () {
    $("create-fields").hidden = false;
    $("create-progress").hidden = true;
    $("create-error").textContent = "";
    $("create-job-error").textContent = "";
    $("create-id").value = "";
    $("create-label").value = "";
    $("create-submit").hidden = false;
    $("create-submit").disabled = false;
    $("create-cancel").textContent = "Annulla";
    $("dlg-create").showModal();
    $("create-id").focus();
  });
  $("create-cancel").addEventListener("click", function () { $("dlg-create").close(); refresh(); });
  $("create-form").addEventListener("submit", async function (event) {
    event.preventDefault();
    const id = $("create-id").value.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9-]{0,30}$/.test(id)) {
      $("create-error").textContent = "Nome non valido: usare lettere minuscole, cifre e trattini.";
      return;
    }
    $("create-submit").disabled = true;
    let job;
    try {
      job = await api("POST", "/lab/api/desktops", { id: id, label: $("create-label").value.trim() });
    } catch (err) {
      $("create-error").textContent = err.message;
      $("create-submit").disabled = false;
      return;
    }
    $("create-fields").hidden = true;
    $("create-progress").hidden = false;
    $("create-submit").hidden = true;
    $("create-cancel").textContent = "Chiudi";
    job = await follow(job, $("create-steps"));
    await refresh();
    if (job.state === "failed") {
      $("create-job-error").textContent = job.error;
      return;
    }
    $("dlg-create").close();
    if (job.result && job.result.agent_key) {
      state.keyDesktop = id;
      $("key-error").textContent = "";
      showKey(id, job.result.agent_key);
      $("dlg-key").showModal();
    }
  });

  $("key-close").addEventListener("click", function () { $("dlg-key").close(); $("key-value").textContent = ""; $("key-config").textContent = ""; });
  $("key-copy").addEventListener("click", async function () {
    try {
      await navigator.clipboard.writeText($("key-value").textContent);
      this.textContent = "Copiata";
    } catch (err) {
      this.textContent = "Copia non riuscita: selezionare il testo a mano";
    }
    const button = this;
    setTimeout(function () { button.textContent = "Copia la chiave"; }, 2500);
  });
  $("key-rotate").addEventListener("click", async function () {
    if (!window.confirm("Generare una nuova chiave? La chiave attuale smette subito di funzionare.")) return;
    try {
      const data = await api("POST", "/lab/api/desktops/" + state.keyDesktop + "/rotate-key", {});
      showKey(state.keyDesktop, data.agent_key);
      refresh();
    } catch (err) {
      $("key-error").textContent = err.message;
    }
  });

  $("confirm-cancel").addEventListener("click", function () { $("dlg-confirm").close(); refresh(); });
  $("confirm-form").addEventListener("submit", async function (event) {
    event.preventDefault();
    const c = state.confirm;
    if ($("confirm-input").value.trim() !== c.id) {
      $("confirm-error").textContent = "Il nome digitato non corrisponde.";
      return;
    }
    $("confirm-error").textContent = "";
    $("confirm-submit").disabled = true;
    let job;
    try {
      job = await api("POST", "/lab/api/desktops/" + c.id + "/" + c.kind, { confirm: c.id, export_first: $("confirm-export").checked && !$("confirm-export-row").hidden });
    } catch (err) {
      $("confirm-error").textContent = err.message;
      $("confirm-submit").disabled = false;
      return;
    }
    $("confirm-input").closest("label").hidden = true;
    $("confirm-export-row").hidden = true;
    $("confirm-progress").hidden = false;
    $("confirm-cancel").textContent = "Chiudi";
    job = await follow(job, $("confirm-steps"));
    await refresh();
    if (job.state === "failed") {
      $("confirm-error").textContent = job.error;
      return;
    }
    $("dlg-confirm").close();
  });

  function openPassword(forced) {
    $("password-forced").hidden = !forced;
    $("password-cancel").hidden = forced;
    $("password-error").textContent = "";
    ["password-current", "password-new", "password-repeat"].forEach(function (id) { $(id).value = ""; });
    $("dlg-password").showModal();
    $("password-current").focus();
  }
  $("open-password").addEventListener("click", function () { openPassword(false); });
  $("password-cancel").addEventListener("click", function () { $("dlg-password").close(); });
  $("dlg-password").addEventListener("cancel", function (event) { if (!$("password-forced").hidden) event.preventDefault(); });
  $("password-form").addEventListener("submit", async function (event) {
    event.preventDefault();
    const fresh = $("password-new").value;
    if (fresh.length < 12) { $("password-error").textContent = "La nuova password deve avere almeno 12 caratteri."; return; }
    if (fresh !== $("password-repeat").value) { $("password-error").textContent = "Le due password nuove non coincidono."; return; }
    try {
      await api("POST", "/lab/api/password", { current: $("password-current").value, new: fresh });
    } catch (err) {
      $("password-error").textContent = err.message;
      return;
    }
    $("dlg-password").close();
    await start();
  });

  $("logout").addEventListener("click", async function () {
    try { await api("POST", "/lab/api/logout", {}); } catch (err) { /* the session may already be gone */ }
    window.location.assign("/lab/login");
  });

  async function start() {
    const session = await api("GET", "/lab/api/session");
    state.csrf = session.csrf;
    $("whoami").textContent = session.username;
    if (session.must_change) {
      openPassword(true);
      return;
    }
    await refresh();
    if (state.timer) clearInterval(state.timer);
    let ticks = 0;
    state.timer = setInterval(function () {
      if (document.hidden || document.querySelector("dialog[open]")) return;
      ticks += 1;
      if (ticks % 3 === 0) state.shotTick += 1;
      refresh();
    }, 4000);
  }

  start().catch(function (err) {
    const error = $("backend-error");
    error.hidden = false;
    error.textContent = err.message;
  });
})();
