"use strict";
(function () {
  const id = decodeURIComponent(window.location.pathname.split("/").pop() || "");
  if (!/^[a-z0-9][a-z0-9-]{0,30}$/.test(id)) {
    window.location.replace("/lab/");
    return;
  }
  document.title = "Desktop " + id + " - Lab agenti";
  document.getElementById("view-title").textContent = "Desktop " + id;
  // The upstream viewer page opens the VNC stream on this same origin. The gateway
  // forwards it only for a signed-in operator.
  document.getElementById("view-frame").src = "/view?id=" + encodeURIComponent(id);
})();
