"use strict";

const form = document.getElementById("login-form");
const username = document.getElementById("username");
const password = document.getElementById("password");
const error = document.getElementById("login-error");
const submit = document.getElementById("login-submit");
const toggle = document.getElementById("toggle-password");

function clearError() {
  error.hidden = true;
  error.textContent = "";
  username.removeAttribute("aria-invalid");
  password.removeAttribute("aria-invalid");
}

function showError(message, invalidCredentials) {
  error.textContent = message;
  error.hidden = false;
  if (invalidCredentials) {
    username.setAttribute("aria-invalid", "true");
    password.setAttribute("aria-invalid", "true");
  }
}

toggle.hidden = false;
toggle.addEventListener("click", () => {
  const show = password.type === "password";
  password.type = show ? "text" : "password";
  toggle.textContent = show ? "Скрыть" : "Показать";
  toggle.setAttribute("aria-label", show ? "Скрыть пароль" : "Показать пароль");
});
form.addEventListener("input", clearError);

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (submit.disabled) return;

  clearError();
  submit.disabled = true;
  submit.textContent = "Вход…";
  try {
    const response = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: username.value, password: password.value }),
    });
    if (response.ok) {
      window.location.replace("/");
      return;
    }

    const result = await response.json().catch(() => null);
    const invalid = response.status === 401;
    const fallback = invalid ? "Проверьте логин и пароль." : "Не удалось войти. Попробуйте ещё раз.";
    showError(typeof result?.error === "string" ? result.error : fallback, invalid);
  } catch {
    showError("Связь с FileDock прервалась. Попробуйте ещё раз.", false);
  } finally {
    submit.disabled = false;
    submit.textContent = "Войти";
  }
});
