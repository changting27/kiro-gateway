// Shared helpers for every page: DOM building, the JSON API client,
// formatting, toasts, charts, copy fields, inline confirmations, device
// login polling and the sidebar shell. Text reaches the DOM only through
// textContent, text nodes and setAttribute on the attributes listed below.
import { S } from "./strings.js";

const SVG_NS = "http://www.w3.org/2000/svg";
const POLL_INTERVAL_MS = 3000;
const TOAST_MS = 5000;
const YEAR_HIDDEN_WITHIN_DAYS = 60;
const SECONDS_PER_DAY = 86400;
const ALLOWED_ATTRS = new Set([
  "autocomplete", "checked", "class", "colspan", "datetime", "disabled", "for", "hidden",
  "href", "id", "inputmode", "lang", "max", "maxlength", "min", "name", "open", "placeholder",
  "readonly", "rel", "required", "role", "selected", "spellcheck", "step", "tabindex",
  "target", "title", "type", "value",
]);
const ALLOWED_SVG_ATTRS = new Set([
  "class", "cx", "cy", "focusable", "height", "preserveAspectRatio", "r", "role", "rx",
  "stroke-dasharray", "transform", "viewBox", "width", "x", "y",
]);

let uidCounter = 0;
let csrf = null;
let sessionPromise = null;
let loginReturn = null;
let toastTimer = null;
// Device flow panels that are polling, by storage key (one per flow)
const livePanels = new Map();
// The sidebar links of the page shell by section id (set by buildShell)
let navLinks = null;

/** Fill {name} placeholders of a template. */
export function fmt(template, values = {}) {
  return String(template).replace(/\{(\w+)\}/g, (match, key) =>
    Object.prototype.hasOwnProperty.call(values, key) ? String(values[key]) : match);
}

/** A unique element id. */
export function uid(prefix) {
  uidCounter += 1;
  return `${prefix}-${uidCounter}`;
}

/**
 * The one rule for a same-origin path: it starts with a single "/" and holds
 * no backslash ("/\\host" is another host) and no control character (browsers
 * drop tab and newline, so "/\t/host" would become "//host").
 */
export function samePath(value) {
  return typeof value === "string" && value.startsWith("/") && !value.startsWith("//")
    && !value.includes("\\") && !/[\u0000-\u001f\u007f]/.test(value);
}

/** Only same-origin paths, fragments and https URLs may become links. */
export function safeHref(value) {
  const text = String(value);
  if (text.startsWith("#") || samePath(text)) return text;
  return /^https:\/\/[^\s]+$/i.test(text) ? text : null;
}

function appendChildren(node, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

function setAttrs(node, attrs, allowed) {
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "on") {
      for (const [type, handler] of Object.entries(value)) node.addEventListener(type, handler);
      continue;
    }
    if (key === "text") {
      node.textContent = String(value);
      continue;
    }
    if (!allowed.has(key) && !key.startsWith("aria-") && !key.startsWith("data-")) {
      throw new Error(`Attribute not allowed: ${key}`);
    }
    let text = value === true ? "" : String(value);
    if (key === "href") {
      text = safeHref(text);
      if (text === null) continue;
    }
    node.setAttribute(key, text);
  }
}

/**
 * Build an element. attrs holds attributes from the allow-list, plus
 * "text" (textContent) and "on" ({event: handler}).
 */
export function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  setAttrs(node, attrs, ALLOWED_ATTRS);
  appendChildren(node, children);
  return node;
}

/** Build an SVG element with createElementNS. */
export function svg(tag, attrs, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  setAttrs(node, attrs, ALLOWED_SVG_ATTRS);
  appendChildren(node, children);
  return node;
}

/** Remove every child of a node. */
export function clear(node) {
  node.replaceChildren();
  return node;
}

// --- API ---

export class ApiError extends Error {
  constructor(status, code, message, retryAfter) {
    super(message);
    this.status = status;
    this.code = code;
    this.retryAfter = retryAfter;
  }
}

const UNKNOWN_FIELD = "(unknown field)";
const FIELD_PATH = /^[\w.]*(?:\(unknown field\))?$/;

function own(object, key) {
  return Object.prototype.hasOwnProperty.call(object, key);
}

