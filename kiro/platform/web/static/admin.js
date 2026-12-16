// Admin console: overview, accounts, members, usage, audit and settings.
// Every section loads its data from /api/admin/... and redraws itself
// after a change; open rows stay open.
import { S } from "./strings.js";
import {
  ApiError, api, barChart, buildShell, busy, button, clear, confirmButton, copyField,
  deviceFlowPanel, dot, el, emptyRow, field, fmt, formatCredits, formatResetDate, formatTime,
  getSession, group, monthLabel, progressBar, recentPeriods, row, sectionRouter,
  setLoginReturn, switchControl, toast, uid,
} from "./common.js";

const PAGE_SIZE = 50;
const MAX_CONCURRENCY = 64;
// Used only when GET /api/admin/settings fails; the PLATFORM_DEFAULT_CONCURRENCY default
const FALLBACK_DEFAULT_CONCURRENCY = 24;
const GATEWAY_SOURCES = new Set(["admin_login", "owner_login"]);
const STATUS_DOTS = {
  healthy: "green", blocked: "orange", overage_unknown: "orange", exhausted: "red",
  overage_blocked: "red", reauth_needed: "red", paused: "grey", uninitialized: "grey",
};

const openRows = new Set();

/** Redraw the current section in place (after a change). */
function refresh() {
  router.refresh();
}

/** A <details> row that remembers whether it is open across redraws. */
function detailsRow(key, summaryChildren, panelChildren) {
  const details = el("details", { class: "row-details", open: openRows.has(key) || null },
    el("summary", { class: "row" }, ...summaryChildren, el("span", { class: "chevron", "aria-hidden": "true" })),
    el("div", { class: "row-panel" }, ...panelChildren));
  details.addEventListener("toggle", () => {
    if (details.open) openRows.add(key);
    else openRows.delete(key);
  });
  return details;
}

/** The read-only invite link with a copy button and the 24 h note. */
function inviteResult(url, intro) {
  const absolute = new URL(url, window.location.origin).href;
  return el("div", { class: "key-block" },
    intro ? el("p", { class: "label" }, intro) : null,
    copyField(absolute, S.admin.invite.label),
    el("p", { class: "hint" }, S.admin.invite.note));
}

/** A modal sheet; returns {dialog, body, close}. */
function sheet(titleText, onClose) {
  const titleId = uid("sheet");
  const body = el("div", { class: "sheet-body" });
  const closeButton = button(S.common.close, { kind: "plain" });
  const dialog = el("dialog", { class: "sheet", "aria-labelledby": titleId },
    el("div", { class: "sheet-head" }, el("h2", { id: titleId }, titleText), closeButton), body);
  const close = () => dialog.close();
  closeButton.addEventListener("click", close);
  dialog.addEventListener("close", () => {
    dialog.remove();
    if (onClose) onClose();
  });
  document.body.append(dialog);
  dialog.showModal();
  return { dialog, body, close };
}

/** Parse a credits field: "" -> null when allowed, else a finite number >= min. */
function parseCredits(text, { allowEmpty = false, min = 0, exclusive = false } = {}) {
  const trimmed = String(text).trim();
  if (trimmed === "") return allowEmpty ? { value: null } : { error: true };
  const value = Number(trimmed);
  if (!Number.isFinite(value) || value < min || (exclusive && value === min)) return { error: true };
  return { value };
}

function parseConcurrency(text) {
  const value = Number(String(text).trim());
  return Number.isInteger(value) && value >= 1 && value <= MAX_CONCURRENCY ? { value } : { error: true };
}

// --- Account status ---

function accountName(item) {
  return item.name || S.admin.accounts.unnamed;
}

/** Dot colour and the text shown instead of (or next to) the usage bar. */
function accountState(item) {
  if (item.status === "healthy") {
    return { color: item.reauth_prompt ? "orange" : "green", text: item.reauth_prompt ? S.admin.accounts.reauthSoon : null };
  }
  if (item.status === "exhausted" && item.recovers_at) {
    return { color: "red", text: fmt(S.admin.accounts.recovers, { date: formatResetDate(item.recovers_at) }) };
  }
  return { color: STATUS_DOTS[item.status] || "grey", text: S.admin.status[item.status] || item.status };
}

