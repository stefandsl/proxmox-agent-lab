"use strict";
(function () {
  const $ = function (id) { return document.getElementById(id); };
  const state = { csrf: "", overview: null, keyTarget: null, confirm: null, timer: null, shotTick: 0, chosenType: "container" };

  const STATE_LABEL = {
    running: "In esecuzione", stopped: "Arrestato", starting: "In avvio", paused: "In pausa",
    saved: "Senza container", error: "Errore", assente: "Assente", sconosciuto: "Sconosciuto",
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
      error.status = response.status;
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
        " nella VM " + d.host_vm + ". Non è una VM Proxmox.",
      ]),
    ]);
    const meta = el("div", { class: "actions" }, [
      d.scoped ? el("span", { class: "tag", text: "Agente dedicato" }) : el("span", { class: "tag warn", text: "Agente non assegnato" }),
      d.resolution ? el("span", { class: "tag", text: d.resolution }) : null,
    ]);
    const actions = el("div", { class: "actions" }, [
      el("a", { class: "button strong grow", href: "/lab/view/" + d.id, target: "_blank", rel: "noopener", text: "Apri",
                "aria-disabled": running ? null : "true", hidden: !running }),
      running ? el("button", { type: "button", text: "Arresta", title: state.overview.lifecycle.stop, onclick: function () { simple(d.id, "stop", this); } }) : null,
      stopped ? el("button", { type: "button", class: "strong grow", text: "Avvia", title: state.overview.lifecycle.start, onclick: function () { simple(d.id, "start", this); } }) : null,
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

  function gb(mb) { return (mb / 1024).toFixed(mb % 1024 ? 1 : 0) + " GB"; }

  function renderComputer(c) {
    const running = c.state === "running";
    const stopped = c.state === "stopped";
    const thumb = el("div", { class: "thumb" });
    if (running) {
      thumb.appendChild(el("img", {
        alt: "Schermo attuale del computer " + c.id,
        src: "/lab/api/computers/" + c.id + "/screenshot?t=" + state.shotTick,
        loading: "lazy",
        onerror: function () { thumb.replaceChildren(el("span", { class: "placeholder", text: "Schermo non ancora disponibile" })); },
      }));
    } else {
      thumb.appendChild(el("span", { class: "placeholder", text: stopped ? "VM spenta. Il disco è conservato." : (STATE_LABEL[c.state] || c.state) }));
    }
    const title = el("div", { class: "card-title" }, [
      el("span", { class: "name", text: c.id, title: c.id }),
      el("span", { class: "pill " + c.state, text: STATE_LABEL[c.state] || c.state }),
    ]);
    const what = c.vmid ? "VM Proxmox " + c.vmid + " (QEMU)" : "VM Proxmox";
    const kind = el("div", { class: "kind" }, [
      el("span", {}, [el("strong", { text: c.type_label || c.type }), ", " + what + (c.template_vmid ? ", clone del template " + c.template_vmid : "") + "."]),
    ]);
    const sizes = [c.cores ? c.cores + " CPU" : null, c.memory_mb ? gb(c.memory_mb) + " RAM" : null, c.disk_gb ? c.disk_gb + " GB disco" : null].filter(Boolean);
    const meta = el("div", { class: "actions" }, [
      c.has_agent_key ? el("span", { class: "tag", text: "Agente dedicato" }) : el("span", { class: "tag warn", text: "Nessuna chiave agente" }),
      sizes.length ? el("span", { class: "tag", text: sizes.join(", ") }) : null,
      c.known ? null : el("span", { class: "tag warn", text: "Non registrato nella dashboard" }),
      running ? (c.app_tools
        ? el("span", { class: "tag ok", text: "Strumenti app attivi", title: "Agente ospite collegato" + (c.guest && c.guest.agent_desktop ? ", " + c.guest.agent_desktop : "") })
        : el("span", { class: "tag", text: "Solo schermo", title: "L'agente ospite non è collegato: funzionano screenshot, mouse e tastiera" })) : null,
    ]);
    const life = state.overview.computers.lifecycle || {};
    const actions = el("div", { class: "actions" }, [
      running ? el("a", { class: "button strong grow", href: "/lab/computer/" + c.id, target: "_blank", rel: "noopener", text: "Apri" }) : null,
      running ? el("button", { type: "button", text: "Spegni", title: life.stop, onclick: function () { simpleComputer(c.id, "stop", this); } }) : null,
      stopped ? el("button", { type: "button", class: "strong grow", text: "Accendi", title: life.start, onclick: function () { simpleComputer(c.id, "start", this); } }) : null,
      c.known ? el("button", { type: "button", text: "Accesso agente", onclick: function () { openKey({ kind: "computer", id: c.id, has_agent_key: c.has_agent_key }); } }) : null,
      (running || stopped) && c.cores ? el("button", { type: "button", text: "Ridimensiona", title: "Cambia CPU, RAM e disco di questo computer", onclick: function () {
        window.palResize.open({ computer: c, quota: state.overview.computers.quota, csrf: state.csrf, done: refresh });
      } }) : null,
      c.known ? el("button", { type: "button", class: "danger", text: "Reset", title: life.reset, onclick: function () { openConfirm("reset", { id: c.id, state: c.state }, "computer"); } }) : null,
      c.known ? el("button", { type: "button", class: "danger", text: "Elimina", title: life.destroy, onclick: function () { openConfirm("destroy", { id: c.id, state: c.state }, "computer"); } }) : null,
    ]);
    const body = el("div", { class: "card-body" }, [title, c.label ? el("p", { class: "muted small", text: c.label }) : null, kind, meta, actions]);
    return el("article", { class: "card", "data-computer": c.id, "data-state": c.state }, [thumb, body]);
  }

  // The figures of the lab as label and value pairs: what is in use and the limit.
  function quotaRows(q) {
    if (!q || !q.memory_mb) return [];
    return [["Computer", q.computers.used + " su " + q.computers.max], ["CPU", q.cores.used + " su " + q.cores.max],
            ["RAM", gb(q.memory_mb.used) + " su " + gb(q.memory_mb.max)], ["Disco", q.disk_gb.used + " su " + q.disk_gb.max + " GB"]];
  }

  function fits(t, q) {
    if (!q || !q.memory_mb) return "";
    if (q.computers.used + 1 > q.computers.max) return "Limite di computer raggiunto.";
    if (q.cores.used + t.cores > q.cores.max) return "CPU insufficienti nella quota del lab.";
    if (q.memory_mb.used + t.memory_mb > q.memory_mb.max) return "RAM insufficiente nella quota del lab.";
    if (q.disk_gb.used + t.disk_gb > q.disk_gb.max) return "Disco insufficiente nella quota del lab.";
    return "";
  }

  function renderTypes() {
    const o = state.overview;
    const c = o.computers || { enabled: false };
    const options = [{ id: "container", label: "Desktop Linux leggero", detail: "Container Docker nella VM " + o.host_vm + ", " + o.limits.desktop_memory_mb + " MB RAM. Pronto in circa un minuto.", reason: "" }];
    if (c.enabled && c.ok) {
      c.catalog.forEach(function (t) {
        options.push({ id: t.id, label: t.label, detail: "VM Proxmox, " + t.cores + " CPU, " + gb(t.memory_mb) + " RAM, " + t.disk_gb + " GB disco",
                       reason: t.available ? fits(t, c.quota) : (t.reason || "Non disponibile.") });
      });
    }
    if (!options.some(function (opt) { return opt.id === state.chosenType && !opt.reason; })) state.chosenType = "container";
    const list = $("create-types");
    list.replaceChildren.apply(list, options.map(function (opt) {
      const input = el("input", { type: "radio", name: "create-type", value: opt.id, disabled: !!opt.reason, checked: opt.id === state.chosenType,
                                  onchange: function () { state.chosenType = opt.id; } });
      return el("label", { class: "type-option" + (opt.reason ? " off" : "") }, [
        input,
        el("span", { class: "type-text" }, [
          el("strong", { text: opt.label }),
          el("span", { class: "muted small", text: opt.detail }),
          opt.reason ? el("span", { class: "small warn-text", text: opt.reason }) : null,
        ]),
      ]);
    }));
    let note = "";
    if (!c.enabled) note = "Sono disponibili solo i desktop leggeri: i computer su richiesta non sono attivi in questa installazione.";
    else if (!c.ok) note = "Il controller del nodo non risponde: " + c.error;
    else note = quotaText(c.quota);
    $("create-quota").textContent = note;
  }

  function render() {
    const o = state.overview;
    $("context").textContent = o.node ? "Nodo " + o.node + ", installazione " + o.deployment : "";
    $("release").textContent = "Rilascio " + o.release;
    const error = $("backend-error");
    error.hidden = o.backend_ok;
    error.textContent = o.backend_ok ? "" : "Il backend dei desktop non risponde: " + o.backend_error + ". Eseguire 'diagnose' dal nodo.";
    const active = o.desktops.filter(function (d) { return d.state === "running" || d.state === "starting" || d.state === "paused"; }).length;
    const machines = o.computers || { enabled: false };
    const figures = [["Desktop leggeri", active + " su " + o.limits.max_desktops], ["RAM per desktop", o.limits.desktop_memory_mb + " MB"]]
      .concat(machines.enabled ? (machines.ok ? quotaRows(machines.quota) : [["Controller del nodo", "non raggiungibile"]]) : []);
    $("desktops-sub").replaceChildren.apply($("desktops-sub"), figures.map(function (row) {
      return el("div", {}, [el("dt", { text: row[0] }), el("dd", { text: row[1] })]);
    }));
    $("open-create").disabled = !o.backend_ok;

    const grid = $("desktops");
    const items = (machines.enabled && machines.items) ? machines.items : [];
    const signature = JSON.stringify(o.desktops) + JSON.stringify(items) + state.shotTick;
    if (grid.dataset.signature !== signature) {
      grid.dataset.signature = signature;
      const cards = o.desktops.map(renderDesktop).concat(items.map(renderComputer));
      if (cards.length) grid.replaceChildren.apply(grid, cards);
      else grid.replaceChildren(el("div", { class: "empty", text: "Nessun computer. Premere \"Nuovo computer\" per avviarne uno." }));
    }
    if (machines.enabled && !machines.ok) {
      error.hidden = false;
      error.textContent = (o.backend_ok ? "" : error.textContent + " ") + "Il controller del nodo non risponde: " + machines.error;
    }

    const vms = $("vms");
    const vmRows = o.vms.concat(items.filter(function (c) { return c.vmid; }).map(function (c) {
      return { vmid: c.vmid, name: c.name || c.id, resource_type_label: "VM Proxmox (QEMU)", role: "computer", type_label: c.type_label, ip: c.ip || "" };
    }));
    vms.replaceChildren.apply(vms, vmRows.length ? vmRows.map(function (vm) {
      return el("tr", {}, [
        el("td", { class: "mono", text: String(vm.vmid) }),
        el("td", { class: "mono", text: vm.name }),
        el("td", {}, [el("span", { class: "tag vm", text: vm.resource_type_label })]),
        el("td", { text: vm.role === "computer" ? "Computer su richiesta (" + vm.type_label + ")" : (ROLE_LABEL[vm.role] || vm.role) }),
        el("td", { class: "mono", text: vm.ip || "" }),
      ]);
    }) : [el("tr", {}, [el("td", { colspan: "5", class: "muted", text: "Inventario Proxmox non disponibile." })])]);

    const exportsBody = $("exports");
    exportsBody.replaceChildren.apply(exportsBody, o.exports.length ? o.exports.map(function (item) {
      return el("tr", {}, [
        el("td", { class: "mono", text: item.name }),
        el("td", { class: "mono", text: item.desktop_id }),
        el("td", { text: formatDate(item.created) + (item.note ? ", " + item.note : "") }),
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
    const entries = Object.keys(names).reduce(function (list, key) {
      list.push(el("dt", { text: names[key] + " (desktop leggero)" }), el("dd", { text: o.lifecycle[key] }));
      return list;
    }, []);
    if (machines.enabled && machines.lifecycle) {
      const vmNames = { stop: "Spegni", start: "Accendi", reset: "Reset", destroy: "Elimina" };
      Object.keys(vmNames).forEach(function (key) {
        entries.push(el("dt", { text: vmNames[key] + " (VM Proxmox)" }), el("dd", { text: machines.lifecycle[key] }));
      });
    }
    legend.replaceChildren.apply(legend, entries);
  }

  async function refreshKeys() {
    const section = $("keys-section");
    const machines = state.overview && state.overview.computers;
    section.hidden = !(machines && machines.enabled);
    if (section.hidden) return;
    let keys = [];
    try { keys = (await api("GET", "/lab/api/fleet-keys")).keys; } catch (err) { return; }
    const body = $("fleet-keys");
    body.replaceChildren.apply(body, keys.length ? keys.map(function (k) {
      return el("tr", { class: k.revoked ? "muted" : "" }, [
        el("td", { text: k.label }),
        el("td", { text: formatDate(k.created) }),
        el("td", { text: k.revoked ? "Revocata " + formatDate(k.revoked) : (k.last_used ? formatDate(k.last_used) : "Mai") }),
        el("td", { text: String(k.computers) }),
        el("td", { class: "right" }, [k.revoked ? null : el("button", { type: "button", class: "quiet danger", text: "Revoca",
          onclick: function () { revokeKey(k); } })]),
      ]);
    }) : [el("tr", {}, [el("td", { colspan: "5", class: "muted", text: "Nessuna chiave. Le chiavi servono solo ad agenti e script." })])]);
  }

  async function revokeKey(k) {
    if (!await ask("Revocare la chiave “" + k.label + "”?", "Smette subito di funzionare. I suoi computer restano e si gestiscono dalla dashboard.", "Revoca", true)) return;
    try { await api("POST", "/lab/api/fleet-keys/" + k.id + "/revoke", {}); } catch (err) { await notify("Revoca non riuscita", err.message); }
    await refreshKeys();
  }

  async function refresh() {
    try {
      state.overview = await api("GET", "/lab/api/overview");
      render();
      if (!state.keysLoaded) { state.keysLoaded = true; refreshKeys(); }
    } catch (err) {
      if (err.data && err.data.must_change) return;
      const error = $("backend-error");
      error.hidden = false;
      error.textContent = "Impossibile aggiornare: " + err.message;
    }
  }

  // ------------------------------------------------------- ask and notify
  // One small dialog for yes/no questions and error notices. Resolves true only when the operator confirms.
  function ask(title, text, okLabel, danger) {
    return new Promise(function (resolve) {
      const dlg = $("dlg-ask");
      $("ask-title").textContent = title;
      $("ask-text").textContent = text;
      $("ask-ok").textContent = okLabel;
      $("ask-ok").className = danger ? "danger solid" : "primary";
      $("ask-cancel").hidden = okLabel === "OK";
      function done(value) {
        $("ask-form").removeEventListener("submit", onOk);
        $("ask-cancel").removeEventListener("click", onCancel);
        dlg.removeEventListener("cancel", onCancel);
        if (dlg.open) dlg.close();
        resolve(value);
      }
      function onOk(event) { event.preventDefault(); done(true); }
      function onCancel(event) { if (event) event.preventDefault(); done(false); }
      $("ask-form").addEventListener("submit", onOk);
      $("ask-cancel").addEventListener("click", onCancel);
      dlg.addEventListener("cancel", onCancel);
      dlg.showModal();
      (okLabel === "OK" ? $("ask-ok") : $("ask-cancel")).focus();
    });
  }

  function notify(title, text) { return ask(title, text, "OK", false); }

  // --------------------------------------------------------------- actions
  async function simple(id, action, button) {
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Attendere...";
    try {
      await api("POST", "/lab/api/desktops/" + id + "/" + action, {});
    } catch (err) {
      await notify("Azione non riuscita", err.message);
    }
    button.disabled = false;
    button.textContent = original;
    await refresh();
  }

  async function simpleComputer(id, action, button) {
    const original = button.textContent;
    button.disabled = true;
    button.textContent = "Attendere...";
    try {
      await api("POST", "/lab/api/computers/" + id + "/" + action, {});
    } catch (err) {
      await notify("Azione non riuscita", err.message);
    }
    button.disabled = false;
    button.textContent = original;
    await refresh();
  }

  async function removeExport(name) {
    if (!await ask("Eliminare " + name + "?", "Il file esportato viene cancellato definitivamente.", "Elimina", true)) return;
    try { await api("DELETE", "/lab/api/exports/" + encodeURIComponent(name)); } catch (err) { await notify("Eliminazione non riuscita", err.message); }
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

  // Follow a job until it ends. A creation takes minutes on a busy host: a poll that fails (network, 5xx) is
  // tried again for up to two minutes, with a note in the dialog, instead of leaving the steps frozen.
  // A job the console no longer knows (404) ends the follow with a clear error.
  async function follow(job, list, onUpdate) {
    let failingSince = 0;
    for (;;) {
      renderSteps(list, job);
      if (onUpdate) onUpdate(job);
      if (job.state !== "running") return job;
      await new Promise(function (resolve) { setTimeout(resolve, 1500); });
      try {
        job = await api("GET", "/lab/api/jobs/" + job.id);
        failingSince = 0;
        setFollowNote(list, "");
      } catch (err) {
        if (err.status === 404) {
          return Object.assign({}, job, { state: "failed", error: "L'operazione non è più nota alla console: ricaricare la pagina." });
        }
        failingSince = failingSince || Date.now();
        if (Date.now() - failingSince > 120000) {
          return Object.assign({}, job, { state: "failed", error: "La console non risponde da due minuti: " + err.message });
        }
        setFollowNote(list, "Collegamento interrotto, riprovo ...");
      }
    }
  }

  function setFollowNote(list, text) {
    let note = list.parentNode.querySelector(".follow-note");
    if (!note) {
      note = document.createElement("p");
      note.className = "follow-note muted";
      list.parentNode.insertBefore(note, list.nextSibling);
    }
    note.textContent = text;
    note.hidden = !text;
  }

  function nounOf(target) { return target.kind === "computer" ? "Computer " : "Desktop "; }

  function showKey(target, key) {
    $("key-secret").hidden = false;
    $("key-value").textContent = key;
    const url = window.location.origin + "/mcp";
    const servers = {};
    servers["lab-" + target.id] = { url: url, headers: { "X-API-Key": key } };
    $("key-config").textContent = JSON.stringify({ mcpServers: servers }, null, 2);
    $("key-intro").textContent = nounOf(target) + target.id + ". Endpoint per l'agente: " + url;
    setKeyScope(target);
  }

  function setKeyScope(target) {
    $("key-scope").textContent = target.kind === "computer"
      ? "La chiave vale solo per questo computer. L'agente vede lo schermo e usa mouse e tastiera di questa VM, e nessun'altra."
      : "La chiave vale solo per questo desktop. Con questa chiave un agente non può vedere né usare gli altri desktop.";
  }

  function openKey(d) {
    const target = { kind: d.kind || "desktop", id: d.id };
    state.keyTarget = target;
    setKeyScope(target);
    $("key-secret").hidden = true;
    $("key-error").textContent = "";
    $("key-intro").textContent = nounOf(target) + d.id + ". Endpoint per l'agente: " + window.location.origin + "/mcp. "
      + (d.has_agent_key ? "La chiave attuale non si può rileggere: se è andata persa, generarne una nuova (la precedente smette di funzionare)." : "Nessuna chiave ancora generata.");
    $("dlg-key").showModal();
  }

  function openConfirm(kind, d, target) {
    const computer = target === "computer";
    state.confirm = { kind: kind, id: d.id, target: computer ? "computer" : "desktop" };
    const reset = kind === "reset";
    const noun = computer ? "computer " : "desktop ";
    $("confirm-title").textContent = (reset ? "Reset del " + noun : "Elimina il " + noun) + d.id;
    $("confirm-text").textContent = computer ? state.overview.computers.lifecycle[kind] : state.overview.lifecycle[kind];
    $("confirm-label").textContent = "Per confermare digitare il nome del " + noun.trim();
    $("confirm-export-row").hidden = computer || !(reset && d.state === "running");
    $("confirm-export").checked = !computer && reset && d.state === "running";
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
    opening.create += 1;  // a new opening also on open: no reliance on the close event alone
    $("create-fields").hidden = false;
    $("create-progress").hidden = true;
    $("create-error").textContent = "";
    $("create-job-error").textContent = "";
    $("create-id").value = "";
    $("create-label").value = "";
    $("create-submit").hidden = false;
    $("create-submit").disabled = false;
    $("create-cancel").textContent = "Annulla";
    renderTypes();
    $("dlg-create").showModal();
    $("create-id").focus();
  });
  // Each dialog close starts a new opening; answers for an older opening are dropped.
  const opening = { key: 0, fleet: 0, create: 0 };
  $("create-cancel").addEventListener("click", function () { $("dlg-create").close(); refresh(); });
  // A create that finishes after its dialog was closed (or after a new one was opened) touches no dialog: its key
  // can be made again with "Accesso agente" (review round 3, #20).
  $("dlg-create").addEventListener("close", function () { opening.create += 1; });
  $("create-form").addEventListener("submit", async function (event) {
    event.preventDefault();
    const id = $("create-id").value.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9-]{0,30}$/.test(id)) {
      $("create-error").textContent = "Nome non valido: usare lettere minuscole, cifre e trattini.";
      return;
    }
    $("create-submit").disabled = true;
    const mine = opening.create;
    const kind = state.chosenType === "container" ? "desktop" : "computer";
    let job;
    try {
      const label = $("create-label").value.trim();
      job = kind === "desktop"
        ? await api("POST", "/lab/api/desktops", { id: id, label: label })
        : await api("POST", "/lab/api/computers", { id: id, type: state.chosenType, label: label });
    } catch (err) {
      if (mine !== opening.create) return;
      $("create-error").textContent = err.message;
      $("create-submit").disabled = false;
      return;
    }
    if (mine !== opening.create) { refresh(); return; }
    $("create-fields").hidden = true;
    $("create-progress").hidden = false;
    $("create-submit").hidden = true;
    $("create-cancel").textContent = "Chiudi";
    job = await follow(job, $("create-steps"));
    await refresh();
    if (mine !== opening.create) return;
    if (job.state === "failed") {
      $("create-job-error").textContent = job.error;
      return;
    }
    $("dlg-create").close();
    if (job.result && job.result.agent_key) {
      state.keyTarget = { kind: kind, id: id };
      $("key-error").textContent = job.result.warning || "";
      showKey(state.keyTarget, job.result.agent_key);
      $("dlg-key").showModal();
    }
  });

  $("key-close").addEventListener("click", function () { $("dlg-key").close(); });
  // Clear on every close: the button, Escape, or anything else that closes the dialog. Each close also starts a new
  // "opening": an answer that arrives after the close belongs to an old opening and is dropped, so a key is never
  // written into a dialog that was closed while it waited (review round 2, round 1 #10).
  $("dlg-key").addEventListener("close", function () { opening.key += 1; $("key-value").textContent = ""; $("key-config").textContent = ""; $("key-secret").hidden = true; });
  $("dlg-fleet").addEventListener("close", function () { opening.fleet += 1; $("fleet-value").textContent = ""; $("fleet-config").textContent = ""; $("fleet-cli").textContent = ""; $("fleet-secret").hidden = true; });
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
    if (!await ask("Generare una nuova chiave?", "La chiave attuale smette subito di funzionare.", "Genera", true)) return;
    const mine = opening.key;
    try {
      const base = state.keyTarget.kind === "computer" ? "/lab/api/computers/" : "/lab/api/desktops/";
      const data = await api("POST", base + state.keyTarget.id + "/rotate-key", {});
      refresh();
      if (mine !== opening.key || !$("dlg-key").open) return;
      showKey(state.keyTarget, data.agent_key);
    } catch (err) {
      if (mine === opening.key) $("key-error").textContent = err.message;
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
      const base = c.target === "computer" ? "/lab/api/computers/" : "/lab/api/desktops/";
      job = await api("POST", base + c.id + "/" + c.kind, { confirm: c.id, export_first: $("confirm-export").checked && !$("confirm-export-row").hidden });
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
  $("open-key-create").addEventListener("click", function () {
    opening.fleet += 1;
    $("fleet-fields").hidden = false;
    $("fleet-secret").hidden = true;
    $("fleet-error").textContent = "";
    $("fleet-label").value = "";
    $("fleet-submit").hidden = false;
    $("fleet-cancel").textContent = "Annulla";
    $("dlg-fleet").showModal();
    $("fleet-label").focus();
  });
  $("fleet-cancel").addEventListener("click", function () {
    $("dlg-fleet").close();
    $("fleet-value").textContent = ""; $("fleet-config").textContent = ""; $("fleet-cli").textContent = "";
    refreshKeys();
  });
  $("fleet-form").addEventListener("submit", async function (event) {
    event.preventDefault();
    const label = $("fleet-label").value.trim();
    if (!label) { $("fleet-error").textContent = "Dare un nome alla chiave."; return; }
    let data;
    const mine = opening.fleet;
    try { data = await api("POST", "/lab/api/fleet-keys", { label: label }); }
    catch (err) { if (mine === opening.fleet) $("fleet-error").textContent = err.message; return; }
    refreshKeys();
    // Closed while waiting: the key exists (listed, revocable) but is never shown in a closed dialog.
    if (mine !== opening.fleet || !$("dlg-fleet").open) return;
    const origin = window.location.origin;
    $("fleet-fields").hidden = true;
    $("fleet-secret").hidden = false;
    $("fleet-value").textContent = data.key;
    $("fleet-config").textContent = JSON.stringify({ mcpServers: { "lab-fleet": { url: origin + "/fleet/mcp", headers: { Authorization: "Bearer " + data.key } } } }, null, 2);
    // The key goes into a private file, never on the command line (it would stay in the shell history).
    $("fleet-cli").textContent = "# 1. salvare la chiave qui sopra nel file ~/.pal-lab-key (chmod 600)\n"
      + "# 2. scaricare pal-lab.py dal link in alto, poi:\n"
      + "PAL_LAB_URL=" + origin + " python3 pal-lab.py --key-file ~/.pal-lab-key types";
    $("fleet-submit").hidden = true;
    $("fleet-cancel").textContent = "Chiudi";
  });
  $("fleet-copy").addEventListener("click", async function () {
    const button = this;
    try { await navigator.clipboard.writeText($("fleet-value").textContent); button.textContent = "Copiata"; }
    catch (err) { button.textContent = "Copia non riuscita: selezionare il testo a mano"; }
    setTimeout(function () { button.textContent = "Copia la chiave"; }, 2500);
  });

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
