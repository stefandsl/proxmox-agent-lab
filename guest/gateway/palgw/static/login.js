"use strict";
(function () {
  const form = document.getElementById("login-form");
  const error = document.getElementById("login-error");
  const submit = document.getElementById("login-submit");

  form.addEventListener("submit", async function (event) {
    event.preventDefault();
    error.textContent = "";
    const username = document.getElementById("username").value.trim();
    const password = document.getElementById("password").value;
    if (!username || !password) {
      error.textContent = "Inserire nome utente e password.";
      return;
    }
    submit.disabled = true;
    submit.textContent = "Accesso in corso...";
    try {
      const response = await fetch("/lab/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        credentials: "same-origin",
        body: JSON.stringify({ username: username, password: password }),
      });
      const data = await response.json().catch(function () { return {}; });
      if (response.ok) {
        window.location.assign("/lab/");
        return;
      }
      error.textContent = data.error || "Accesso non riuscito.";
    } catch (err) {
      error.textContent = "Il server non risponde. Controllare il tunnel SSH e riprovare.";
    }
    submit.disabled = false;
    submit.textContent = "Accedi";
  });
})();