function usageNodes(item) {
  if (!item.usage || item.usage.current === null || item.usage.current === undefined) {
    return [el("span", {}, S.admin.accounts.usageUnknown)];
  }
  const { current, limit } = item.usage;
  const text = fmt(S.admin.accounts.usage, { current: formatCredits(current), limit: limit ? formatCredits(limit) : "-" });
  const nodes = [el("span", { class: "num" }, text)];
  if (limit) nodes.push(progressBar(current / limit, text));
  return nodes;
}

/** The summary part of an account row: dot, name, owner, usage or status. */
function accountSummary(item) {
  const state = accountState(item);
  const showUsage = item.status === "healthy";
  return [
    el("span", { class: "row-main" }, dot(state.color),
      el("span", { class: "stack" }, el("span", { class: "title" }, accountName(item)),
        item.owner ? el("span", { class: "row-meta" }, fmt(S.admin.accounts.owner, { name: item.owner.name })) : null)),
    el("span", { class: "row-side" },
      state.text ? el("span", {}, state.text) : null,
      ...(showUsage ? usageNodes(item) : [])),
  ];
}

// --- Overview ---

async function overviewSection() {
  const [overview, settings, accounts] = await Promise.all([
    api("/api/admin/overview"),
    api("/api/admin/settings"),
    api("/api/admin/accounts", { quiet: true }).catch((error) => {
      if (!(error instanceof ApiError)) throw error;
      return { items: [] };
    }),
  ]);
  const tile = (label, value) => el("div", { class: "tile" },
    el("span", { class: "tile-label" }, label), el("b", { class: "tile-value" }, value));
  const pool = accounts.items.length
    ? accounts.items.map((item) => row(...accountSummary(item)))
    : [emptyRow(S.admin.overview.empty)];
  return {
    title: S.admin.overview.heading,
    nodes: [
      el("p", { class: "subtitle" }, fmt(S.admin.overview.period, { month: monthLabel(overview.period), date: formatResetDate(overview.resets_at) })),
      settings.team_mode && overview.debug_logging
        ? el("div", { class: "banner red", role: "alert" }, dot("red"), S.admin.overview.debugBanner) : null,
      el("div", { class: "tiles" },
        tile(S.admin.overview.available, fmt(S.admin.overview.ratio, { a: overview.accounts_available, b: overview.accounts_total })),
        tile(S.admin.overview.used, formatCredits(overview.credits_this_month)),
        tile(S.admin.overview.active, String(overview.active_members))),
      group(S.admin.overview.pool, ...pool),
    ].filter(Boolean),
  };
}

// --- Accounts ---

/**
 * A form with a save button; one field sits on one line with the button,
 * more fields stack. onSubmit returns an error text or nothing.
 */
function inlineForm(fields, saveLabel, onSubmit) {
  const save = el("button", { type: "submit", class: "btn primary" }, saveLabel);
  const error = el("p", { class: "form-error", role: "alert" });
  const form = el("form", { class: fields.length > 1 ? "inline-form stacked" : "inline-form" }, ...fields, save, error);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    error.textContent = "";
    busy(save, async () => {
      const message = await onSubmit();
      if (typeof message === "string") error.textContent = message;
    });
  });
  return form;
}

async function patchAccount(item, body) {
  await api(`/api/admin/accounts/${item.id}`, { method: "PATCH", body });
  toast(S.admin.accounts.saved);
  refresh();
}

function adminFlowPanel(storageKey, startRequest, onDone) {
  return deviceFlowPanel({
    texts: { instructions: S.flow.instructions, openAws: S.flow.openAws, waiting: S.flow.waiting, restart: S.flow.restart },
    start: startRequest,
    poll: (id) => api(`/api/admin/flows/${encodeURIComponent(id)}`, { quiet: true }),
    cancel: (id) => api(`/api/admin/flows/${encodeURIComponent(id)}/cancel`, { method: "POST" }),
    onDone,
    storageKey,
  });
}