/** A known service message, also with a " (detail)" or ": detail" tail. */
function knownMessage(message) {
  const { messages } = S.errors;
  const candidates = [message, message.replace(/ \([^()]*\)$/, ""), message.split(": ")[0]];
  const hit = candidates.find((text) => own(messages, text));
  return hit === undefined ? null : messages[hit];
}

/** "<field>: <reason>" (kiro/exceptions.py and the routes) in Chinese, or null. */
function fieldMessage(message) {
  const at = message.indexOf(": ");
  const name = message.slice(0, at);
  if (at <= 0 || !FIELD_PATH.test(name)) return null;
  const { fields, reasons } = S.errors;
  const field = own(fields, name) ? fields[name] : name.replace(UNKNOWN_FIELD, fields[UNKNOWN_FIELD]);
  const reason = message.slice(at + 2);
  const number = /-?\d+(?:\.\d+)?/.exec(reason);
  const template = number ? reason.replace(number[0], "{n}") : null;
  let text = null;
  if (own(reasons, reason)) text = reasons[reason];
  else if (template && own(reasons, template)) text = fmt(reasons[template], { n: number[0] });
  return text ? fmt(S.errors.invalidField, { field, reason: text }) : fmt(S.errors.invalidFieldGeneric, { field });
}

/** The Chinese text for a server error code; never the server's English message. */
export function errorText(status, code, message) {
  if (code === "invalid_input") {
    const text = String(message || "");
    return knownMessage(text) || fieldMessage(text) || S.errors.invalid_input;
  }
  if (code && own(S.errors, code) && typeof S.errors[code] === "string") {
    return S.errors[code];
  }
  return fmt(S.errors.unknown, { status });
}

/** Where a signed-out page goes: /login?next=<path>, when the path is local. */
export function loginUrl(next) {
  const safe = safeNext(next);
  return safe ? `/login?next=${encodeURIComponent(safe)}` : "/login";
}

/** The path itself when it is a same-origin path (samePath), else null. */
export function safeNext(next) {
  return samePath(next) ? next : null;
}

/** On a page that needs a session, a login_required error goes to the login page. */
export function setLoginReturn(path) {
  loginReturn = path;
}

/** Remember the CSRF token a login or redemption returned. */
export function setCsrfToken(token) {
  csrf = token;
  sessionPromise = null;
}

/** GET /api/session once per page (cached); rejects with ApiError when signed out. */
export function getSession() {
  if (!sessionPromise) {
    sessionPromise = api("/api/session", { quiet: true }).then((session) => {
      csrf = session.csrf_token;
      return session;
    });
    sessionPromise.catch(() => { sessionPromise = null; });
  }
  return sessionPromise;
}

async function csrfToken() {
  if (csrf) return csrf;
  try {
    await getSession();
  } catch (error) {
    return null;
  }
  return csrf;
}

/**
 * Call a platform JSON API. Writes send X-CSRF-Token unless csrf is false
 * (sign-in and invite redemption, which have no session yet). Errors
 * become ApiError and, unless quiet, a toast.
 */
export async function api(path, { method = "GET", body, quiet = false, csrf: sendCsrf = method !== "GET" } = {}) {
  const headers = { Accept: "application/json" };
  const init = { method, headers, credentials: "same-origin", cache: "no-store" };
  if (body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  if (sendCsrf) {
    const token = await csrfToken();
    if (token) headers["X-CSRF-Token"] = token;
  }
  let response;
  try {
    response = await fetch(path, init);
  } catch (error) {
    const failure = new ApiError(0, "network", S.errors.network);
    if (!quiet) toast(failure.message, "error");
    throw failure;
  }
  if (response.status === 204) return null;
  let data = null;
  try {
    data = await response.json();
  } catch (error) {
    data = null;
  }
  if (response.ok) return data;
  const code = data && typeof data.error === "string" ? data.error : null;
  const message = data && typeof data.message === "string" ? data.message : "";
  const retry = Number.parseInt(response.headers.get("Retry-After") || "", 10);
  const failure = new ApiError(
    response.status, code, errorText(response.status, code, message),
    Number.isFinite(retry) ? retry : null,
  );
  if (code === "login_required" && loginReturn) {
    window.location.assign(loginUrl(loginReturn));
  } else if (!quiet) {
    toast(failure.message, "error");
  }
  throw failure;
}

/** End the session and go to the login page. */
export async function logout() {
  try {
    await api("/api/logout", { method: "POST", quiet: true });
  } catch (error) {
    // Already signed out: the login page is the right place either way.
  }
  window.location.assign("/login");
}

/** Show a short message in the page's aria-live toast region. */
export function toast(message, kind = "info") {
  const region = document.getElementById("toast");
  if (!region) return;
  region.textContent = message;
  region.setAttribute("data-kind", kind);
  region.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => region.classList.remove("show"), TOAST_MS);
}

