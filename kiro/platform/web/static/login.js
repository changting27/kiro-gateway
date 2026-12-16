// Sign-in page: a member tab (API key) and an admin tab (admin secret).
// After success the browser goes to ?next when it is a same-origin path
// that fits the role, else to the role's home page.
import { S } from "./strings.js";
import { ApiError, api, clear, el, field, fmt, safeNext, setCsrfToken, uid } from "./common.js";

const DEFAULT_RETRY_SECONDS = 60;
const MODES = [
  {
    id: "member", tab: S.login.tabMember, hint: S.login.memberHint, label: S.login.keyLabel,
    endpoint: "/api/login/member", bodyKey: "key", empty: S.login.emptyKey,
    wrong: S.login.wrongKey, home: "/me",
  },
  {
    id: "admin", tab: S.login.tabAdmin, hint: S.login.adminHint, label: S.login.secretLabel,
    endpoint: "/api/login/admin", bodyKey: "secret", empty: S.login.emptySecret,
    wrong: S.login.wrongSecret, home: "/admin",
  },
];

const next = safeNext(new URLSearchParams(window.location.search).get("next"));
const wantsAdmin = next !== null && /^\/admin(?:[/?#]|$)/.test(next);
const wantsMember = next !== null && /^\/me(?:[/?#]|$)/.test(next);

/** Where to go after signing in as this mode's role. */
function destination(mode) {
  if (next === null) return mode.home;
  if ((mode.id === "member" && wantsAdmin) || (mode.id === "admin" && wantsMember)) return mode.home;
  return next;
}

function failureText(mode, error) {
  if (error.code === "too_many_attempts") {
    return fmt(S.login.throttled, { seconds: error.retryAfter || DEFAULT_RETRY_SECONDS });
  }
  if (error.code === "invalid_credentials") return mode.wrong;
  return error.message;
}

function buildForm(mode) {
  const input = el("input", {
    type: "password", name: mode.bodyKey, autocomplete: "current-password",
    spellcheck: "false", maxlength: 256,
  });
  const error = el("p", { class: "form-error", role: "alert" });
  const submit = el("button", { type: "submit", class: "btn primary wide" }, S.login.submit);
  // A hidden username field before the password field: browsers expect one,
  // and password managers then keep the member key and admin secret apart.
  const username = el("input", {
    type: "text", name: "username", autocomplete: "username", value: mode.id,
    hidden: true, readonly: true, tabindex: "-1", "aria-hidden": "true",
  });
  const form = el("form", {},
    el("p", { class: "lead" }, mode.hint), username, field(mode.label, input), error, submit);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const value = input.value.trim();
    error.textContent = "";
    if (!value) {
      error.textContent = mode.empty;
      input.focus();
      return;
    }
    submit.disabled = true;
    try {
      const result = await api(mode.endpoint, { method: "POST", body: { [mode.bodyKey]: value }, quiet: true, csrf: false });
      setCsrfToken(result.csrf_token);
      window.location.assign(destination(mode));
    } catch (failure) {
      if (!(failure instanceof ApiError)) throw failure;
      error.textContent = failureText(mode, failure);
      submit.disabled = false;
      input.select();
    }
  });
  return { form, input };
}

function render() {
  document.title = `${S.login.title} · ${S.common.brand}`;
  const main = document.getElementById("main");
  const panelId = uid("login-panel");
  const panel = el("div", { id: panelId, role: "tabpanel" });
  const tabs = MODES.map((mode) => el("button", {
    type: "button", role: "tab", id: uid("login-tab"), "aria-controls": panelId,
  }, mode.tab));
  const select = (index, focus) => {
    tabs.forEach((tab, i) => {
      tab.setAttribute("aria-selected", String(i === index));
      tab.setAttribute("tabindex", i === index ? "0" : "-1");
    });
    panel.setAttribute("aria-labelledby", tabs[index].id);
    const { form, input } = buildForm(MODES[index]);
    clear(panel).append(form);
    if (focus) tabs[index].focus();
    else input.focus();
  };
  tabs.forEach((tab, index) => {
    tab.addEventListener("click", () => select(index, true));
    tab.addEventListener("keydown", (event) => {
      if (event.key !== "ArrowRight" && event.key !== "ArrowLeft") return;
      event.preventDefault();
      select((index + (event.key === "ArrowRight" ? 1 : MODES.length - 1)) % MODES.length, true);
    });
  });
  clear(main).append(el("div", { class: "card" },
    el("h1", {}, S.login.heading),
    el("div", { class: "segmented", role: "tablist", "aria-label": S.login.tabsLabel }, ...tabs),
    panel));
  select(wantsAdmin ? 1 : 0, false);
}

render();