function accountPanel(item) {
  const slot = el("div");
  const flowArea = el("div");
  const nameInput = el("input", { type: "text", value: item.name || "", maxlength: 64, autocomplete: "off" });
  const rename = inlineForm([field(S.admin.accounts.nameLabel, nameInput)], S.admin.accounts.rename, async () => {
    const name = nameInput.value.trim();
    await patchAccount(item, { name: name === "" ? null : name });
  });
  const capInput = el("input", {
    type: "number", min: 0, step: "any", inputmode: "decimal",
    value: item.share_cap === null ? "" : String(item.share_cap),
  });
  const cap = inlineForm([field(S.admin.accounts.shareCapLabel, capInput, S.admin.accounts.shareCapHint)],
    S.admin.accounts.shareCap, async () => {
      const parsed = parseCredits(capInput.value, { allowEmpty: true });
      if (parsed.error) return S.admin.accounts.invalidShareCap;
      await patchAccount(item, { share_cap: parsed.value });
      return null;
    });
  const overageHintId = uid("overage-hint");
  const overageSwitch = switchControl(S.admin.accounts.overage, item.overage_allowed, (checked, input) => {
    busy(input, async () => {
      try {
        await patchAccount(item, { overage_allowed: checked });
      } catch (error) {
        input.checked = !checked;
        throw error;
      }
    });
  });
  overageSwitch.querySelector("input").setAttribute("aria-describedby", overageHintId);
  const overage = el("div", { class: "stack" }, overageSwitch,
    el("p", { class: "hint", id: overageHintId }, S.admin.accounts.overageHint));
  const pause = button(item.paused ? S.admin.accounts.resume : S.admin.accounts.pause);
  pause.addEventListener("click", () => busy(pause, () => patchAccount(item, { paused: !item.paused })));
  const recheck = button(S.admin.accounts.recheck);
  recheck.addEventListener("click", () => busy(recheck, async () => {
    await api(`/api/admin/accounts/${item.id}/recheck`, { method: "POST" });
    toast(S.admin.accounts.rechecked);
    refresh();
  }));
  const actions = [pause];
  if (GATEWAY_SOURCES.has(item.source)) {
    const reauth = button(S.admin.accounts.reauth);
    reauth.addEventListener("click", () => {
      const panel = adminFlowPanel(`kg-admin-reauth-${item.id}`,
        () => api(`/api/admin/accounts/${item.id}/reauth`, { method: "POST", quiet: true }),
        () => { toast(S.admin.accounts.reauthDone); refresh(); });
      flowArea.replaceChildren(panel.node);
      panel.begin();
    });
    actions.push(reauth);
  }
  actions.push(recheck, confirmButton(S.admin.accounts.remove, slot, {
    message: S.admin.accounts.removeConfirm,
    confirmText: S.admin.accounts.removeYes,
    onConfirm: async () => {
      await api(`/api/admin/accounts/${item.id}`, { method: "DELETE" });
      toast(S.admin.accounts.removed);
      refresh();
    },
  }));
  return [
    el("p", { class: "secondary" }, [
      fmt(S.admin.accounts.sharedThisMonth, { n: formatCredits(item.shared_this_month) }),
      `${S.admin.accounts.sourceLabel} ${S.admin.accounts.source[item.source] || item.source}`,
    ].join(" · ")),
    rename, cap, overage,
    el("div", { class: "actions" }, ...actions),
    slot, flowArea,
  ];
}