// --- Formatting (dates in the browser's time zone; reset dates in UTC) ---

const NUMBER = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 });

/** Credits with up to 1 decimal and thousands separators, e.g. 1,840 or 4.2. */
export function formatCredits(n) {
  const value = Number(n);
  return NUMBER.format(Number.isFinite(value) ? value : 0);
}

function calendarDate(ts, utc) {
  const date = new Date(Number(ts) * 1000);
  const now = new Date();
  const year = (value) => (utc ? value.getUTCFullYear() : value.getFullYear());
  const far = Math.abs(now.getTime() - date.getTime()) > YEAR_HIDDEN_WITHIN_DAYS * SECONDS_PER_DAY * 1000;
  const values = utc
    ? { y: date.getUTCFullYear(), m: date.getUTCMonth() + 1, d: date.getUTCDate() }
    : { y: date.getFullYear(), m: date.getMonth() + 1, d: date.getDate() };
  return fmt(far && values.y !== year(now) ? S.common.dateWithYear : S.common.date, values);
}

/** "12 月 2 日"; the year is added for dates far from today in another year. */
export function formatDate(ts) {
  return calendarDate(ts, false);
}

/**
 * formatDate for a reset time (a UTC month start, or Kiro's reset plus a
 * grace period): the UTC day, so it reads the same in every time zone.
 */
export function formatResetDate(ts) {
  return calendarDate(ts, true);
}

/** "2 分钟前", "3 小时前", "2 天前", then the date. */
export function formatRelative(ts) {
  const seconds = Date.now() / 1000 - Number(ts);
  if (seconds < 60) return S.common.justNow;
  if (seconds < 3600) return fmt(S.common.minutesAgo, { n: Math.floor(seconds / 60) });
  if (seconds < SECONDS_PER_DAY) return fmt(S.common.hoursAgo, { n: Math.floor(seconds / 3600) });
  if (seconds < 7 * SECONDS_PER_DAY) return fmt(S.common.daysAgo, { n: Math.floor(seconds / SECONDS_PER_DAY) });
  return formatDate(ts);
}

/** "今天 14:02", "昨天 13:47" or "12 月 2 日 09:15". */
export function formatTime(ts) {
  const date = new Date(Number(ts) * 1000);
  const time = `${String(date.getHours()).padStart(2, "0")}:${String(date.getMinutes()).padStart(2, "0")}`;
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const start = new Date(date.getTime());
  start.setHours(0, 0, 0, 0);
  const days = Math.round((today.getTime() - start.getTime()) / (SECONDS_PER_DAY * 1000));
  const day = days === 0 ? S.common.today : days === 1 ? S.common.yesterday : formatDate(ts);
  return fmt(S.common.dayTime, { day, time });
}

/** "12 月" for the server's UTC period "2026-12". */
export function monthLabel(period) {
  return fmt(S.common.month, { m: Number.parseInt(String(period).slice(5, 7), 10) });
}

/** The period and the `count - 1` months before it, newest first ("YYYY-MM"). */
export function recentPeriods(period, count) {
  let year = Number.parseInt(String(period).slice(0, 4), 10);
  let month = Number.parseInt(String(period).slice(5, 7), 10);
  const result = [];
  for (let i = 0; i < count; i += 1) {
    result.push(`${year}-${String(month).padStart(2, "0")}`);
    month -= 1;
    if (month === 0) { month = 12; year -= 1; }
  }
  return result;
}

/** "M 月 D 日" for a UTC "YYYY-MM-DD" day key (no time zone shift). */
export function dayLabel(day) {
  const [, m, d] = String(day).split("-").map((part) => Number.parseInt(part, 10));
  return fmt(S.common.date, { m, d });
}

// --- Charts ---

function clampFraction(fraction) {
  const value = Number(fraction);
  return Number.isFinite(value) ? Math.min(Math.max(value, 0), 1) : 0;
}

