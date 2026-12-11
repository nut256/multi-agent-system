// agent-hub 看板。所有内容都用 textContent 渲染，不使用 innerHTML。
"use strict";

// ------------------------------------------------------------------ 常量

const POLL_MS = 2000;
const OVERVIEW_REFRESH_MS = 15000;

const STATUS_ZH = {
  open: "待拆分", plan_review: "待审批拆分", active: "进行中", awaiting_acceptance: "待确认交付",
  accepted: "已交付", cancelled: "已取消",
  draft: "草稿", blocked: "等待依赖", assigned: "已指派", in_progress: "执行中", submitted: "待验收",
  reviewing: "验收中", rejected: "被打回", escalated: "已升级", done: "完成",
};
const ROLE_ZH = { orchestrator: "主 agent", worker: "执行 agent", reviewer: "验收 agent" };
const AGENT_STATUS_ZH = { idle: "空闲", busy: "忙碌", offline: "离线" };
const VERDICT_ZH = { pass: "通过", reject: "打回", criteria_unclear: "验收标准不清" };
const EVENT_ZH = {
  goal_created: "提交了目标", goal_open: "目标退回待拆分", goal_plan_review: "提交了拆分", goal_active: "目标开始执行",
  goal_awaiting_acceptance: "目标待确认交付", goal_accepted: "确认交付", goal_cancelled: "取消了目标", goal_assigned: "分派了目标",
  task_created: "创建了任务", task_updated: "修改了任务", task_assigned: "指派了任务", task_blocked: "任务等待依赖",
  task_unblocked: "任务解除阻塞", task_started: "开始执行", task_submitted: "提交验收", review_started: "开始验收",
  task_done: "验收通过", task_rejected: "打回任务", task_escalated: "任务升级", task_cancelled: "取消了任务",
  task_merged: "合并了任务", task_reclaimed: "收回任务", review_reclaimed: "收回验收",
  task_returned: "因合并冲突退回任务",
  submission_superseded: "版本被替代", submission_cancelled: "取消了待验收版本", submission_failed: "版本发布失败",
  submission_reviewed: "完成版本验收", review_abandoned: "撤销验收领取", task_review_passed: "最新版本通过",
  agent_registered: "接入", agent_removed: "移除了 agent", agent_online: "上线", agent_offline: "离线", agent_types_changed: "修改了任务类型",
  message: "留言",
};
const COLUMNS = [
  { key: "draft", title: "草稿", statuses: ["draft"] },
  { key: "queue", title: "排队", statuses: ["blocked", "assigned"] },
  { key: "doing", title: "执行中", statuses: ["in_progress", "rejected"] },
  { key: "review", title: "验收", statuses: ["submitted", "reviewing"] },
  { key: "attention", title: "需处理", statuses: ["escalated"] },
  { key: "done", title: "完成", statuses: ["done", "cancelled"] },
];
const TERMINAL = new Set(["done", "cancelled"]);

// ------------------------------------------------------------------ 状态

const state = {
  overview: null,
  goalId: null,
  goal: null,
  taskId: null,
  task: null,
  lastEventId: 0,
  online: null,
  refreshTimer: null,
  drafts: {}, // 留言草稿，刷新时不丢失
};

// ------------------------------------------------------------------ 工具

const $ = (id) => document.getElementById(id);

/** 创建元素：h("div", {class: "x", onclick: fn}, "文本", child) */
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "style") Object.assign(el.style, v); // 用 CSSOM 设置，CSP 不拦截
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, String(v));
  }
  append(el, children);
  return el;
}
function append(el, children) {
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}
function clear(el) { el.replaceChildren(); return el; }

function pill(status) { return h("span", { class: `pill s-${status}` }, STATUS_ZH[status] || status); }

function parseTime(iso) { const d = new Date(iso); return isNaN(d) ? null : d; }
function clock(iso) {
  const d = parseTime(iso);
  return d ? d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false }) : "";
}
function fullTime(iso) {
  const d = parseTime(iso);
  return d ? d.toLocaleString("zh-CN", { hour12: false }) : iso;
}
function ago(iso) {
  const d = parseTime(iso);
  if (!d) return "";
  const s = Math.max(0, (Date.now() - d.getTime()) / 1000);
  if (s < 60) return "刚刚";
  if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
  if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
  return fullTime(iso);
}