function ownerInviteGroup(members) {
  const enabled = members.filter((member) => !member.disabled);
  const result = el("div");
  if (!enabled.length) {
    return group(S.admin.accounts.inviteOwner, row(el("span", { class: "secondary" }, S.admin.accounts.noMembers)));
  }
  const select = el("select", {}, ...enabled.map((member) => el("option", { value: member.id }, member.name)));
  const form = inlineForm([field(S.admin.accounts.pickMember, select)], S.admin.accounts.createLink, async () => {
    const invite = await api("/api/admin/accounts/owner-invite", {
      method: "POST", body: { member_id: Number(select.value) },
    });
    result.replaceChildren(inviteResult(invite.invite_url, null));
  });
  return group(S.admin.accounts.inviteOwner,
    el("div", { class: "row-panel" }, el("p", { class: "secondary" }, S.admin.accounts.inviteOwnerHint), form, result));
}

function openAddSheet(deviceLogin) {
  let panel = null;
  const { body, close } = sheet(S.admin.accounts.addTitle, () => { if (panel) panel.stop(); });
  const area = el("div", { class: "sheet-body" });
  const pathChoice = el("button", { type: "button", "aria-pressed": "true" }, S.admin.accounts.addPath);
  const awsChoice = el("button", { type: "button", "aria-pressed": "false" }, S.admin.accounts.addAws);
  const showPath = () => {
    if (panel) panel.stop();
    pathChoice.setAttribute("aria-pressed", "true");
    awsChoice.setAttribute("aria-pressed", "false");
    const pathInput = el("input", { type: "text", autocomplete: "off", spellcheck: "false", maxlength: 4096 });
    const nameInput = el("input", { type: "text", autocomplete: "off", maxlength: 64 });
    const form = inlineForm([
      field(S.admin.accounts.pathLabel, pathInput, S.admin.accounts.addPathHint),
      field(S.admin.accounts.optionalName, nameInput),
    ], S.admin.accounts.addSubmit, async () => {
      const path = pathInput.value.trim();
      if (!path) return S.admin.accounts.pathRequired;
      const name = nameInput.value.trim();
      await api("/api/admin/accounts/path", { method: "POST", body: name ? { path, name } : { path } });
      toast(S.admin.accounts.added);
      close();
      refresh();
      return null;
    });
    area.replaceChildren(form);
    pathInput.focus();
  };
  const showAws = () => {
    pathChoice.setAttribute("aria-pressed", "false");
    awsChoice.setAttribute("aria-pressed", "true");
    if (!deviceLogin) {
      area.replaceChildren(el("p", { class: "hint" }, S.admin.accounts.awsNotConfigured));
      return;
    }
    const nameInput = el("input", { type: "text", autocomplete: "off", maxlength: 64 });
    const flowArea = el("div");
    panel = adminFlowPanel("kg-admin-add",
      () => {
        const name = nameInput.value.trim();
        return api("/api/admin/accounts/login", { method: "POST", body: name ? { name } : {}, quiet: true });
      },
      () => { toast(S.admin.accounts.added); close(); refresh(); });
    const startButton = button(S.admin.accounts.start, { kind: "primary" });
    startButton.addEventListener("click", () => {
      flowArea.replaceChildren(panel.node);
      startButton.remove();
      panel.begin();
    });
    area.replaceChildren(el("p", { class: "hint" }, S.admin.accounts.addAwsHint),
      field(S.admin.accounts.optionalName, nameInput), startButton, flowArea);
    panel.resume().then((resumed) => {
      if (resumed) {
        flowArea.replaceChildren(panel.node);
        startButton.remove();
      }
    });
  };
  pathChoice.addEventListener("click", showPath);
  awsChoice.addEventListener("click", showAws);
  body.append(el("div", { class: "segmented" }, pathChoice, awsChoice), area);
  showPath();
}

async function accountsSection() {
  const [accounts, members, overview] = await Promise.all([
    api("/api/admin/accounts"),
    api("/api/admin/members"),
    api("/api/admin/overview"),
  ]);
  const add = button(S.admin.accounts.add, { kind: "primary", onClick: () => openAddSheet(overview.device_login_configured) });
  const rows = accounts.items.length
    ? accounts.items.map((item) => detailsRow(`account-${item.id}`, accountSummary(item), accountPanel(item)))
    : [emptyRow(S.admin.accounts.empty)];
  return {
    title: S.admin.accounts.heading,
    nodes: [
      el("div", { class: "actions toolbar" }, add),
      ownerInviteGroup(members.items),
      group(null, ...rows),
    ],
  };
}