/** The usage ring: a track and an arc for the used fraction (0..1). */
export function ringSvg(fraction, label) {
  const radius = 52;
  const length = 2 * Math.PI * radius;
  const used = clampFraction(fraction);
  const ring = svg("svg", { class: "ring", viewBox: "0 0 120 120", role: "img", "aria-label": label || null, focusable: "false" });
  ring.append(svg("circle", { class: "ring-track", cx: 60, cy: 60, r: radius }));
  if (used > 0) {
    ring.append(svg("circle", {
      class: Number(fraction) >= 1 ? "ring-fill over" : "ring-fill",
      cx: 60, cy: 60, r: radius,
      "stroke-dasharray": `${(length * used).toFixed(2)} ${length.toFixed(2)}`,
      transform: "rotate(-90 60 60)",
    }));
  }
  return ring;
}

/** A thin progress bar for a fraction (0..1). */
export function progressBar(fraction, label) {
  const bar = svg("svg", { class: "bar", viewBox: "0 0 100 4", preserveAspectRatio: "none", role: "img", "aria-label": label, focusable: "false" });
  bar.append(svg("rect", { class: "bar-track", width: 100, height: 4, rx: 2 }));
  const used = clampFraction(fraction);
  if (used > 0) {
    bar.append(svg("rect", { class: Number(fraction) >= 1 ? "bar-fill over" : "bar-fill", width: (used * 100).toFixed(2), height: 4, rx: 2 }));
  }
  return bar;
}

/** A daily bar chart for [[day, credits]]; each bar has a hover title. */
export function barChart(daily, className) {
  const values = daily.map(([, credits]) => Math.max(Number(credits) || 0, 0));
  const max = Math.max(...values, 0);
  const total = values.reduce((sum, value) => sum + value, 0);
  const label = fmt(S.common.chartLabel, { days: daily.length, total: formatCredits(total), max: formatCredits(max) });
  const height = 40;
  const chart = svg("svg", {
    class: `chart ${className || ""}`.trim(), viewBox: `0 0 ${daily.length * 10} ${height}`,
    preserveAspectRatio: "none", role: "img", "aria-label": label, focusable: "false",
  });
  daily.forEach(([day, credits], index) => {
    const barHeight = max > 0 ? Math.max((values[index] / max) * height, values[index] > 0 ? 1.5 : 0) : 0;
    const shown = Math.max(barHeight, 0.75);
    chart.append(svg("rect", {
      class: values[index] > 0 ? "chart-bar" : "chart-bar empty",
      x: index * 10 + 1.5, y: (height - shown).toFixed(2), width: 7, height: shown.toFixed(2),
    }, svg("title", { text: fmt(S.common.chartDay, { date: dayLabel(day), credits: formatCredits(credits) }) })));
  });
  return chart;
}

// --- Controls ---

/** A pill button: kind is "primary", "secondary", "plain" or "danger". */
export function button(label, { kind = "secondary", onClick, type = "button", attrs = {} } = {}) {
  return el("button", { type, class: `btn ${kind}`, ...attrs, on: onClick ? { click: onClick } : undefined }, label);
}

/** Run an async action with the button disabled; errors were already toasted by api(). */
export async function busy(control, action) {
  control.disabled = true;
  try {
    return await action();
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return undefined;
  } finally {
    control.disabled = false;
  }
}

/** A labelled switch (a checkbox with role="switch"). */
export function switchControl(label, checked, onChange) {
  const input = el("input", { type: "checkbox", role: "switch", class: "switch-input", checked: checked || null });
  input.addEventListener("change", () => onChange(input.checked, input));
  return el("label", { class: "switch" }, el("span", { class: "switch-label" }, label), input,
    el("span", { class: "switch-track", "aria-hidden": "true" }));
}

/** A labelled form field around an input or select. */
export function field(label, control, hint) {
  const id = control.id || uid("field");
  control.setAttribute("id", id);
  const hintNode = hint ? el("p", { class: "hint", id: `${id}-hint` }, hint) : null;
  if (hintNode) control.setAttribute("aria-describedby", hintNode.id);
  return el("div", { class: "field" }, el("label", { for: id }, label), control, hintNode);
}

/** A status dot: kind is green, orange, red or grey. */
export function dot(kind) {
  return el("span", { class: `dot ${kind}`, "aria-hidden": "true" });
}

