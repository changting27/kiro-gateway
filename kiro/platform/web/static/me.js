// Member pages: my usage, my key and, for account owners, the accounts
// they joined (labelled by join date only, decision 7).
import { S } from "./strings.js";
import {
  ApiError, api, barChart, buildShell, busy, button, clear, confirmButton, deviceFlowPanel,
  el, emptyRow, fmt, formatCredits, formatDate, formatRelative, formatResetDate, formatTime,
  getSession, group, keyBlock, monthLabel, renderSection, ringSvg, row, setLoginReturn, toast,
} from "./common.js";

const SUBTITLE = "subtitle";
let renderToken = 0;

/** Render a section unless the user moved on while it loaded. */
async function show(load, userNavigated) {
  renderToken += 1;
  const mine = renderToken;
  let content;
  try {
    content = await load();
  } catch (error) {
    if (!(error instanceof ApiError)) throw error;
    return;
  }
  if (mine === renderToken) renderSection(content.title, userNavigated, ...content.nodes);
}

function usageCard(data) {
  const unlimited = data.allowance === null;
  const total = unlimited ? null : data.allowance + data.extra;
  const fraction = unlimited || total <= 0 ? (unlimited ? 0 : 1) : data.used / total;
  const label = unlimited
    ? fmt(S.me.usage.ringLabelUnlimited, { used: formatCredits(data.used) })
    : fmt(S.me.usage.ringLabel, { used: formatCredits(data.used), total: formatCredits(total) });
  const center = el("div", { class: "ring-center", "aria-hidden": "true" },
    el("b", {}, formatCredits(data.used)),
    unlimited ? null : el("span", { class: "secondary" }, fmt(S.me.usage.ringOf, { total: formatCredits(total) })));
  const facts = el("div", { class: "usage-facts" },
    el("p", { class: "headline" }, unlimited ? S.me.usage.unlimited
      : fmt(S.me.usage.remaining, { n: formatCredits(Math.max(data.remaining, 0)) })),
    el("p", { class: "secondary" }, unlimited
      ? fmt(S.me.usage.requests, { count: data.requests_this_month })
      : fmt(S.me.usage.percent, { percent: data.percent, count: data.requests_this_month })),
    data.extra > 0 ? el("p", { class: "secondary" }, fmt(S.me.usage.extra, { n: formatCredits(data.extra) })) : null,
    el("p", { class: "secondary" }, fmt(S.me.usage.concurrency, { n: data.concurrency })));
  return el("div", { class: "group" }, el("div", { class: "usage-card" },
    el("div", { class: "usage-main" }, el("div", { class: "ring-wrap" }, ringSvg(fraction, label), center), facts),
    el("div", { class: "usage-spark" }, el("p", { class: "secondary" }, S.me.usage.last14), barChart(data.daily, "spark"))));
}

function requestRow(item) {
  const meta = [S.me.api[item.api] || item.api, item.stream ? S.me.usage.stream : null, S.me.outcome[item.outcome] || null]
    .filter(Boolean).map((part) => ` · ${part}`).join("");
  return row(
    el("span", { class: "row-main" }, el("span", { class: "title" }, item.model || "-"), el("span", { class: "row-meta" }, meta)),
    el("span", { class: "row-side num" }, fmt(S.me.usage.recentMeta, { time: formatTime(item.ts), credits: formatCredits(item.credits) })));
}

async function usageSection() {
  const data = await api("/api/me/usage");
  const recent = data.recent.length ? data.recent.map(requestRow) : [emptyRow(S.me.usage.empty)];
  return {
    title: S.me.usage.heading,
    nodes: [
      el("p", { class: SUBTITLE }, fmt(S.me.usage.period, { month: monthLabel(data.period), date: formatResetDate(data.resets_at) })),
      usageCard(data),
      group(S.me.usage.recent, ...recent),
    ],
  };
}