// --- Members ---

/**
 * Allowance input with a "不限" checkbox; value() gives {value} or {error}.
 * current is the member's allowance (null for 不限), or undefined for a new
 * member: then the field starts empty and must be filled in or 不限 ticked.
 */
function allowanceInputs(current) {
  const unlimited = current === null;
  const input = el("input", {
    type: "number", min: 0, step: "any", inputmode: "decimal", "aria-required": "true",
    value: current === null || current === undefined ? "" : String(current), disabled: unlimited || null,
  });
  const box = el("input", { type: "checkbox", checked: unlimited || null });
  box.addEventListener("change", () => {
    input.disabled = box.checked;
    if (!box.checked) input.focus();
  });
  const nodes = [
    field(S.admin.members.allowanceLabel, input),
    el("label", { class: "check-row" }, box, el("span", {}, S.admin.members.unlimited)),
  ];
  const value = () => {
    if (box.checked) return { value: null };
    if (input.value.trim() === "") return { error: S.admin.members.allowanceRequired };
    const parsed = parseCredits(input.value);
    return parsed.error ? { error: S.admin.members.invalidAllowance } : parsed;
  };
  return { nodes, value };
}

/**
 * Name, allowance and concurrency fields; read() validates them.
 * A new member (member null) starts with defaultConcurrency.
 */
function memberFields(member, defaultConcurrency) {
  const name = el("input", { type: "text", value: member ? member.name : "", maxlength: 64, autocomplete: "off" });
  const allowance = allowanceInputs(member ? member.allowance : undefined);
  const concurrency = el("input", {
    type: "number", min: 1, max: MAX_CONCURRENCY, step: 1, inputmode: "numeric",
    value: String(member ? member.concurrency : defaultConcurrency),
  });
  const read = () => {
    const nameValue = name.value.trim();
    if (!nameValue) return { error: S.admin.members.invalidName };
    const allowanceValue = allowance.value();
    if (allowanceValue.error) return { error: allowanceValue.error };
    const limit = parseConcurrency(concurrency.value);
    if (limit.error) return { error: S.admin.members.invalidConcurrency };
    return { body: { name: nameValue, allowance: allowanceValue.value, concurrency: limit.value } };
  };
  return {
    nodes: [field(S.admin.members.nameLabel, name), ...allowance.nodes, field(S.admin.members.concurrencyLabel, concurrency)],
    read,
    focus: () => name.focus(),
  };
}

function openCreateMember(defaultConcurrency) {
  const { body, close } = sheet(S.admin.members.createTitle);
  const fields = memberFields(null, defaultConcurrency);
  const form = inlineForm(fields.nodes, S.admin.members.add, async () => {
    const parsed = fields.read();
    if (parsed.error) return parsed.error;
    const created = await api("/api/admin/members", { method: "POST", body: parsed.body });
    refresh();
    const done = button(S.common.close, { kind: "primary", onClick: close });
    body.replaceChildren(
      inviteResult(created.invite_url, fmt(S.admin.members.inviteFor, { name: created.member.name })),
      el("div", { class: "actions" }, done));
    done.focus();
    return null;
  });
  body.append(form);
  fields.focus();
}

function memberSummary(member) {
  const allowance = member.allowance === null
    ? fmt(S.admin.members.allowanceUnlimited, { used: formatCredits(member.used) })
    : fmt(S.admin.members.allowance, { used: formatCredits(member.used), allowance: formatCredits(member.allowance) });
  const meta = [S.admin.members.role[member.role] || member.role];
  if (member.disabled) meta.push(S.admin.members.disabled);
  const side = [allowance];
  if (member.extra > 0) side.push(fmt(S.admin.members.extra, { n: formatCredits(member.extra) }));
  side.push(fmt(S.admin.members.concurrency, { n: member.concurrency }));
  side.push(member.key_last4 ? fmt(S.key.masked, { last4: member.key_last4 }) : S.admin.members.noKey);
  return [
    el("span", { class: "row-main" }, dot(member.disabled ? "grey" : "green"),
      el("span", { class: "stack" }, el("span", { class: "title" }, member.name),
        el("span", { class: "row-meta" }, meta.join(" · ")))),
    el("span", { class: "row-side num" }, side.join(" · ")),
  ];
}