/** A read-only monospace field with a copy button. */
export function copyField(value, label) {
  const input = el("input", { type: "text", class: "mono-field", readonly: true, value, "aria-label": label, spellcheck: "false", autocomplete: "off" });
  const copy = button(S.common.copy, {
    onClick: async () => {
      try {
        if (!navigator.clipboard) throw new Error("Clipboard unavailable");
        await navigator.clipboard.writeText(value);
        toast(S.common.copied);
      } catch (error) {
        input.focus();
        input.select();
        toast(S.common.copyFailed);
      }
    },
  });
  return el("div", { class: "copy-field" }, input, copy);
}

/** The block that shows a new key once. */
export function keyBlock(key) {
  return el("div", { class: "key-block" },
    el("p", { class: "label" }, S.key.newKeyLabel),
    copyField(key, S.key.newKeyLabel),
    el("p", { class: "hint" }, S.key.shownOnce));
}

/**
 * A button that asks inline before a destructive action. The question
 * appears in `slot`; cancelling returns focus to the button.
 */
export function confirmButton(label, slot, { message, confirmText, onConfirm, kind = "danger" }) {
  const trigger = button(label, { kind });
  trigger.addEventListener("click", () => {
    const messageId = uid("confirm");
    const cancel = button(S.common.cancel, { kind: "secondary" });
    const yes = button(confirmText, { kind: "danger-fill" });
    const close = () => { clear(slot); trigger.focus(); };
    cancel.addEventListener("click", close);
    yes.addEventListener("click", () => busy(yes, async () => {
      await onConfirm();
      clear(slot);
    }));
    clear(slot).append(el("div", { class: "confirm", role: "group", "aria-labelledby": messageId },
      el("p", { id: messageId }, message), el("div", { class: "actions" }, cancel, yes)));
    cancel.focus();
  });
  return trigger;
}

// --- Per-tab memory (device flow ids only; never keys or tokens) ---

export function remember(key, value) {
  try {
    if (value === null) window.sessionStorage.removeItem(key);
    else window.sessionStorage.setItem(key, value);
  } catch (error) {
    // Storage blocked: a reload then starts a new login instead of resuming.
  }
}

export function recall(key) {
  try {
    return window.sessionStorage.getItem(key);
  } catch (error) {
    return null;
  }
}

// --- Device login polling ---

/**
 * Poll a device flow every 3 s while the page is visible. Stops on a
 * terminal state, when onError returns false, or when stop() is called;
 * pauses while the page is hidden and polls at once when it is shown.
 */
export function pollFlow(load, onUpdate, onError) {
  let timer = null;
  let stopped = false;
  let inFlight = false;
  const onVisibility = () => {
    if (document.visibilityState === "visible") {
      schedule(0);
    } else if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };
  function stop() {
    stopped = true;
    if (timer !== null) clearTimeout(timer);
    timer = null;
    document.removeEventListener("visibilitychange", onVisibility);
  }
  function schedule(delay) {
    if (stopped || timer !== null || inFlight || document.visibilityState !== "visible") return;
    timer = setTimeout(tick, delay);
  }
  async function tick() {
    timer = null;
    if (stopped || document.visibilityState !== "visible") return;
    inFlight = true;
    let flow;
    try {
      flow = await load();
    } catch (error) {
      inFlight = false;
      if (stopped) return;
      if (onError && onError(error) === false) stop();
      else schedule(POLL_INTERVAL_MS);
      return;
    }
    inFlight = false;
    if (stopped) return;
    onUpdate(flow);
    if (flow.state === "pending") schedule(POLL_INTERVAL_MS);
    else stop();
  }
  document.addEventListener("visibilitychange", onVisibility);
  schedule(POLL_INTERVAL_MS);
  return stop;
}

/** Whole minutes until a flow's code expires (at least 1 while pending). */
export function minutesLeft(expiresAt) {
  return Math.max(1, Math.ceil((Number(expiresAt) - Date.now() / 1000) / 60));
}

/** Why a finished flow did not succeed, in words. */
export function flowEndMessage(flow) {
  if (flow.state === "expired") return S.flow.expired;
  if (flow.state === "cancelled") return S.flow.cancelled;
  const known = flow.error && Object.prototype.hasOwnProperty.call(S.flow.errors, flow.error);
  const reason = known ? S.flow.errors[flow.error] : fmt(S.flow.errors.unknown, { code: flow.error || "-" });
  return fmt(S.flow.failed, { reason });
}