/** 安全地渲染简单 Markdown：## 标题、`代码`。其余按原文换行显示。 */
function rich(text) {
  const root = h("div", { class: "rich" });
  const lines = String(text || "").split("\n");
  lines.forEach((line, i) => {
    const m = line.match(/^#{1,4}\s+(.*)$/);
    if (m) {
      root.append(h("span", { class: "h" }, ...inlineCode(m[1])));
    } else {
      append(root, inlineCode(line));
      if (i < lines.length - 1) root.append("\n");
    }
  });
  return root;
}
function inlineCode(text) {
  return String(text).split(/(`[^`]+`)/).filter(Boolean).map((part) =>
    part.startsWith("`") && part.endsWith("`") && part.length > 2 ? h("code", {}, part.slice(1, -1)) : part);
}

function toast(message, isError = false) {
  const el = $("toast");
  el.textContent = message;
  el.className = isError ? "toast error" : "toast";
  el.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { el.hidden = true; }, isError ? 5000 : 2500);
}

// ------------------------------------------------------------------ 接口

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Agent-Hub": "1" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  let data = null;
  try { data = await res.json(); } catch { /* 非 JSON */ }
  if (!res.ok) throw new Error((data && data.error) || `请求失败（${res.status}）`);
  return data;
}

/** 执行写操作：成功提示并刷新，失败提示原因。 */
async function act(path, body, okMessage) {
  try {
    await api(path, body);
    if (okMessage) toast(okMessage);
    await refreshAll();
    return true;
  } catch (e) {
    toast(e.message, true);
    return false;
  }
}

// ------------------------------------------------------------------ 弹窗

/**
 * fields: [{name, label, type: "text"|"textarea"|"select", value, placeholder, required, hint, options}]
 * 返回填写的值，取消返回 null。
 */
function modal({ title, intro, fields = [], submitLabel = "确定", danger = false }) {
  return new Promise((resolve) => {
    const form = clear($("modal"));
    const backdrop = $("modal-backdrop");
    const errorEl = h("div", { class: "modal-error", hidden: true });
    const inputs = {};
    form.append(h("h2", { id: "modal-title" }, title));
    if (intro) form.append(h("p", { class: "intro" }, intro));
    for (const f of fields) {
      let input;
      const id = `f-${f.name}`;
      if (f.type === "textarea") input = h("textarea", { id, placeholder: f.placeholder || "" });
      else if (f.type === "select") input = h("select", { id }, ...(f.options || []).map(([v, label]) => h("option", { value: v }, label)));
      else input = h("input", { id, type: "text", placeholder: f.placeholder || "", autocomplete: "off" });
      input.value = f.value ?? (f.type === "select" && f.options && f.options.length ? f.options[0][0] : "");
      inputs[f.name] = input;
      form.append(h("div", { class: "field" }, h("label", { for: id }, f.label), input, f.hint ? h("div", { class: "hint" }, f.hint) : null));
    }
    const cancel = h("button", { type: "button", class: "btn" }, "取消");
    const submit = h("button", { type: "submit", class: danger ? "btn btn-danger solid" : "btn btn-primary" }, submitLabel);
    form.append(errorEl, h("div", { class: "modal-actions" }, cancel, submit));

    const close = (value) => {
      backdrop.hidden = true;
      form.onsubmit = null;
      document.removeEventListener("keydown", onKey);
      resolve(value);
    };
    const onKey = (e) => { if (e.key === "Escape") close(null); };
    cancel.onclick = () => close(null);
    backdrop.onclick = (e) => { if (e.target === backdrop) close(null); };
    form.onsubmit = (e) => {
      e.preventDefault();
      const values = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, el.value]));
      const missing = fields.find((f) => f.required && !String(values[f.name]).trim());
      if (missing) {
        errorEl.textContent = `请填写：${missing.label}`;
        errorEl.hidden = false;
        inputs[missing.name].focus();
        return;
      }
      close(values);
    };
    document.addEventListener("keydown", onKey);
    backdrop.hidden = false;
    const first = Object.values(inputs)[0];
    (first || submit).focus();
  });
}

const confirmBox = (title, intro, submitLabel, danger = false) =>
  modal({ title, intro, submitLabel, danger }).then((v) => v !== null);

// ------------------------------------------------------------------ 顶栏：需要处理的事项

function renderAttention() {
  const nav = clear($("attention"));
  const a = state.overview.attention;
  const chips = [];
  for (const g of a.plan_review) {
    chips.push(h("button", { class: "chip-attn warn", type: "button", onclick: () => selectGoal(g.id) },
      "待审批拆分 ", h("span", { class: "n" }, `G${g.id}`), g.warnings.length ? ` ⚠ ${g.warnings.length}` : ""));
  }
  for (const g of a.awaiting_acceptance) {
    chips.push(h("button", { class: "chip-attn info", type: "button", onclick: () => selectGoal(g.id) },
      "待确认交付 ", h("span", { class: "n" }, `G${g.id}`)));
  }
  for (const t of a.escalated) {
    chips.push(h("button", { class: "chip-attn danger", type: "button", onclick: () => selectGoal(t.goal_id, t.id) },
      "已升级 ", h("span", { class: "n" }, `T${t.id}`)));
  }
  if (a.unread_messages) {
    chips.push(h("button", { class: "chip-attn danger", type: "button", onclick: () => $("inbox").scrollIntoView({ behavior: "smooth" }) },
      "新留言 ", h("span", { class: "n" }, a.unread_messages)));
  }
  const pending = chips.length;
  if (!pending) chips.push(h("span", { class: "chip-attn ok" }, "✓ 目前没有需要你处理的事项"));
  append(nav, chips);
  document.title = pending ? `(${pending}) agent-hub 看板` : "agent-hub 看板";
}

function setLive(online) {
  if (state.online === online) return;
  state.online = online;
  $("live").className = online ? "live on" : "live off";
  $("live-text").textContent = online ? "实时同步" : "连接断开，重试中…";
}

// ------------------------------------------------------------------ 左栏：目标列表

function renderGoalList() {
  const list = clear($("goal-list"));
  const goals = [...state.overview.goals].reverse(); // 新的在上
  if (!goals.length) {
    list.append(h("li", { class: "muted-text" }, "还没有目标，点上面的按钮提交一个。"));
    return;
  }
  for (const g of goals) {
    const counts = g.task_counts || {};
    const total = Object.entries(counts).filter(([s]) => s !== "cancelled").reduce((n, [, v]) => n + v, 0);
    const done = counts.done || 0;
    const pct = total ? Math.round((done / total) * 100) : 0;
    list.append(h("li", {
      class: `goal-item${g.id === state.goalId ? " active" : ""}`,
      tabindex: 0,
      onclick: () => selectGoal(g.id),
      onkeydown: (e) => { if (e.key === "Enter") selectGoal(g.id); },
    },
      h("div", { class: "row" }, h("span", { class: "gid" }, `G${g.id}`), pill(g.status)),
      h("div", { class: "title", title: g.title }, g.title),
      h("div", { class: "progress" }, h("span", { style: { width: `${pct}%` } })),
      h("div", { class: "meta" }, total ? `${done}/${total} 个任务完成` : "还没有任务"),
    ));
  }
}

// ------------------------------------------------------------------ 主区：目标详情

function renderMain() {
  const main = clear($("main"));
  if (!state.goal) {
    main.append(h("div", { class: "empty" },
      h("h1", {}, state.overview && state.overview.goals.length ? "选择左侧的一个目标" : "提交第一个目标"),
      h("p", {}, "主 agent 会把目标拆成任务，你审批后由执行 agent 完成，再由验收 agent 逐条验收。"),
      h("p", {}, h("button", { class: "btn btn-primary", type: "button", onclick: newGoal }, "＋ 新建目标")),
    ));
    return;
  }
  const g = state.goal;
  main.append(
    h("div", { class: "goal-head" },
      h("h1", {}, h("span", { class: "gid" }, `G${g.id}`), g.title),
      h("div", { class: "actions" }, ...goalActions(g)),
    ),
    h("div", { class: "goal-sub" }, pill(g.status), h("span", {}, `由 ${g.created_by} 创建于 ${fullTime(g.created_at)}`),
      h("span", {}, `更新于 ${ago(g.updated_at)}`),
      h("span", {}, `分类 ${g.category || "-"} · 负责 ${g.owner || "未分派"}`),
      !["accepted", "cancelled"].includes(g.status)
        ? h("button", { class: "btn-link", type: "button", onclick: () => assignGoal(g) }, "改派") : null),
  );
  if (g.description) main.append(h("div", { class: "desc" }, rich(g.description)));
  const banner = goalBanner(g);
  if (banner) main.append(banner);
  main.append(renderBoard(g.tasks));

  main.append(h("h3", { class: "subhead" }, "目标留言"));
  const msgs = h("ul", { class: "msg-list" });
  if (!g.messages.length) msgs.append(h("li", { class: "muted-text" }, "还没有留言。"));
  for (const m of g.messages) msgs.append(messageItem(m));
  main.append(msgs, composer({ goal_id: g.id }, `goal-${g.id}`, "给主 agent 留言（例如补充需求、调整优先级）"));
}

function goalActions(g) {
  const btns = [];
  const id = g.id;
  if (g.status === "plan_review") {
    btns.push(h("button", { class: "btn btn-primary", type: "button", onclick: () => approvePlan(g) }, "批准拆分"));
    btns.push(h("button", { class: "btn", type: "button", onclick: () => rejectPlan(id) }, "打回…"));
  }
  if (g.status === "awaiting_acceptance") {
    btns.push(h("button", { class: "btn btn-primary", type: "button", onclick: () => acceptGoal(id) }, "确认交付"));
  }
  if (g.status === "awaiting_acceptance" || g.status === "accepted") {
    btns.push(h("button", { class: "btn", type: "button", onclick: () => reopenGoal(id) }, "重新打开…"));
  }
  if (!["accepted", "cancelled"].includes(g.status)) {
    btns.push(h("button", { class: "btn btn-danger", type: "button", onclick: () => cancelGoal(id) }, "取消目标"));
  }
  return btns;
}

function goalBanner(g) {
  const warnings = g.tasks.flatMap((t) => (t.warnings || []).map((w) => `T${t.id}：${w}`));
  if (g.status === "plan_review") {
    return h("div", { class: "banner warn" }, h("div", { class: "banner-body" },
      h("strong", {}, "主 agent 已提交拆分，等待你审批"),
      `共 ${g.tasks.filter((t) => t.status === "draft").length} 个草稿任务。点开任务卡片可以查看要求和验收标准，确认没问题后批准；需要修改就打回并写明原因。`,
      warnings.length ? h("ul", {}, ...warnings.map((w) => h("li", {}, "⚠ ", w))) : null,
    ));
  }
  if (g.status === "awaiting_acceptance") {
    return h("div", { class: "banner ok" }, h("div", { class: "banner-body" },
      h("strong", {}, "全部任务已验收通过并合并"),
      "请检查最终结果，满意就确认交付；还需要修改就重新打开并说明。"));
  }
  if (g.status === "open") {
    return h("div", { class: "banner info" }, h("div", { class: "banner-body" },
      h("strong", {}, `等待${g.owner ? ` ${g.owner} ` : "主 agent "}拆分`), `${g.owner || "主 agent"} 在线时会自动处理。`));
  }
  if (warnings.length) {
    return h("div", { class: "banner warn" }, h("div", { class: "banner-body" },
      h("strong", {}, "有任务可能没人能接"), h("ul", {}, ...warnings.map((w) => h("li", {}, w)))));
  }
  return null;
}

function renderBoard(tasks) {
  const board = h("div", { class: "board" });
  for (const col of COLUMNS) {
    const items = tasks.filter((t) => col.statuses.includes(t.status));
    if (col.key === "draft" && !items.length) continue; // 没有草稿时不占位置
    if (col.key === "attention" && !items.length) continue;
    const el = h("div", { class: "col" }, h("div", { class: "col-head" }, col.title, h("span", { class: "n" }, items.length)));
    if (!items.length) el.append(h("div", { class: "col-empty" }, "—"));
    for (const t of items) el.append(taskCard(t));
    board.append(el);
  }
  return board;
}

function taskCard(t) {
  const meta = [h("span", { class: "tag" }, t.type), h("span", {}, t.assignee || "类型池")];
  if (t.status !== "draft" && t.status !== "done" && t.status !== "cancelled") meta.unshift(pill(t.status));
  if (t.status === "cancelled") meta.unshift(pill("cancelled"));
  if (t.reject_count) meta.push(h("span", { class: "tag bad" }, `打回 ${t.reject_count}/${t.max_rejects}`));
  if (t.status === "done") meta.push(h("span", { class: t.merged ? "tag good" : "tag warn" }, t.merged ? "已合并" : "待合并"));
  if (t.depends_on.length) meta.push(h("span", { title: "依赖的任务" }, `↳ ${t.depends_on.map((d) => `T${d}`).join(" ")}`));
  return h("div", {
    class: `card${t.status === "cancelled" ? " muted" : ""}`,
    tabindex: 0,
    onclick: () => openTask(t.id),
    onkeydown: (e) => { if (e.key === "Enter") openTask(t.id); },
  },
    h("div", { class: "top" }, h("span", { class: "tid" }, `T${t.id}`)),
    h("div", { class: "title" }, t.title),
    h("div", { class: "meta" }, ...meta),
    (t.warnings || []).length ? h("div", { class: "warnline" }, "⚠ 没有能处理该类型的在线 agent") : null,
  );
}

function messageItem(m) {
  const to = m.recipient ? ` → ${m.recipient === "human" ? "你" : m.recipient}` : "";
  return h("li", { class: `msg${m.author === "human" ? " mine" : ""}` },
    h("div", { class: "who" }, h("b", {}, m.author === "human" ? "你" : m.author), to, " · ", fullTime(m.created_at)),
    rich(m.content));
}

function composer(target, draftKey, placeholder) {
  const ta = h("textarea", { placeholder, "aria-label": "留言内容" });
  ta.value = state.drafts[draftKey] || "";
  ta.addEventListener("input", () => { state.drafts[draftKey] = ta.value; });
  const agents = (state.overview ? state.overview.agents : []).map((a) => [a.name, `只发给 ${a.name}`]);
  const select = h("select", { "aria-label": "收件人" },
    h("option", { value: "" }, target.task_id ? "发给相关 agent（执行者、验收者、主 agent）" : "发给主 agent"),
    ...agents.map(([v, label]) => h("option", { value: v }, label)));
  const send = h("button", { class: "btn btn-primary btn-sm", type: "button" }, "发送");
  send.onclick = async () => {
    if (!ta.value.trim()) { ta.focus(); return; }
    send.disabled = true;
    const ok = await act("/api/messages", { ...target, content: ta.value, recipient: select.value || null }, "已留言");
    send.disabled = false;
    if (ok) { delete state.drafts[draftKey]; ta.value = ""; }
  };
  return h("div", { class: "composer field" }, ta, h("div", { class: "row" }, select, send));
}

// ------------------------------------------------------------------ 抽屉：任务详情

function renderDrawer() {
  const drawer = $("drawer");
  const open = state.taskId !== null && state.task;
  drawer.hidden = !open;
  $("drawer-backdrop").hidden = !open;
  if (!open) return;
  const t = state.task;
  const scroll = drawer.querySelector(".drawer-body")?.scrollTop || 0;
  clear(drawer);

  drawer.append(h("div", { class: "drawer-head" },
    h("div", { class: "titles" },
      h("div", { class: "tid" }, `T${t.id} · 目标 G${t.goal_id}`),
      h("h2", {}, t.title),
      pill(t.status)),
    h("button", { class: "btn btn-ghost", type: "button", "aria-label": "关闭", onclick: closeTask }, "✕"),
  ));

  const body = h("div", { class: "drawer-body" });
  for (const w of t.warnings || []) body.append(h("div", { class: "banner warn" }, h("div", { class: "banner-body" }, "⚠ ", w)));
  if (t.escalation_reason) {
    body.append(h("div", { class: "banner danger" }, h("div", { class: "banner-body" },
      h("strong", {}, "已升级给主 agent"), t.escalation_reason)));
  }

  const deps = t.dependencies.length
    ? t.dependencies.map((d) => h("button", { class: "btn-link", type: "button", onclick: () => openTask(d.id) }, `T${d.id}（${STATUS_ZH[d.status] || d.status}）`))
    : ["无"];
  body.append(h("div", { class: "drawer-section kv" },
    kv("类型", t.type), kv("执行", t.assignee || "类型池"), kv("验收", t.reviewer || "—"),
    kv("打回", `${t.reject_count} / ${t.max_rejects}`), kv("依赖", ...joinNodes(deps, "、")),
    kv("合并", t.status === "done" ? (t.merged ? "已合并" : "待合并") : "—"),
  ));

  body.append(section("要求", h("div", { class: "box" }, rich(t.description || "（无）"))));

  const latest = t.reviews.length ? t.reviews[t.reviews.length - 1] : null;
  const crit = h("ol", { class: "criteria" });
  t.acceptance_criteria.forEach((c, i) => {
    const r = latest && latest.per_criterion[i] && latest.per_criterion[i].criterion === c ? latest.per_criterion[i] : null;
    crit.append(h("li", {}, h("span", {}, ...inlineCode(c)),
      r ? h("span", { class: `mark ${r.passed ? "pass" : "fail"}` }, r.passed ? "✓ 通过" : "✗ 未通过") : h("span", {})));
  });
  body.append(section(latest ? `验收标准（最近一次验收：${VERDICT_ZH[latest.verdict] || latest.verdict}）` : "验收标准", crit));

  const attempts = h("div", {});
  if (!t.submissions.length) attempts.append(h("p", { class: "muted-text" }, "还没有提交。"));
  for (const s of [...t.submissions].reverse()) attempts.append(attemptBlock(t, s));
  if (t.artifacts.some((a) => a.submission_id == null) || t.reviews.some((r) => r.submission_id == null)) {
    attempts.append(attemptBlock(t, null));
  }
  body.append(section("提交与验收", attempts));

  const msgs = h("ul", { class: "msg-list" });
  if (!t.messages.length) msgs.append(h("li", { class: "muted-text" }, "还没有留言。"));
  for (const m of t.messages) msgs.append(messageItem(m));
  body.append(section("留言", msgs, composer({ task_id: t.id }, `task-${t.id}`, "给这个任务的 agent 留言")));
  drawer.append(body);

  if (!TERMINAL.has(t.status)) {
    drawer.append(h("div", { class: "drawer-foot" },
      h("button", { class: "btn btn-danger", type: "button", onclick: () => cancelTask(t) }, "取消任务")));
  }
  body.scrollTop = scroll;
}

function kv(k, ...v) { return h("div", {}, h("div", { class: "k" }, k), h("div", { class: "v" }, ...v)); }
function section(title, ...children) { return h("div", { class: "drawer-section" }, h("h3", {}, title), ...children); }
function joinNodes(nodes, sep) { return nodes.flatMap((n, i) => (i ? [sep, n] : [n])); }

const SUB_ZH = {
  preparing: "准备中", queued: "排队中", reviewing: "验收中", passed: "通过", rejected: "打回",
  criteria_unclear: "标准不清", superseded: "已被替代", cancelled: "已取消", failed: "发布失败", legacy: "历史",
};
const SUB_TAG = { passed: "good", rejected: "bad", criteria_unclear: "warn", reviewing: "warn", queued: "", superseded: "", failed: "bad" };

/** 版本的调度状态、SHA、替代和合并关系。 */
function submissionTags(t, s) {
  const tags = [" "];
  if (s.status) tags.push(h("span", { class: `tag ${SUB_TAG[s.status] || ""}` }, SUB_ZH[s.status] || s.status), " ");
  if (s.sha) tags.push(h("span", { class: "tag mono", title: s.sha }, s.sha.slice(0, 12)), " ");
  if (s.superseded_by) tags.push(h("span", { class: "tag" }, `被 S${s.superseded_by} 替代`), " ");
  if (s.id === t.latest_submission_id) tags.push(h("span", { class: "tag" }, "最新"), " ");
  if (s.id === t.merged_submission_id) tags.push(h("span", { class: "tag good" }, "已合并"));
  return h("span", {}, ...tags);
}

function attemptBlock(t, s) {
  const arts = t.artifacts.filter((a) => s ? a.submission_id === s.id : a.submission_id == null);
  const reviews = t.reviews.filter((r) => s ? r.submission_id === s.id : r.submission_id == null);
  const block = h("div", { class: "attempt" },
    h("div", { class: "attempt-head" }, h("span", {}, h("strong", {}, s ? `第 ${s.attempt} 次提交 S${s.id} · ${s.created_by}` : "未关联的历史记录"),
      s ? submissionTags(t, s) : null),
      s ? h("span", { class: "when" }, fullTime(s.created_at)) : null),
    h("div", { class: "attempt-body" }, rich(s ? s.summary : "旧数据的轮次不能唯一定位提交。以下记录单独保留，未归入某次提交。"),
      arts.length ? h("div", { class: "artifacts" }, ...arts.map((a) =>
        h("span", { class: "tag mono", title: a.description || a.kind }, `${a.kind}: ${a.value}`))) : null),
  );
  for (const r of reviews) {
    const verdictClass = r.verdict === "pass" ? "good" : r.verdict === "reject" ? "bad" : "warn";
    block.append(h("div", { class: "review" },
      h("div", { class: "review-head" }, h("span", { class: `tag ${verdictClass}` }, VERDICT_ZH[r.verdict] || r.verdict),
        h("span", {}, `验收人 ${r.reviewer}`), h("span", { class: "muted-text" }, fullTime(r.created_at))),
      r.per_criterion.length ? h("ul", { class: "pc" }, ...r.per_criterion.map((pc) =>
        h("li", {}, h("span", { class: `mark ${pc.passed ? "pass" : "fail"}` }, pc.passed ? "✓" : "✗"),
          h("span", {}, ...inlineCode(pc.criterion), h("span", { class: "ev" }, ...inlineCode(pc.evidence)))))) : null,
      r.comments ? h("div", { class: "comments" }, rich(r.comments)) : null,
    ));
  }
  return block;
}

// ------------------------------------------------------------------ 右栏

function renderAgents() {
  const list = clear($("agent-list"));
  const agents = state.overview.agents;
  if (!agents.length) {
    list.append(h("li", { class: "muted-text" }, "还没有 agent 接入。",
      h("button", { class: "btn-link", type: "button", onclick: () => openSetup("wizard") }, "开始配置")));
    return;
  }
  for (const a of agents) {
    const line = [h("span", {}, AGENT_STATUS_ZH[a.status] || a.status)];
    if (a.busy_with.length) {
      line.push("· 正在处理", ...a.busy_with.map((id) => h("button", { class: "btn-link", type: "button", onclick: () => openTaskAnywhere(id) }, `T${id}`)));
    } else {
      line.push(`· ${ago(a.last_seen)}活动`);
    }
    list.append(h("li", { class: "agent" },
      h("span", { class: `dot ${a.status}`, title: AGENT_STATUS_ZH[a.status] }),
      h("div", { class: "body" },
        h("div", { class: "name" }, a.name, h("span", { class: "role" }, ROLE_ZH[a.role] || a.role)),
        a.role !== "reviewer" ? h("div", { class: "line" },
          ...(a.types.length ? a.types.map((t) => h("span", { class: "tag" }, t)) : [h("span", { class: "tag" }, "通用")]),
          h("button", { class: "btn-link", type: "button", onclick: () => editTypes(a) }, "修改")) : null,
        h("div", { class: "line" }, ...line,
          h("button", { class: a.runtime && a.runtime.state === "auth_required" ? "btn btn-primary btn-sm" : "btn-link",
                        type: "button", onclick: () => loginAgent(a) }, "登录")),
        runtimeLine(a.runtime),
        usageLine((state.overview.usage || {}).by_agent?.[a.name]),
      )));
  }
  renderQuotas();
}

const LOGIN_STATE_ZH = { authenticated: "已登录", unauthenticated: "未登录", not_required: "不需要登录", unknown: "未知" };

/** 登录（#30 第 4 步）：按 agent 自己给出的方式。终端登录在新窗口里进行；打不开窗口时给出命令。 */
async function loginAgent(a) {
  toast(`正在检查 ${a.name} 的登录状态…`);
  let st;
  try { st = await api(`/api/agents/${encodeURIComponent(a.name)}/login`); } catch (e) { toast(e.message, true); return; }
  const accounts = st.accounts && st.accounts.length ? `（${st.accounts.join("、")}）` : "";
  const intro = `当前：${LOGIN_STATE_ZH[st.state] || st.state}${accounts}` + (st.error ? `，检查失败：${st.error}` : "") +
    (st.missing_secrets && st.missing_secrets.length ? `。系统钥匙串里还没有 ${st.missing_secrets.join("、")}，在终端运行 agent-hub login ${a.name} --api-key ${st.missing_secrets[0]}` : "");
  if (!st.methods.length) { await confirmBox(`${a.name} 的登录`, intro + "。它没有给出登录方式，请按它自己的说明登录。", "知道了"); return; }
  const v = await modal({
    title: `${a.name} 的登录`, intro, submitLabel: "登录",
    fields: [{ name: "method", label: "登录方式", type: "select",
               options: st.methods.map((m) => [m.id, m.description ? `${m.name}：${m.description}` : m.name]) }],
  });
  if (!v) return;
  try {
    const r = await api(`/api/agents/${encodeURIComponent(a.name)}/login`, { method_id: v.method });
    if (r.type === "agent") toast(`已交给 ${a.name} 处理登录（可能会打开浏览器），完成后会自动继续`);
    else if (r.opened) toast(`已在${r.opened}里打开登录命令，完成后会自动继续`);
    else await confirmBox("请在终端里运行登录命令", `这台机器上打不开新的终端窗口。请在运行 agent-hub 的机器上执行：${r.command}`, "知道了");
  } catch (e) { toast(e.message, true); }
}

function tokens(n) {
  if (n == null) return "-";
  return n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : String(n);
}

/** 用量（#30 第 3 步）：数据来自 agent 自己报告的用量；没有报告的不估算。 */
function usageLine(u) {
  if (!u) return null;
  const cost = u.costs.length ? u.costs.map((c) => `${c.amount.toFixed(2)} ${c.currency}`).join(" + ") : "未报告";
  const title = `共 ${u.runs} 轮，其中 ${u.reported} 轮报告了用量、${u.cost_reported} 轮报告了费用\n` +
    `输入 ${tokens(u.input_tokens)} · 输出 ${tokens(u.output_tokens)} · 缓存读 ${tokens(u.cache_read_tokens)} · 缓存写 ${tokens(u.cache_write_tokens)}`;
  return h("div", { class: "line", title },
    h("span", {}, `用量：${tokens(u.total_tokens)} tokens`),
    h("span", {}, `· 费用 ${cost}${u.costs.length && u.cost_reported < u.runs ? "（部分）" : ""}`));
}

function renderQuotas() {
  const quotas = (state.overview.usage || {}).quotas || [];
  $("quota-panel").hidden = !quotas.length;
  const list = clear($("quota-list"));
  for (const q of quotas) {
    const name = q.label || (q.source.startsWith("agent:") ? q.source.slice(6) : "未知账号");
    const blocked = q.blocked_until && q.blocked_until * 1000 > Date.now();
    const rows = q.windows.length ? q.windows.map((w) => {
      const pct = w.utilization == null ? null : Math.round(w.utilization * 100);
      const reset = w.resets_at ? `${fullTime(new Date(w.resets_at * 1000).toISOString())} 重置` : "";
      return h("div", { class: "quota-window" },
        h("div", { class: "line" }, h("span", {}, w.name), h("span", {}, pct == null ? "占用未知" : `${pct}%`), h("span", { class: "muted-text" }, reset)),
        h("div", { class: "bar" }, h("div", { class: `fill ${pct != null && pct >= 90 ? "high" : ""}`, style: { width: `${pct ?? 0}%` } })));
    }) : [h("div", { class: "line muted-text" }, "agent 没有提供额度信息")];
    list.append(h("li", { class: "quota" },
      h("div", { class: "name" }, name, blocked ? h("span", { class: "tag warn" }, "已用完") : null),
      h("div", { class: "line muted-text" }, q.agents.join("、")),
      ...rows));
  }
}

const RUNTIME_ZH = { idle: "等待工作", running: "运行中", backoff: "等待重试", rate_limited: "用量上限", auth_required: "等待登录", failed: "已暂停", stopped: "已停止" };
const RUNTIME_TAG = { idle: "", running: "good", backoff: "warn", rate_limited: "warn", auth_required: "warn", failed: "bad", stopped: "" };

/** 守护进程托管状态（agent-hub up）。没被托管过的 agent 不显示。 */
function runtimeLine(r) {
  if (!r) return null;
  const supervised = r.supervised || r.state === "stopped";
  const state = supervised ? r.state : "unsupervised";
  const label = supervised ? (RUNTIME_ZH[r.state] || r.state) : "未托管";
  const parts = [h("span", { class: `tag ${RUNTIME_TAG[state] || ""}`, title: "agent-hub up 守护进程的托管状态" }, `进程：${label}`)];
  if (r.run_count) parts.push(h("span", {}, `第 ${r.run_count} 轮`));
  if (r.failures) parts.push(h("span", { class: "tag bad" }, `连续失败 ${r.failures}`));
  if (r.detail && supervised) parts.push(h("span", { class: "detail-text", title: r.detail }, r.detail));
  return h("div", { class: "line" }, ...parts);
}

async function loadInbox() {
  const data = await api("/api/inbox");
  const list = clear($("inbox"));
  const msgs = [...data.messages].reverse();
  const unread = msgs.filter((m) => m.unread).length;
  $("inbox-count").hidden = !unread;
  $("inbox-count").textContent = unread;
  $("mark-read-btn").hidden = !unread;
  if (!msgs.length) list.append(h("li", { class: "muted-text" }, "agent 需要你决定时，会在这里留言。"));
  for (const m of msgs.slice(0, 20)) {
    const where = m.task_id ? `T${m.task_id}` : m.goal_id ? `G${m.goal_id}` : "";
    list.append(h("li", { class: m.unread ? "unread" : "" },
      h("div", { class: "who" }, `${m.author} · ${where ? where + " · " : ""}${ago(m.created_at)}`),
      h("div", {}, m.content),
      where ? h("button", { class: "btn-link", type: "button", onclick: () => (m.task_id ? openTaskAnywhere(m.task_id) : selectGoal(m.goal_id)) }, "查看") : null,
    ));
  }
}

function eventItem(e, fresh) {
  const refs = [];
  if (e.goal_id) refs.push(h("button", { class: "btn-link", type: "button", onclick: () => selectGoal(e.goal_id) }, `G${e.goal_id}`));
  if (e.task_id) refs.push(h("button", { class: "btn-link", type: "button", onclick: () => openTaskAnywhere(e.task_id) }, `T${e.task_id}`));
  return h("li", { class: fresh ? "fresh" : "", title: fullTime(e.created_at) },
    h("span", { class: "t" }, clock(e.created_at)),
    h("span", { class: "what" }, h("b", {}, e.actor === "human" ? "你" : e.actor), " ", EVENT_ZH[e.kind] || e.kind, " ", ...joinNodes(refs, " "),
      e.detail ? h("span", { class: "detail", title: e.detail }, e.detail) : null),
  );
}

function addEvents(events, fresh) {
  const list = $("events");
  for (const e of events) list.prepend(eventItem(e, fresh));
  while (list.children.length > 150) list.lastChild.remove();
}

// ------------------------------------------------------------------ 操作

// 主 agent 分管的分类（issue #15）：[分类, 说明] 列表
function categoryOptions(blankLabel) {
  const orchs = (state.overview ? state.overview.agents : []).filter((a) => a.role === "orchestrator");
  const byCat = new Map();
  for (const o of orchs) for (const c of o.types) byCat.set(c, [...(byCat.get(c) || []), o.name]);
  return [["", blankLabel], ...[...byCat].sort().map(([c, names]) => [c, `${c}（${names.join("、")} 分管）`])];
}

async function newGoal() {
  const cats = categoryOptions("不选（交给通用主 agent）");
  const v = await modal({
    title: "新建目标",
    intro: "写清楚要做什么、技术约束和交付要求。主 agent 会据此拆分任务，拆完后由你审批。",
    fields: [
      { name: "title", label: "标题", required: true, placeholder: "例如：给待办应用加上搜索功能" },
      { name: "description", label: "详细说明", type: "textarea", placeholder: "背景、功能要求、技术约束、验收方式……" },
      ...(cats.length > 1 ? [{ name: "category", label: "分类", type: "select", options: cats,
        hint: "交给分管这个分类的主 agent；同一分类有多个时交给最空闲的" }] : []),
    ],
    submitLabel: "提交目标",
  });
  if (!v) return;
  try {
    const g = await api("/api/goals", v);
    toast(`已创建 G${g.id}，${g.owner ? `由 ${g.owner} 负责拆分` : "主 agent 会来拆分"}`);
    state.goalId = g.id;
    await refreshAll();
  } catch (e) { toast(e.message, true); }
}

async function approvePlan(g) {
  const warnings = g.tasks.flatMap((t) => t.warnings || []);
  const intro = `批准后 ${g.tasks.filter((t) => t.status === "draft").length} 个草稿任务会进入执行队列。` +
    (warnings.length ? `注意：有 ${warnings.length} 条警告，部分任务可能没人能接。` : "");
  if (await confirmBox(`批准 G${g.id} 的拆分？`, intro, "批准")) await act(`/api/goals/${g.id}/approve`, {}, "已批准拆分");
}
async function rejectPlan(id) {
  const v = await modal({
    title: `打回 G${id} 的拆分`, intro: "主 agent 会根据你的意见修改后重新提交。",
    fields: [{ name: "message", label: "需要修改什么", type: "textarea", required: true }], submitLabel: "打回",
  });
  if (v) await act(`/api/goals/${id}/reject`, v, "已打回，主 agent 会修改");
}
async function acceptGoal(id) {
  if (await confirmBox(`确认交付 G${id}？`, "确认后这个目标就算完成了。之后发现问题，还可以重新打开。", "确认交付")) {
    await act(`/api/goals/${id}/accept`, {}, "已确认交付");
  }
}
async function reopenGoal(id) {
  const v = await modal({
    title: `重新打开 G${id}`, intro: "主 agent 会根据你的说明补充任务。",
    fields: [{ name: "message", label: "还需要做什么", type: "textarea", required: true }], submitLabel: "重新打开",
  });
  if (v) await act(`/api/goals/${id}/reopen`, v, "已重新打开");
}
async function cancelGoal(id) {
  if (await confirmBox(`取消 G${id}？`, "目标下所有未完成的任务都会被取消，这个操作不能撤销。", "取消目标", true)) {
    await act(`/api/goals/${id}/cancel`, {}, "已取消目标");
  }
}
async function cancelTask(t) {
  const v = await modal({
    title: `取消 T${t.id}？`, intro: "取消后不能恢复。如果有其他任务依赖它，主 agent 会收到提醒。",
    fields: [{ name: "message", label: "原因（可选）", type: "textarea" }], submitLabel: "取消任务", danger: true,
  });
  if (v) await act(`/api/tasks/${t.id}/cancel`, v, "已取消任务");
}
async function editTypes(a) {
  const orch = a.role === "orchestrator";
  const v = await modal({
    title: `修改 ${a.name} 的${orch ? "分管分类" : "任务类型"}`, intro: "立即生效，不需要重启 agent。",
    fields: [{ name: "types", label: orch ? "分管的分类" : "任务类型", value: a.types.join(", "), required: !orch,
      hint: orch ? "用逗号分隔，例如：frontend, docs；留空表示通用主 agent" : "用逗号分隔，例如：backend, frontend, docs" }],
    submitLabel: "保存",
  });
  if (!v) return;
  const types = v.types.split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
  await act(`/api/agents/${encodeURIComponent(a.name)}/types`, { types }, orch ? "已修改分管分类" : "已修改任务类型");
}
async function assignGoal(g) {
  const orchs = state.overview.agents.filter((a) => a.role === "orchestrator");
  const categories = categoryOptions("不分类");
  if (g.category && !categories.some(([category]) => category === g.category)) {
    categories.push([g.category, `${g.category}（当前分类）`]);
  }
  const v = await modal({
    title: `改派 G${g.id}`, intro: "指定负责的主 agent；选“按分类重新分派”时，按下面的分类交给分管的主 agent。",
    fields: [
      { name: "owner", label: "负责的主 agent", type: "select", value: "",
        options: [["", "按分类重新分派"], ...orchs.map((o) => [o.name, `${o.name}（${o.types.join("、") || "通用"}）`])] },
      { name: "category", label: "分类", type: "select", value: g.category || "", options: categories },
      { name: "message", label: "原因（可选，会留言给接手的主 agent）", type: "textarea" },
    ],
    submitLabel: "改派",
  });
  if (!v) return;
  const body = v.owner ? { owner: v.owner, message: v.message } : { category: v.category, message: v.message };
  await act(`/api/goals/${g.id}/assign`, body, "已改派");
}

// ------------------------------------------------------------------ 导航

function writeHash() {
  const parts = [];
  if (state.goalId) parts.push(`g${state.goalId}`);
  if (state.taskId) parts.push(`t${state.taskId}`);
  const hash = parts.length ? `#${parts.join("/")}` : "";
  if (location.hash !== hash) history.replaceState(null, "", hash || location.pathname);
}
function readHash() {
  const g = location.hash.match(/g(\d+)/);
  const t = location.hash.match(/t(\d+)/);
  return { goalId: g ? Number(g[1]) : null, taskId: t ? Number(t[1]) : null };
}

async function selectGoal(id, taskId = null) {
  state.goalId = id;
  state.taskId = taskId;
  state.task = null;
  await loadGoal();
  if (taskId) await loadTask();
  renderGoalList();
  renderDrawer();
  writeHash();
}
async function openTask(id) {
  state.taskId = id;
  await loadTask();
  renderDrawer();
  writeHash();
}
async function openTaskAnywhere(id) {
  try {
    const t = await api(`/api/tasks/${id}`);
    if (t.goal_id !== state.goalId) await selectGoal(t.goal_id, id);
    else await openTask(id);
  } catch (e) { toast(e.message, true); }
}
function closeTask() {
  state.taskId = null;
  state.task = null;
  renderDrawer();
  writeHash();
}

// ------------------------------------------------------------------ 引导界面和 agent 管理（#30 第 5 步）

const SETUP_STEPS = ["环境检查", "选择 agent 和角色", "放行域名", "登录", "完成"];
const CHECK_MARK = { true: "✓", false: "✗", null: "!" };
const ROLE_HINT = {
  orchestrator: "把目标拆成任务、分派和协调；可以有多个，各自分管一些分类",
  worker: "按任务类型领取并完成任务；同一种 agent 可以开多个实例",
  reviewer: "按验收标准检查提交，决定通过或打回",
};

const setup = {
  mode: null, // "wizard" | "manage"
  step: 0,
  info: null, // /api/setup
  env: null,
  candidates: null,
  login: {}, // 名字 -> 登录状态（null 表示检查中）
  dismissed: false,
  busy: false,
};

async function openSetup(mode, step = 0) {
  setup.mode = mode;
  setup.step = step;
  $("layout").hidden = true;
  $("setup").hidden = false;
  $("manage-btn").hidden = true;
  await loadSetup();
}

function closeSetup() {
  setup.mode = null;
  setup.dismissed = true;
  $("setup").hidden = true;
  $("layout").hidden = false;
  $("manage-btn").hidden = false;
  refreshAll().catch(() => {});
}

async function loadSetup() {
  try { setup.info = await api("/api/setup"); } catch (e) { toast(e.message, true); }
  renderSetup();
}

function goStep(i) {
  setup.step = Math.max(0, Math.min(i, SETUP_STEPS.length - 1));
  renderSetup();
}

function renderSetup() {
  const root = clear($("setup"));
  const wizard = setup.mode === "wizard";
  const steps = wizard ? SETUP_STEPS : SETUP_STEPS.slice(0, 4);
  root.append(h("div", { class: "setup-head" },
    h("div", {},
      h("h1", {}, wizard ? "欢迎使用 agent-hub" : "Agent 管理"),
      h("p", { class: "muted-text" }, wizard
        ? "先把要协作的 agent 配置好：检查环境，选择本机的 agent 并安排角色，放行它们的模型服务，再登录。随时可以在“Agent 管理”里修改。"
        : "增删 agent、修改角色和任务类型、放行域名、重新登录。运行中的守护进程会自动跟上这里的修改。")),
    wizard ? h("button", { class: "btn btn-ghost btn-sm", type: "button", onclick: closeSetup }, "稍后再配置")
           : h("button", { class: "btn", type: "button", onclick: closeSetup }, "返回看板")));
  root.append(h("ol", { class: "stepper" }, ...steps.map((name, i) =>
    h("li", { class: i === setup.step ? "current" : (wizard && i < setup.step ? "done" : "") },
      h("button", { type: "button", class: "btn-link", disabled: wizard && i > setup.step, onclick: () => goStep(i) },
        h("span", { class: "num" }, String(i + 1)), name)))));
  const body = h("div", { class: "setup-body" });
  root.append(body);
  [stepEnvironment, stepAgents, stepDomains, stepLogin, stepFinish][setup.step](body);
  if (wizard && setup.step < 4) {
    const canNext = setup.step !== 1 || (setup.info && setup.info.instances.length > 0);
    root.append(h("div", { class: "setup-nav" },
      setup.step > 0 ? h("button", { class: "btn", type: "button", onclick: () => goStep(setup.step - 1) }, "上一步") : h("span"),
      h("button", { class: "btn btn-primary", type: "button", disabled: !canNext, onclick: () => goStep(setup.step + 1) },
        setup.step === 1 && !canNext ? "先接入至少一个 agent" : "下一步")));
  }
}

// 第 1 步：环境检查（doctor 的结果）
function stepEnvironment(body) {
  body.append(h("div", { class: "section-head" }, h("h2", {}, "环境检查"),
    h("button", { class: "btn btn-sm", type: "button", onclick: () => { setup.env = null; renderSetup(); } }, "重新检查")));
  if (!setup.env) {
    body.append(h("p", { class: "muted-text" }, "检查中…"));
    api("/api/setup/environment").then((r) => { setup.env = r; renderSetup(); }).catch((e) => toast(e.message, true));
    return;
  }
  // 引导时只看环境本身；“agent”“登录”两行是给命令行的提示，后面几步会处理
  const checks = setup.env.checks.filter((c) => setup.mode === "manage" ? c.what !== "agent" : !c.agent && !["agent", "登录"].includes(c.what));
  body.append(h("ul", { class: "check-list" }, ...checks.map((c) =>
    h("li", { class: `check ok-${c.ok}` }, h("span", { class: "mark" }, CHECK_MARK[c.ok]),
      h("div", {}, h("b", {}, c.what), c.detail ? h("div", { class: "detail" }, ...inlineCode(c.detail)) : null)))));
  if (setup.env.problems.length) {
    body.append(h("p", { class: "banner-text warn" }, `有 ${setup.env.problems.length} 项需要处理（标 ✗ 的）。处理后点“重新检查”；也可以先继续配置。`));
  } else {
    body.append(h("p", { class: "banner-text good" }, "环境没有问题。"));
  }
}

// 第 2 步：选择 agent 并安排角色
function stepAgents(body) {
  const info = setup.info || { instances: [] };
  body.append(h("div", { class: "section-head" }, h("h2", {}, "已接入的实例")));
  if (!info.instances.length) body.append(h("p", { class: "muted-text" }, "还没有接入。从下面选择本机的 agent，按角色接入。"));
  const missing = (info.missing_roles || []);
  if (info.instances.length && missing.length) {
    body.append(h("p", { class: "banner-text warn" }, `还没有${missing.map((r) => ROLE_ZH[r]).join("、")}：没有它，相关的工作不会有人处理。`));
  }
  body.append(h("ul", { class: "instance-list" }, ...info.instances.map(instanceRow)));
  body.append(addAgentForm());
  body.append(candidateList());
}

function instanceRow(a) {
  const typesLabel = a.role === "worker" ? "任务类型" : "分管分类";
  return h("li", { class: "instance" },
    h("div", { class: "body" },
      h("div", { class: "name" }, a.name, h("span", { class: "role" }, ROLE_ZH[a.role] || a.role),
        a.agent_name ? h("span", { class: "tag" }, a.agent_name) : null,
        a.sandbox === false ? h("span", { class: "tag warn" }, "无沙箱") : null),
      a.role !== "reviewer" ? h("div", { class: "line" }, `${typesLabel}：`,
        ...(a.types.length ? a.types.map((t) => h("span", { class: "tag" }, t)) : [h("span", { class: "tag" }, "通用")]),
        h("button", { class: "btn-link", type: "button", onclick: () => editTypes(a).then(loadSetup) }, "修改")) : null,
      (a.problems || []).length ? h("div", { class: "line bad-text" }, `无法启动：${a.problems.join("；")}`) : null,
      a.problem ? h("div", { class: "line bad-text" }, a.problem) : null),
    h("button", { class: "btn btn-danger btn-sm", type: "button", onclick: () => removeInstance(a) }, "移除"));
}

async function removeInstance(a) {
  if (!(await confirmBox(`移除 ${a.name}`, "还没开始的任务退回类型池，它负责的目标交给通用主 agent；进行中的工作要先完成或取消。历史记录保留。", "移除", true))) return;
  try {
    const r = await api(`/api/agents/${encodeURIComponent(a.name)}/remove`, {});
    toast(`已移除 ${a.name}` + (r.released_tasks.length ? `，退回 ${r.released_tasks.length} 个任务` : ""));
  } catch (e) { toast(e.message, true); }
  await loadSetup();
}

function addAgentForm() {
  const runnable = (setup.candidates ? setup.candidates.agents : []).filter((c) => c.runnable);
  const role = h("select", { id: "add-role" }, ...Object.entries(ROLE_ZH).map(([v, l]) => h("option", { value: v }, l)));
  const missing = (setup.info && setup.info.missing_roles) || [];
  if (missing.length) role.value = missing[0]; // 默认先补上还缺的角色
  const agent = h("select", { id: "add-agent" },
    ...runnable.map((c) => h("option", { value: c.id }, `${c.name}（${c.status}）`)),
    h("option", { value: "" }, "自定义 ACP 启动命令…"));
  const name = h("input", { id: "add-name", type: "text", placeholder: "留空自动命名（lead、dev、qa…）", autocomplete: "off" });
  const types = h("input", { id: "add-types", type: "text", placeholder: "例如 backend,frontend", autocomplete: "off" });
  const command = h("input", { id: "add-command", type: "text", placeholder: "例如 my-agent --acp", autocomplete: "off" });
  const noSandbox = h("input", { id: "add-nosandbox", type: "checkbox" });
  const typesField = h("div", { class: "field" }, h("label", { for: "add-types" }, "任务类型（必填）"), types);
  const commandField = h("div", { class: "field" }, h("label", { for: "add-command" }, "ACP 启动命令"), command);
  const sandboxField = h("label", { class: "check-inline" }, noSandbox,
    "这个 agent 不能在沙箱里运行；我确认无沙箱运行（agent-hub 无法限制它能写哪些文件、能否联网）");
  const roleHint = h("div", { class: "hint" });
  const sync = () => {
    const r = role.value;
    typesField.hidden = r === "reviewer";
    typesField.querySelector("label").textContent = r === "worker" ? "任务类型（必填，逗号分隔）" : "分管的分类（可不填，表示通用主 agent）";
    roleHint.textContent = ROLE_HINT[r];
    const c = runnable.find((x) => x.id === agent.value);
    commandField.hidden = agent.value !== "";
    sandboxField.hidden = !(c && !c.sandboxed);
  };
  role.onchange = sync;
  agent.onchange = sync;
  const submit = h("button", { class: "btn btn-primary", type: "submit" }, "接入");
  const form = h("form", { class: "add-form card-box" },
    h("h3", {}, "接入一个实例"),
    h("div", { class: "grid2" },
      h("div", { class: "field" }, h("label", { for: "add-role" }, "角色"), role, roleHint),
      h("div", { class: "field" }, h("label", { for: "add-agent" }, "用哪个 agent"), agent),
      h("div", { class: "field" }, h("label", { for: "add-name" }, "实例名字"), name),
      typesField),
    commandField, sandboxField,
    h("div", { class: "actions" }, submit));
  form.onsubmit = async (e) => {
    e.preventDefault();
    submit.disabled = true;
    try {
      const r = await api("/api/agents", {
        role: role.value, name: name.value.trim(), agent_id: agent.value || null,
        command: agent.value ? null : command.value.trim(), types: types.value,
        no_sandbox: noSandbox.checked && !sandboxField.hidden,
      });
      toast(`已接入 ${r.name}`);
      setup.candidates = null;
      await loadSetup();
    } catch (err) { toast(err.message, true); submit.disabled = false; }
  };
  sync();
  return form;
}

function candidateList() {
  const box = h("div", { class: "card-box" });
  box.append(h("div", { class: "section-head" }, h("h3", {}, "本机的 agent"),
    h("div", { class: "actions" },
      h("button", { class: "btn btn-sm", type: "button", onclick: () => loadCandidates(false) }, "重新扫描"),
      h("button", { class: "btn btn-sm", type: "button", title: "实际启动每个 agent 握手并新建一个会话（不发送任务）",
                    onclick: () => loadCandidates(true) }, "检查能否启动"))));
  if (!setup.candidates) {
    box.append(h("p", { class: "muted-text" }, "扫描中…"));
    loadCandidates(false);
    return box;
  }
  const list = setup.candidates.agents;
  if (!list.length) {
    box.append(h("p", { class: "muted-text" }, "本机没有发现支持 ACP 的 agent。安装一个后点“重新扫描”，或在上面用自定义启动命令接入。"));
    return box;
  }
  box.append(h("ul", { class: "candidate-list" }, ...list.map((c) => h("li", { class: "candidate" },
    h("div", { class: "name" }, c.name, h("span", { class: "muted-text" }, ` ${c.id} v${c.version}`)),
    h("div", { class: "line" },
      h("span", { class: c.installed ? "tag good" : "tag" }, c.status),
      c.sandboxed ? h("span", { class: "tag" }, "可在沙箱里运行") : h("span", { class: "tag warn" }, "不能在沙箱里运行"),
      c.connected.length ? h("span", { class: "tag" }, `已接入：${c.connected.join("、")}`) : null),
    c.runnable ? h("div", { class: "detail" }, `启动方式：${c.via}`) : h("div", { class: "detail bad-text" }, `无法启动：${c.problem}`),
    c.check ? h("div", { class: "detail" }, `检查结果：${c.check}`) : null))));
  return box;
}

async function loadCandidates(check) {
  if (check) toast("正在逐个启动 agent 检查，可能要一会儿…");
  try {
    setup.candidates = await api(`/api/setup/candidates${check ? "?check=1" : ""}`);
  } catch (e) {
    toast(e.message, true);
    setup.candidates = { agents: [] };
  }
  if (setup.mode && setup.step === 1) renderSetup();
}

// 第 3 步：放行模型服务的域名
function stepDomains(body) {
  const list = (setup.info ? setup.info.instances : []).filter((a) => a.agent);
  body.append(h("p", { class: "muted-text" },
    "agent 在 agent-hub 的沙箱里运行，只能连接放行的域名。放行它要用的模型服务；之后增删会立即同步给运行中的 agent。"));
  if (!list.length) { body.append(h("p", { class: "muted-text" }, "还没有接入 agent。")); return; }
  for (const a of list) {
    const box = h("div", { class: "card-box" }, h("h3", {}, a.name, h("span", { class: "role" }, a.agent_name || "")));
    if (!a.sandbox) {
      box.append(h("p", { class: "muted-text" }, "无沙箱运行，放行列表不起作用。"));
      body.append(box);
      continue;
    }
    const allowed = a.allowed_domains;
    box.append(h("div", { class: "line" }, "已放行：",
      ...(allowed.length ? allowed.map((d) => h("span", { class: "chip" }, d,
        h("button", { class: "chip-x", type: "button", title: `移除 ${d}`, onclick: () => changeDomains(a.name, { remove: [d] }) }, "×")))
        : [h("span", { class: "bad-text" }, "无（连不上模型服务）")])));
    const rest = a.suggested_domains.filter((d) => !allowed.includes(d));
    if (rest.length) {
      box.append(h("div", { class: "line" }, "建议：",
        ...rest.map((d) => h("button", { class: "chip chip-add", type: "button", onclick: () => changeDomains(a.name, { add: [d] }) }, `＋ ${d}`)),
        rest.length > 1 ? h("button", { class: "btn-link", type: "button", onclick: () => changeDomains(a.name, { add: rest }) }, "全部放行") : null));
    }
    const input = h("input", { type: "text", placeholder: "其他域名，例如 api.example.com", autocomplete: "off" });
    const form = h("form", { class: "inline-form" }, input, h("button", { class: "btn btn-sm", type: "submit" }, "放行"));
    form.onsubmit = (e) => { e.preventDefault(); if (input.value.trim()) changeDomains(a.name, { add: [input.value.trim()] }); };
    box.append(form);
    body.append(box);
  }
}

async function changeDomains(name, change) {
  try {
    const r = await api(`/api/agents/${encodeURIComponent(name)}/network`, change);
    toast(r.synced ? "已更新，已同步给运行中的会话" : "已更新");
  } catch (e) { toast(e.message, true); }
  await loadSetup();
}

// 第 4 步：登录
function stepLogin(body) {
  const list = (setup.info ? setup.info.instances : []).filter((a) => a.agent);
  body.append(h("div", { class: "section-head" },
    h("p", { class: "muted-text" }, "按每个 agent 自己给出的方式登录；也可以把 API key 存进系统钥匙串（不会写进配置文件或日志）。"),
    h("button", { class: "btn btn-sm", type: "button", onclick: () => { setup.login = {}; renderSetup(); } }, "全部重新检查")));
  if (!list.length) { body.append(h("p", { class: "muted-text" }, "还没有接入 agent。")); return; }
  for (const a of list) body.append(loginBox(a));
}

function checkLogin(name) {
  setup.login[name] = null;
  api(`/api/agents/${encodeURIComponent(name)}/login`)
    .then((st) => { setup.login[name] = st; })
    .catch((e) => { setup.login[name] = { state: "unknown", error: e.message, methods: [] }; })
    .finally(() => { if (setup.mode && setup.step === 3) renderSetup(); });
}

function loginBox(a) {
  const box = h("div", { class: "card-box" });
  if (!(a.name in setup.login)) checkLogin(a.name);
  const st = setup.login[a.name];
  const ok = st && ["authenticated", "not_required"].includes(st.state);
  box.append(h("div", { class: "section-head" },
    h("h3", {}, a.name, h("span", { class: "role" }, a.agent_name || ""),
      st ? h("span", { class: ok ? "tag good" : (st.state === "unauthenticated" ? "tag bad" : "tag warn") },
        (LOGIN_STATE_ZH[st.state] || st.state) + (st.accounts && st.accounts.length ? `（${st.accounts.join("、")}）` : ""))
         : h("span", { class: "tag" }, "检查中…")),
    h("button", { class: "btn btn-sm", type: "button", disabled: !st, onclick: () => { checkLogin(a.name); renderSetup(); } }, "重新检查")));
  if (!st) return box;
  if (st.error) box.append(h("p", { class: "detail bad-text" }, `检查失败：${st.error}`));
  if (st.missing_secrets && st.missing_secrets.length) {
    box.append(h("p", { class: "detail bad-text" }, `系统钥匙串里还没有：${st.missing_secrets.join("、")}`));
  }
  if (st.methods.length) {
    box.append(h("div", { class: "line" }, ok ? "换个方式登录：" : "登录方式：",
      ...st.methods.map((m) => h("button", { class: ok ? "btn btn-sm" : "btn btn-primary btn-sm", type: "button", title: m.description || "",
                                             onclick: () => startLogin(a.name, m) }, m.name))));
  } else if (!ok) {
    box.append(h("p", { class: "muted-text" }, "它没有给出登录方式：按它自己的说明登录，或在下面填 API key。"));
  }
  box.append(apiKeyForm(a, st));
  return box;
}

async function startLogin(name, m) {
  try {
    const r = await api(`/api/agents/${encodeURIComponent(name)}/login`, { method_id: m.id });
    if (r.type === "agent") toast(`已交给 ${name} 处理登录（可能会打开浏览器）。完成后点“重新检查”`);
    else if (r.opened) toast(`已在${r.opened}里打开登录命令。完成后点“重新检查”`);
    else await confirmBox("请在终端里运行登录命令", `这台机器上打不开新的终端窗口。请在运行 agent-hub 的机器上执行：${r.command}`, "知道了");
  } catch (e) { toast(e.message, true); }
}

function apiKeyForm(a, st) {
  const env = h("input", { type: "text", placeholder: "环境变量名，例如 ANTHROPIC_API_KEY", autocomplete: "off",
                           value: (st.missing_secrets && st.missing_secrets[0]) || "" });
  const value = h("input", { type: "password", placeholder: "API key", autocomplete: "new-password" });
  const saved = a.secret_env || [];
  const form = h("form", { class: "inline-form" }, env, value, h("button", { class: "btn btn-sm", type: "submit" }, "存进钥匙串"));
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (!env.value.trim() || !value.value) { toast("请填写变量名和 API key", true); return; }
    try {
      await api(`/api/agents/${encodeURIComponent(a.name)}/api-key`, { env: env.value.trim(), value: value.value });
      value.value = "";
      toast(`已把 ${env.value.trim()} 存进系统钥匙串`);
      checkLogin(a.name);
      await loadSetup();
    } catch (err) { toast(err.message, true); }
  };
  return h("details", { class: "key-box", open: !!(st.missing_secrets && st.missing_secrets.length) },
    h("summary", {}, "使用 API key", saved.length ? `（已保存：${saved.join("、")}）` : ""),
    form,
    saved.length ? h("div", { class: "line" }, ...saved.map((n) => h("button", { class: "btn-link", type: "button",
      onclick: async () => {
        if (!(await confirmBox(`删除 ${n}`, `从系统钥匙串删除 ${n}，${a.name} 之后不再使用它。`, "删除", true))) return;
        try { await api(`/api/agents/${encodeURIComponent(a.name)}/api-key/remove`, { env: n }); toast(`已删除 ${n}`); } catch (err) { toast(err.message, true); }
        checkLogin(a.name);
        await loadSetup();
      } }, `删除 ${n}`))) : null);
}

// 第 5 步：完成
function stepFinish(body) {
  const info = setup.info || { instances: [], missing_roles: [] };
  const notLogged = info.instances.filter((a) => setup.login[a.name] && !["authenticated", "not_required"].includes(setup.login[a.name].state));
  body.append(h("h2", {}, "准备就绪"));
  body.append(h("ul", { class: "check-list" },
    ...info.instances.map((a) => h("li", { class: "check" }, h("span", { class: "mark" }, "•"),
      h("div", {}, h("b", {}, a.name), ` ${ROLE_ZH[a.role]} · ${a.agent_name || ""}` +
        (a.types.length ? ` · ${a.types.join("、")}` : "") +
        (a.sandbox ? ` · 放行 ${a.allowed_domains.length} 个域名` : " · 无沙箱"))))));
  if (info.missing_roles.length) body.append(h("p", { class: "banner-text warn" }, `还没有${info.missing_roles.map((r) => ROLE_ZH[r]).join("、")}，相关的工作不会有人处理。`));
  const noDomains = info.instances.filter((a) => a.sandbox && !a.allowed_domains.length);
  if (noDomains.length) body.append(h("p", { class: "banner-text warn" }, `${noDomains.map((a) => a.name).join("、")} 没有放行任何域名，在沙箱里连不上模型服务。`,
    h("button", { class: "btn-link", type: "button", onclick: () => goStep(2) }, "去放行")));
  if (notLogged.length) body.append(h("p", { class: "banner-text warn" }, `${notLogged.map((a) => a.name).join("、")} 还没有登录：它们的工作会停在“等待登录”，登录后自动继续。`));
  const btn = h("button", { class: "btn btn-primary", type: "button" }, info.daemon ? "完成" : "完成并启动守护进程");
  btn.onclick = async () => {
    btn.disabled = true;
    try {
      const r = await api("/api/setup/finish", {});
      if (r.error) {
        await confirmBox("配置已保存，但守护进程没有启动", `${r.error}。处理后在终端运行 agent-hub up（日志：${r.log}）。`, "知道了");
      } else {
        toast(r.started ? `守护进程已在后台启动（pid ${r.daemon}）` : "配置完成，运行中的守护进程会自动托管新接入的 agent");
      }
      closeSetup();
    } catch (e) { toast(e.message, true); btn.disabled = false; }
  };
  body.append(h("div", { class: "setup-nav" },
    h("button", { class: "btn", type: "button", onclick: () => goStep(3) }, "上一步"), btn));
}

// ------------------------------------------------------------------ 加载与同步

async function loadOverview() {
  state.overview = await api("/api/overview");
  const st = state.overview.setup;
  if (st && !st.done && !setup.mode && !setup.dismissed) openSetup("wizard");
  renderAttention();
  renderGoalList();
  renderAgents();
}
async function loadGoal() {
  if (!state.goalId) { state.goal = null; renderMain(); return; }
  try {
    state.goal = await api(`/api/goals/${state.goalId}`);
  } catch {
    state.goalId = null;
    state.goal = null;
  }
  renderMain();
}
async function loadTask() {
  if (state.taskId === null) return;
  try {
    state.task = await api(`/api/tasks/${state.taskId}`);
  } catch {
    state.taskId = null;
    state.task = null;
  }
}

async function refreshAll() {
  // 用户正在输入时不重绘输入框所在区域，避免打断
  const typing = document.activeElement && ["TEXTAREA", "INPUT", "SELECT"].includes(document.activeElement.tagName)
    && !$("modal-backdrop").contains(document.activeElement);
  await loadOverview();
  await loadInbox();
  if (typing) return;
  await loadGoal();
  await loadTask();
  renderDrawer();
}
function scheduleRefresh() {
  clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(() => refreshAll().catch(() => {}), 150);
}

async function poll() {
  try {
    const data = await api(`/api/events?after=${state.lastEventId}&limit=200`);
    setLive(true);
    if (data.events.length) {
      addEvents(data.events, true);
      state.lastEventId = data.events[data.events.length - 1].id;
      scheduleRefresh();
    }
  } catch {
    setLive(false);
  }
  setTimeout(poll, POLL_MS);
}

async function init() {
  $("new-goal-btn").onclick = newGoal;
  $("manage-btn").onclick = () => openSetup("manage", 1);
  $("mark-read-btn").onclick = () => act("/api/inbox/read", {}, "已全部标为已读");
  $("drawer-backdrop").onclick = closeTask;
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("modal-backdrop").hidden && state.taskId !== null) closeTask();
  });
  window.addEventListener("hashchange", () => {
    const { goalId, taskId } = readHash();
    if (goalId !== state.goalId || taskId !== state.taskId) selectGoal(goalId, taskId);
  });

  try {
    await loadOverview();
    setLive(true);
  } catch (e) {
    setLive(false);
    clear($("main")).append(h("div", { class: "empty" }, h("h1", {}, "连不上看板服务"), h("p", {}, e.message)));
    setTimeout(init, 3000);
    return;
  }
  const initial = await api("/api/events?limit=60");
  addEvents(initial.events, false);
  state.lastEventId = initial.last_event_id;
  await loadInbox();

  // 默认打开：地址里指定的 > 需要处理的 > 最新的
  let { goalId, taskId } = readHash();
  if (!goalId) {
    const a = state.overview.attention;
    const pick = a.plan_review[0] || a.awaiting_acceptance[0];
    goalId = pick ? pick.id : (a.escalated[0] ? a.escalated[0].goal_id : null);
    if (!goalId && state.overview.goals.length) goalId = state.overview.goals[state.overview.goals.length - 1].id;
  }
  await selectGoal(goalId, taskId);
  setInterval(() => loadOverview().catch(() => setLive(false)), OVERVIEW_REFRESH_MS);
  setTimeout(poll, POLL_MS);
}

init();
