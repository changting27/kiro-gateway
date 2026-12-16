// Account owner's join page: sign in with the invited member's key if
// needed, then the three approved steps (consent, AWS login, done). It
// shows no account name, sharing rules or dates (decision 7).
import { S } from "./strings.js";
import {
  ApiError, api, clear, deviceFlowPanel, el, field, fmt, setCsrfToken,
} from "./common.js";

const PREFIX = "/join/";
const FLOW_STORAGE_KEY = "kg-join-flow";
const DEFAULT_NEXT = "/me#accounts";
const token = window.location.pathname.slice(PREFIX.length);
const main = document.getElementById("main");

function steps(current) {
  const bars = [1, 2, 3].map((n) => el("span", { class: n <= current ? "on" : null }));
  return el("div", { class: "steps", role: "img", "aria-label": fmt(S.join.stepsLabel, { n: current }) }, ...bars);
}

function card(...children) {
  const node = el("div", { class: "card" }, ...children);
  clear(main).append(node);
  const heading = node.querySelector("h1");
  if (heading) heading.focus();
  return node;
}

function title(text) {
  return el("h1", { tabindex: "-1" }, text);
}

function showMessage(text) {
  card(el("p", { class: "brand-mark" }, S.common.brand), title(S.join.title), el("p", { class: "lead", role: "alert" }, text));
}

function showLogin(heading, note) {
  const input = el("input", { type: "password", name: "key", autocomplete: "current-password", spellcheck: "false", maxlength: 256 });
  const error = el("p", { class: "form-error", role: "alert" });
  const submit = el("button", { type: "submit", class: "btn primary wide" }, S.join.login);
  const form = el("form", {}, field(S.join.keyLabel, input), error, submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const key = input.value.trim();
    if (!key) {
      input.focus();
      return;
    }
    submit.disabled = true;
    error.textContent = "";
    try {
      const result = await api("/api/login/member", { method: "POST", body: { key }, quiet: true, csrf: false });
      setCsrfToken(result.csrf_token);
      await load();
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      error.textContent = failure.message;
      submit.disabled = false;
      input.select();
    }
  });
  card(el("p", { class: "brand-mark" }, S.common.brand), title(heading),
    note ? el("p", { class: "lead" }, note) : null, form);
  input.focus();
}

function showWrongMember() {
  const other = el("button", { type: "button", class: "btn secondary wide" }, S.join.switchAccount);
  other.addEventListener("click", () => showLogin(S.join.needLogin, null));
  card(el("p", { class: "brand-mark" }, S.common.brand), title(S.join.title),
    el("p", { class: "lead", role: "alert" }, S.join.wrongMember), other);
}

function showDone(flow) {
  const next = typeof flow.next === "string" && flow.next.startsWith("/") && !flow.next.startsWith("//") ? flow.next : DEFAULT_NEXT;
  card(steps(3), el("div", { class: "check-mark", "aria-hidden": "true" }), title(S.join.step3Title),
    el("p", { class: "lead" }, S.join.step3Text),
    el("a", { class: "btn primary wide", href: next }, S.join.openAccounts));
}

function makePanel() {
  return deviceFlowPanel({
    texts: { instructions: S.join.step2Text, openAws: S.join.openAws, waiting: S.join.waiting, restart: S.join.restart },
    start: () => api(`/api/join/${token}/start`, { method: "POST", body: { consent: true }, quiet: true }),
    poll: (id) => api(`/api/join/${token}/flows/${encodeURIComponent(id)}`, { quiet: true }),
    onDone: showDone,
    storageKey: FLOW_STORAGE_KEY,
    showInstructions: false,
  });
}

function showLoginStep(panel) {
  card(steps(2), title(S.join.step2Title), el("p", { class: "lead" }, S.join.step2Text), panel.node);
}

function showConsent() {
  const box = el("input", { type: "checkbox", id: "join-consent" });
  const next = el("button", { type: "button", class: "btn primary wide", disabled: true }, S.join.continue);
  box.addEventListener("change", () => { next.disabled = !box.checked; });
  next.addEventListener("click", () => {
    const panel = makePanel();
    showLoginStep(panel);
    panel.begin();
  });
  card(steps(1), title(S.join.step1Title), el("p", { class: "lead" }, S.join.step1Text),
    el("label", { class: "check-row", for: "join-consent" }, box, el("span", {}, S.join.consent)), next);
}

async function load() {
  document.title = `${S.join.title} · ${S.common.brand}`;
  if (!token || token.includes("/")) {
    showMessage(S.join.invalid);
    return;
  }
  let invite;
  try {
    invite = await api(`/api/join/${token}`, { quiet: true });
  } catch (failure) {
    if (!(failure instanceof ApiError)) throw failure;
    showMessage(failure.message);
    return;
  }
  if (!invite.valid) {
    showMessage(S.join.invalid);
  } else if (invite.needs_login) {
    showLogin(S.join.needLogin, null);
  } else if (!invite.member_matches) {
    showWrongMember();
  } else {
    const panel = makePanel();
    if (await panel.resume()) showLoginStep(panel);
    else showConsent();
  }
}

load();