/**
 * The AWS device login block: user code, the AWS link, a countdown and the
 * end state. texts: {instructions, openAws, waiting, restart}. start()
 * returns a new flow, poll(id) the current one, cancel(id) (optional) ends
 * it; onDone(flow) runs on success. The flow id is kept in sessionStorage
 * under storageKey so a reload resumes the same login. One panel polls a
 * storage key at a time: a panel that starts following a flow stops the
 * one that followed it before, and renderSection stops the panels it removes.
 */
export function deviceFlowPanel({ texts, start, poll, cancel, onDone, storageKey, showInstructions = true }) {
  const node = el("div", { class: "flow" });
  let stopPoll = null;
  let ticker = null;
  let shownId = null;
  let status = null;

  const halt = () => {
    if (stopPoll) stopPoll();
    stopPoll = null;
    clearInterval(ticker);
    ticker = null;
    if (livePanels.get(storageKey) === panel) livePanels.delete(storageKey);
  };
  const showEnd = (message) => {
    halt();
    shownId = null;
    remember(storageKey, null);
    const restart = button(texts.restart, { kind: "primary", onClick: () => begin() });
    clear(node).append(el("p", { class: "flow-end", role: "alert" }, message), el("div", { class: "actions center" }, restart));
  };
  const renderPending = (flow) => {
    if (shownId === flow.id) return;
    shownId = flow.id;
    status = el("p", { class: "flow-status", role: "status" });
    const link = el("a", {
      class: "btn primary wide", href: flow.verification_uri_complete || flow.verification_uri,
      target: "_blank", rel: "noopener noreferrer",
    }, texts.openAws);
    const parts = [];
    if (showInstructions) parts.push(el("p", { class: "secondary center" }, texts.instructions));
    parts.push(el("p", { class: "user-code", "aria-label": `${S.flow.codeLabel} ${flow.user_code}` }, flow.user_code), link, status);
    if (cancel) {
      parts.push(el("div", { class: "actions center" }, button(S.flow.cancel, {
        kind: "plain",
        onClick: async () => {
          try {
            await cancel(flow.id);
            showEnd(S.flow.cancelled);
          } catch (error) {
            if (!(error instanceof ApiError)) throw error;
          }
        },
      })));
    }
    clear(node).append(...parts);
  };
  const tickStatus = (flow) => {
    if (status) status.replaceChildren(el("span", { class: "spinner", "aria-hidden": "true" }), fmt(texts.waiting, { minutes: minutesLeft(flow.expires_at) }));
  };
  const update = (flow) => {
    if (flow.state === "pending") {
      renderPending(flow);
      tickStatus(flow);
      clearInterval(ticker);
      ticker = setInterval(() => tickStatus(flow), 1000);
    } else if (flow.state === "succeeded") {
      halt();
      remember(storageKey, null);
      onDone(flow);
    } else {
      showEnd(flowEndMessage(flow));
    }
  };
  const onPollError = (error) => {
    if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
      showEnd(error.message);
      return false;
    }
    return true;
  };
  const follow = (flow) => {
    halt();
    const other = livePanels.get(storageKey);
    if (other) other.stop();
    livePanels.set(storageKey, panel);
    remember(storageKey, flow.id);
    update(flow);
    if (flow.state === "pending") stopPoll = pollFlow(() => poll(flow.id), update, onPollError);
  };
  const resume = async () => {
    const id = recall(storageKey);
    if (!id) return false;
    try {
      const flow = await poll(id);
      if (flow.state === "pending") {
        follow(flow);
        return true;
      }
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
    }
    remember(storageKey, null);
    return false;
  };
  async function begin() {
    halt();
    if (await resume()) return;
    clear(node).append(el("p", { class: "secondary center" }, S.common.loading));
    try {
      follow(await start());
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      showEnd(error.message);
    }
  }
  const panel = { node, begin, resume, stop: halt };
  return panel;
}

/** Stop the device flow panels shown inside a node (its content is being replaced). */
function stopPanelsIn(container) {
  for (const panel of [...livePanels.values()]) {
    if (container.contains(panel.node)) panel.stop();
  }
}

// --- Page shell (sidebar) ---

/**
 * Build the sidebar and route by location.hash. items: [{id, label}];
 * onSelect(id, userNavigated) renders the section.
 */
