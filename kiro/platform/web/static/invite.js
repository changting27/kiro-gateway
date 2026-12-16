// Member invite page: shows who the invite is for, then issues the key
// once and signs the browser in (the redeem call sets the session cookie).
import { S } from "./strings.js";
import { ApiError, api, clear, el, fmt, keyBlock, setCsrfToken } from "./common.js";

const PREFIX = "/invite/";
const token = window.location.pathname.slice(PREFIX.length);
const main = document.getElementById("main");

function card(...children) {
  clear(main).append(el("div", { class: "card" }, ...children));
}

function showMessage(text) {
  card(el("h1", {}, S.invite.welcome), el("p", { class: "lead", role: "alert" }, text));
}

function showKey(key) {
  const block = keyBlock(key);
  card(
    el("h1", { tabindex: "-1" }, S.invite.welcome),
    block,
    el("a", { class: "btn primary wide", href: "/me" }, S.invite.openUsage),
  );
  block.querySelector("input").focus();
}

function showInvite(name) {
  const generate = el("button", { type: "button", class: "btn primary wide" }, S.invite.generate);
  const error = el("p", { class: "form-error", role: "alert" });
  generate.addEventListener("click", async () => {
    generate.disabled = true;
    error.textContent = "";
    try {
      const result = await api(`/api/invite/${token}/redeem`, { method: "POST", quiet: true, csrf: false });
      setCsrfToken(result.csrf_token);
      showKey(result.key);
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      if (failure.code === "invite_invalid") {
        showMessage(S.invite.invalid);
        return;
      }
      error.textContent = failure.message;
      generate.disabled = false;
    }
  });
  card(el("h1", {}, S.invite.welcome), el("p", { class: "lead" }, fmt(S.invite.forName, { name })), error, generate);
}

async function load() {
  document.title = `${S.invite.title} · ${S.common.brand}`;
  card(el("p", { class: "lead" }, S.common.loading));
  if (!token || token.includes("/")) {
    showMessage(S.invite.invalid);
    return;
  }
  try {
    const invite = await api(`/api/invite/${token}`, { quiet: true });
    if (invite.valid) showInvite(invite.name);
    else showMessage(S.invite.invalid);
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    showMessage(failure.message);
  }
}

load();