function memberPanel(member) {
  const formArea = el("div");
  const slot = el("div");
  const result = el("div");
  const base = `/api/admin/members/${member.id}`;
  const edit = button(S.admin.members.edit);
  edit.addEventListener("click", () => {
    const fields = memberFields(member);
    formArea.replaceChildren(inlineForm(fields.nodes, S.common.save, async () => {
      const parsed = fields.read();
      if (parsed.error) return parsed.error;
      const changed = Object.fromEntries(Object.entries(parsed.body).filter(([key, value]) => member[key] !== value));
      if (Object.keys(changed).length) await api(base, { method: "PATCH", body: changed });
      toast(S.admin.members.saved);
      refresh();
      return null;
    }));
    fields.focus();
  });
  const extra = button(S.admin.members.addExtra);
  extra.addEventListener("click", () => {
    const input = el("input", { type: "number", min: 0, step: "any", inputmode: "decimal" });
    formArea.replaceChildren(inlineForm([field(S.admin.members.extraLabel, input)], S.admin.members.addExtra, async () => {
      const parsed = parseCredits(input.value, { min: 0, exclusive: true });
      if (parsed.error) return S.admin.members.invalidExtra;
      await api(`${base}/extra`, { method: "POST", body: { credits: parsed.value } });
      toast(S.admin.members.saved);
      refresh();
      return null;
    }));
    input.focus();
  });
  const toggle = button(member.disabled ? S.admin.members.enable : S.admin.members.disable);
  toggle.addEventListener("click", () => busy(toggle, async () => {
    await api(`${base}/${member.disabled ? "enable" : "disable"}`, { method: "POST" });
    refresh();
  }));
  const revoke = confirmButton(S.admin.members.revoke, slot, {
    message: S.admin.members.revokeConfirm,
    confirmText: S.admin.members.revokeYes,
    onConfirm: async () => {
      const outcome = await api(`${base}/revoke-keys`, { method: "POST" });
      toast(fmt(S.admin.members.revoked, { n: outcome.revoked }));
      refresh();
    },
  });
  const actions = [edit, extra, toggle, revoke];
  if (!member.disabled) {
    const reinvite = button(S.admin.members.reinvite);
    reinvite.addEventListener("click", () => busy(reinvite, async () => {
      const invite = await api(`${base}/invite`, { method: "POST" });
      result.replaceChildren(inviteResult(invite.invite_url, fmt(S.admin.members.inviteFor, { name: member.name })));
      result.querySelector("input").focus();
    }));
    actions.push(reinvite);
  }
  return [el("div", { class: "actions" }, ...actions), formArea, slot, result];
}

/** PLATFORM_DEFAULT_CONCURRENCY from the settings API, or the fallback when that fails. */
async function defaultConcurrency() {
  try {
    const settings = await api("/api/admin/settings", { quiet: true });
    const value = settings ? settings.default_concurrency : null;
    return Number.isInteger(value) && value >= 1 && value <= MAX_CONCURRENCY ? value : FALLBACK_DEFAULT_CONCURRENCY;
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return FALLBACK_DEFAULT_CONCURRENCY;
  }
}

async function membersSection() {
  const [members, newMemberConcurrency] = await Promise.all([api("/api/admin/members"), defaultConcurrency()]);
  const add = button(S.admin.members.add, { kind: "primary", onClick: () => openCreateMember(newMemberConcurrency) });
  const rows = members.items.length
    ? members.items.map((member) => detailsRow(`member-${member.id}`, memberSummary(member), memberPanel(member)))
    : [emptyRow(S.admin.members.empty)];
  return {
    title: S.admin.members.heading,
    nodes: [el("div", { class: "actions toolbar" }, add), group(null, ...rows)],
  };
}