export function buildShell({ who, items, onSelect }) {
  const shell = document.querySelector(".shell");
  const sidebar = document.getElementById("sidebar");
  const menuButton = document.getElementById("menu-button");
  document.getElementById("topbar-brand").textContent = S.common.brand;
  menuButton.replaceChildren(el("span", { class: "menu-icon", "aria-hidden": "true" }), el("span", { class: "menu-text" }, S.common.menu));
  sidebar.setAttribute("aria-label", S.common.navLabel);
  const links = new Map();
  navLinks = links;
  const list = el("ul", { class: "nav-list" });
  for (const item of items) {
    const link = el("a", { class: "nav-item", href: `#${item.id}` }, item.label);
    links.set(item.id, link);
    list.append(el("li", {}, link));
  }
  const logoutButton = el("button", { type: "button", class: "nav-item logout", on: { click: () => logout() } }, S.common.logout);
  sidebar.replaceChildren(el("p", { class: "brand" }, S.common.brand), el("p", { class: "who" }, who), list, logoutButton);
  const setOpen = (open) => {
    shell.classList.toggle("nav-open", open);
    menuButton.setAttribute("aria-expanded", String(open));
  };
  menuButton.addEventListener("click", () => setOpen(!shell.classList.contains("nav-open")));
  sidebar.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && shell.classList.contains("nav-open")) {
      setOpen(false);
      menuButton.focus();
    }
  });
  sidebar.addEventListener("click", (event) => {
    if (event.target instanceof Element && event.target.closest("a")) setOpen(false);
  });
  const route = (userNavigated) => {
    const wanted = window.location.hash.slice(1);
    const current = items.some((item) => item.id === wanted) ? wanted : items[0].id;
    markNav(current);
    onSelect(current, userNavigated);
  };
  window.addEventListener("hashchange", () => route(true));
  route(false);
}

/** Mark one section's sidebar link as the current page. */
function markNav(id) {
  for (const [key, link] of navLinks || []) {
    if (key === id) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

/** Replace the main area with a titled section; focus the title after a user navigation. */
export function renderSection(title, userNavigated, ...content) {
  const main = document.getElementById("main");
  stopPanelsIn(main);
  const heading = el("h1", { tabindex: "-1" }, title);
  clear(main).append(heading);
  appendChildren(main, content);
  if (userNavigated) heading.focus();
  return main;
}

/**
 * Show one section of a page at a time. show(id, userNavigated) loads
 * sections[id]() ({title, nodes}) and renders it unless another show()
 * started meanwhile (a failed load was already toasted by api());
 * refresh() redraws the section the user is on, the one last asked for,
 * even while it is still loading (a user navigation still focuses its
 * heading). render(id, content) draws content the page already has, such as
 * a key shown only once: a show() still loading is dropped, and the sidebar
 * and the address move to id without a hashchange.
 */
export function sectionRouter(sections) {
  let token = 0;
  let current = null;
  // The last show() was a user navigation that has not been drawn yet
  let focusPending = false;
  async function show(id, userNavigated) {
    token += 1;
    const mine = token;
    current = id;
    focusPending = userNavigated;
    let content;
    try {
      content = await sections[id]();
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      return;
    }
    if (mine !== token) return;
    focusPending = false;
    renderSection(content.title, userNavigated, ...content.nodes);
  }
  const refresh = () => {
    if (current) show(current, focusPending);
  };
  const render = (id, content) => {
    token += 1;
    current = id;
    focusPending = false;
    markNav(id);
    if (navLinks && window.location.hash.slice(1) !== id) window.history.replaceState(null, "", `#${id}`);
    renderSection(content.title, false, ...content.nodes);
  };
  return { show, refresh, render };
}

/** Replace the main area of a single-card page (sign-in, invite, join); focus its heading. */
export function card(...children) {
  const node = el("div", { class: "card" }, ...children);
  clear(document.getElementById("main")).append(node);
  const heading = node.querySelector("h1");
  if (heading) heading.focus();
  return node;
}

/** A grouped inset list with an optional small header. */
export function group(header, ...rows) {
  const id = header ? uid("group") : null;
  return el("section", { class: "group-section", "aria-labelledby": id },
    header ? el("h2", { class: "group-header", id }, header) : null,
    el("div", { class: "group" }, ...rows));
}

/** One row of a grouped list. */
export function row(...children) {
  return el("div", { class: "row" }, ...children);
}

/** The muted line a list shows when it has nothing. */
export function emptyRow(text) {
  return el("div", { class: "row empty" }, el("span", { class: "secondary" }, text));
}