async function keySection() {
  const info = await api("/api/me/key");
  const result = el("div", { class: "key-result" });
  const slot = el("div", { class: "slot" });
  const reset = confirmButton(S.me.key.reset, slot, {
    kind: "secondary",
    message: S.me.key.resetConfirm,
    confirmText: S.me.key.resetYes,
    onConfirm: async () => {
      const { key } = await api("/api/me/key/reset", { method: "POST" });
      const refreshed = await keySection();
      renderSection(refreshed.title, false, ...refreshed.nodes);
      const block = keyBlock(key);
      document.querySelector(".key-result").replaceChildren(block);
      block.querySelector("input").focus();
    },
  });
  const facts = info.last4 === null ? el("span", { class: "row-main secondary" }, S.me.key.noKey)
    : el("span", { class: "row-main" }, el("span", { class: "mono" }, fmt(S.key.masked, { last4: info.last4 })),
      el("span", { class: "row-meta" }, ` · ${fmt(S.me.key.created, { date: formatDate(info.created_at) })} · ${
        info.last_used_at ? fmt(S.me.key.lastUsed, { when: formatRelative(info.last_used_at) }) : S.me.key.neverUsed}`));
  return {
    title: S.me.key.heading,
    nodes: [group(null, row(facts, reset), slot), el("p", { class: "hint note" }, S.key.shownOnce), result],
  };
}

function reauthBanner(item) {
  const area = el("div", { class: "flow-area" });
  const start = button(S.me.accounts.reauth, { kind: "primary" });
  start.addEventListener("click", () => {
    const panel = deviceFlowPanel({
      texts: { instructions: S.flow.instructions, openAws: S.flow.openAws, waiting: S.flow.waiting, restart: S.flow.restart },
      start: () => api(`/api/me/accounts/${item.id}/reauth`, { method: "POST", quiet: true }),
      poll: (id) => api(`/api/me/flows/${encodeURIComponent(id)}`, { quiet: true }),
      onDone: () => { toast(S.me.accounts.reauthDone); route("accounts", false); },
      storageKey: `kg-me-reauth-${item.id}`,
    });
    area.replaceChildren(panel.node);
    panel.begin();
  });
  return el("div", { class: "reauth-block" },
    el("div", { class: "banner red", role: "alert" }, S.me.accounts.reauthBanner, start), area);
}

function accountGroup(item) {
  const slot = el("div", { class: "slot" });
  const toggle = button(item.paused ? S.me.accounts.resume : S.me.accounts.pause);
  toggle.addEventListener("click", () => busy(toggle, async () => {
    await api(`/api/me/accounts/${item.id}/${item.paused ? "resume" : "pause"}`, { method: "POST" });
    route("accounts", false);
  }));
  const leave = confirmButton(S.me.accounts.leave, slot, {
    message: S.me.accounts.leaveConfirm,
    confirmText: S.me.accounts.leaveYes,
    onConfirm: async () => {
      await api(`/api/me/accounts/${item.id}`, { method: "DELETE" });
      toast(S.me.accounts.left);
      route("accounts", false);
    },
  });
  const people = item.by_member.length
    ? item.by_member.map(([name, credits]) => row(el("span", { class: "title" }, name),
      el("span", { class: "row-side num" }, fmt(S.common.credits, { n: formatCredits(credits) }))))
    : [emptyRow(S.me.accounts.nobody)];
  return group(fmt(S.me.accounts.label, { date: formatDate(item.joined_at) }),
    item.reauth_prompt ? reauthBanner(item) : null,
    row(el("span", { class: "title" }, fmt(S.me.accounts.total, { n: formatCredits(item.total_credits) })),
      item.paused ? el("span", { class: "row-side" }, S.me.accounts.paused) : null),
    ...people,
    el("div", { class: "row" }, el("div", { class: "actions" }, toggle, leave)),
    slot);
}

async function accountsSection() {
  const data = await api("/api/me/accounts");
  const nodes = data.items.length ? data.items.map(accountGroup) : [group(null, emptyRow(S.me.accounts.empty))];
  return { title: S.me.accounts.heading, nodes };
}

const SECTIONS = { usage: usageSection, key: keySection, accounts: accountsSection };

function route(id, userNavigated) {
  show(SECTIONS[id], userNavigated);
}

async function start() {
  setLoginReturn("/me");
  document.title = `${S.me.title} · ${S.common.brand}`;
  clear(document.getElementById("main")).append(el("p", { class: "secondary" }, S.common.loading));
  const session = await getSession();
  if (session.role !== "member") {
    window.location.assign("/login?next=%2Fme");
    return;
  }
  const items = [
    { id: "usage", label: S.me.nav.usage },
    { id: "key", label: S.me.nav.key },
  ];
  if (session.member.is_owner) items.push({ id: "accounts", label: S.me.nav.accounts });
  buildShell({ who: fmt(S.common.whoMember, { name: session.member.name }), items, onSelect: route });
}

start().catch((error) => {
  if (!(error instanceof ApiError)) throw error;
});