// --- Usage ---

let usagePeriod = null;
let periodChoices = null;

function recentRow(item) {
  const parts = [item.model || "-", S.me.api[item.api] || item.api, item.stream ? S.me.usage.stream : null].filter(Boolean);
  return row(el("span", { class: "row-main title" }, parts.join(" · ")),
    el("span", { class: "row-side num" }, fmt(S.admin.usage.recentMeta, {
      member: item.member_name, time: formatTime(item.ts), credits: formatCredits(item.credits),
    })));
}

/** A grouped list of pages fetched by load(cursor); "加载更多" fetches the next page. */
function pagedGroup(header, firstItems, toRow, load, cursorOf, emptyText) {
  const section = group(header, ...(firstItems.length ? firstItems.map(toRow) : [emptyRow(emptyText)]));
  const list = section.querySelector(".group");
  const more = button(S.admin.usage.loadMore, { kind: "plain" });
  let last = firstItems[firstItems.length - 1];
  more.addEventListener("click", () => busy(more, async () => {
    const page = await load(cursorOf(last));
    page.forEach((item) => list.append(toRow(item)));
    if (page.length) last = page[page.length - 1];
    if (page.length < PAGE_SIZE) more.remove();
  }));
  if (firstItems.length >= PAGE_SIZE) section.append(el("div", { class: "actions center more" }, more));
  return section;
}

async function usageSection() {
  const query = usagePeriod ? `?period=${encodeURIComponent(usagePeriod)}` : "";
  const [usage, accounts, recent] = await Promise.all([
    api(`/api/admin/usage${query}`),
    api("/api/admin/accounts", { quiet: true }).catch((error) => {
      if (!(error instanceof ApiError)) throw error;
      return { items: [] };
    }),
    api(`/api/admin/usage/recent?limit=${PAGE_SIZE}`),
  ]);
  if (!periodChoices) periodChoices = recentPeriods(usage.period, 3);
  const select = el("select", {}, ...periodChoices.map((period) =>
    el("option", { value: period, selected: period === usage.period || null }, monthLabel(period))));
  select.addEventListener("change", () => {
    usagePeriod = select.value;
    refresh();
  });
  const live = new Map(accounts.items.map((item) => [item.id, item]));
  const members = usage.members.filter((item) => item.requests > 0 || item.credits > 0);
  const memberRows = members.length ? members.map((item) => row(el("span", { class: "title" }, item.name),
    el("span", { class: "row-side num" }, fmt(S.admin.usage.memberTotal, { n: item.requests, credits: formatCredits(item.credits) }))))
    : [emptyRow(S.admin.usage.empty)];
  const accountRows = usage.accounts.length ? usage.accounts.map((item) => row(
    el("span", { class: "title" }, live.has(item.id) ? accountName(live.get(item.id)) : fmt(S.admin.usage.removedAccount, { id: item.id })),
    el("span", { class: "row-side num" }, fmt(S.common.credits, { n: formatCredits(item.credits) }))))
    : [emptyRow(S.admin.usage.empty)];
  return {
    title: S.admin.usage.heading,
    nodes: [
      el("div", { class: "toolbar" }, field(S.admin.usage.periodLabel, select)),
      group(S.admin.usage.daily, el("div", { class: "chart-panel" }, barChart(usage.daily))),
      group(S.admin.usage.byMember, ...memberRows),
      group(S.admin.usage.byAccount, ...accountRows),
      pagedGroup(S.admin.usage.recent, recent.items, recentRow,
        async (last) => (await api(`/api/admin/usage/recent?limit=${PAGE_SIZE}&before=${last.ts}&before_id=${last.id}`)).items,
        (item) => item, S.admin.usage.noRecent),
    ],
  };
}

// --- Audit ---

function targetText(target, names) {
  if (!target) return null;
  const [kind, raw] = String(target).split(":");
  const id = Number.parseInt(raw, 10);
  if (kind === "member") return fmt(S.audit.targets.member, { name: names.members.get(id) || `#${raw}` });
  if (kind === "account") {
    const name = names.accounts.get(id);
    return name ? fmt(S.audit.targets.accountNamed, { name }) : fmt(S.audit.targets.account, { id: raw });
  }
  return target;
}

function auditRow(names) {
  return (event) => {
    const actor = event.actor_name || S.audit.actors[event.actor] || event.actor;
    const target = targetText(event.target, names);
    return row(
      el("span", { class: "row-main" }, el("span", { class: "stack" },
        el("span", { class: "title" }, S.audit.actions[event.action] || event.action),
        el("span", { class: "row-meta" }, target ? fmt(S.audit.line, { actor, target }) : actor))),
      el("span", { class: "row-side num" }, formatTime(event.ts)));
  };
}

async function auditSection() {
  const [audit, members, accounts] = await Promise.all([
    api(`/api/admin/audit?limit=${PAGE_SIZE}`),
    api("/api/admin/members"),
    api("/api/admin/accounts", { quiet: true }).catch((error) => {
      if (!(error instanceof ApiError)) throw error;
      return { items: [] };
    }),
  ]);
  const names = {
    members: new Map(members.items.map((member) => [member.id, member.name])),
    accounts: new Map(accounts.items.filter((item) => item.name).map((item) => [item.id, item.name])),
  };
  return {
    title: S.admin.audit.heading,
    nodes: [pagedGroup(null, audit.items, auditRow(names),
      async (beforeId) => (await api(`/api/admin/audit?limit=${PAGE_SIZE}&before_id=${beforeId}`)).items,
      (event) => event.id, S.admin.audit.empty)],
  };
}

// --- Settings ---

async function settingsSection() {
  const settings = await api("/api/admin/settings");
  const hintId = uid("debug-hint");
  const toggle = switchControl(S.admin.settings.debug, settings.debug_logging, (checked, input) => {
    busy(input, async () => {
      try {
        await api("/api/admin/settings", { method: "PATCH", body: { debug_logging: checked } });
      } catch (error) {
        input.checked = !checked;
        throw error;
      }
    });
  });
  toggle.querySelector("input").setAttribute("aria-describedby", hintId);
  const onOff = (value) => (value ? S.admin.settings.on : S.admin.settings.off);
  const fact = (label, value, mono) => row(el("span", { class: "title" }, label),
    el("span", { class: mono ? "row-side mono" : "row-side" }, value));
  return {
    title: S.admin.settings.heading,
    nodes: [
      group(null, el("div", { class: "row" }, el("div", { class: "stack grow" }, toggle,
        el("p", { class: "hint", id: hintId }, S.admin.settings.debugHint)))),
      group(null,
        fact(S.admin.settings.dataDir, settings.data_dir, true),
        fact(S.admin.settings.version, settings.version, false),
        fact(S.admin.settings.teamMode, onOff(settings.team_mode), false),
        fact(S.admin.settings.tls, onOff(settings.tls), false)),
    ],
  };
}

// --- Start ---

const SECTIONS = {
  overview: overviewSection,
  accounts: accountsSection,
  members: membersSection,
  usage: usageSection,
  audit: auditSection,
  settings: settingsSection,
};
const router = sectionRouter(SECTIONS);

async function start() {
  setLoginReturn("/admin");
  document.title = `${S.admin.title} · ${S.common.brand}`;
  clear(document.getElementById("main")).append(el("p", { class: "secondary" }, S.common.loading));
  const session = await getSession();
  if (session.role !== "admin") {
    window.location.assign("/login?next=%2Fadmin");
    return;
  }
  buildShell({
    who: S.admin.who,
    items: Object.keys(SECTIONS).map((id) => ({ id, label: S.admin.nav[id] })),
    onSelect: router.show,
  });
}

start().catch((error) => {
  if (!(error instanceof ApiError)) throw error;
});
