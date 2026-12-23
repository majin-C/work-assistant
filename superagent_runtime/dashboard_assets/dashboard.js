import { badge, card, cards, element, lane, link, node, request, stateLabels } from "./components.js?v=pause";
import { memoryPage, renderMemory } from "./memory.js";
import { repositoryPage } from "./repositories.js?v=6";
import { githubAccount } from "./github.js";
import { modelSettings } from "./model_settings.js";
import { renderSystemPrompt, systemPromptPage } from "./system_prompt.js";

const stepLabels = { routing: "Router", model: "Worker 模型", tool: "Worker 工具" };
const roles = { router: "Router", worker: "Worker", dream: "Dream" };
const pages = {
  repositories: ["仓库管理", "为飞书私聊或群聊绑定 GitHub 仓库，可选填验收命令"],
  tasks: ["任务状态", "查看各会话下的任务进度与执行记录"],
  execution: ["执行环节", "查看正在处理的工作、各队列及阻塞原因"],
  processes: ["进程状态", "查看本机进程、工作池容量和可立即执行的排队任务"],
  sessions: ["Session", "按角色查看会话、队首轮次和关联任务"],
  memory: ["Memory", "审阅长期记忆、候选及 Dream 运行记录"],
  systemPrompt: ["System Prompt", "编辑 Worker 的固定约束，保存到项目根目录 AGENTS.md"],
};
const pageSize = 12;
const { searchParams: params } = new URL(location.href);
const page = Object.hasOwn(pages, params.get("view")) ? params.get("view") : "tasks";
const taskId = page === "tasks" ? params.get("task") : null;
const selectedTurn = params.get("turn");
const filter = Object.hasOwn(stateLabels, params.get("state")) ? params.get("state") : "";
const role = Object.hasOwn(roles, params.get("role")) ? params.get("role") : "";
const sid = params.get("sid");
const archivedSessions = page === "sessions" && params.get("archived") === "1";
const offset = /^\d{1,12}$/.test(params.get("offset") ?? "") ? Number(params.get("offset")) : 0;
const view = element("view");
const toolbar = element("toolbar");
const notice = element("notice");
const connection = element("connection");

function pageLink(changes = {}) {
  const query = new URLSearchParams(page === "tasks" ? { state: filter, offset } : { view: page, role, offset });
  if (archivedSessions) query.set("archived", "1");
  for (const [key, value] of Object.entries(changes)) query.set(key, value ?? "");
  for (const key of Array.from(query.keys())) {
    if (!query.get(key) || (key === "offset" && query.get(key) === "0")) query.delete(key);
  }
  return query.size ? `/dashboard?${query}` : "/dashboard";
}

function sessionLink(role, id) {
  const query = new URLSearchParams({ view: "sessions" });
  if (role) query.set("role", role);
  if (id) query.set("sid", id);
  return `/dashboard?${query}`;
}

function chatLabel(type, name) {
  if (type === "github") return "GitHub · " + name;
  const kind = type === "group" ? "群聊" : "私聊";
  return name ? `${kind} · ${name}` : kind;
}

function statusNote(task) {
  if (task.state === "pausing") return "等待当前操作结束，后续步骤不会启动";
  if (task.state === "paused") return "已保留进度，继续后从原轮次接着执行";
  const block = task.blocked_on;
  if (block?.kind === "review") return block.tool ? `${block.tool} 结果待核对` : "执行结果待核对";
  if (block?.kind === "job") return `等待 ${block.tool ?? "工具作业"}`;
  // 等待飞书回答时任务已释放执行槽位。
  if (block?.kind === "user") return "等待用户在飞书回答";
  if (block?.kind === "session") return "等待子会话";
  return task.state === "waiting" ? "等待执行结果" : "—";
}

function table(columns, rows) {
  const grid = node("table");
  const header = grid.createTHead().insertRow();
  for (const label of columns) {
    const cell = node("th", label);
    cell.scope = "col";
    header.append(cell);
  }
  const body = grid.createTBody();
  for (const items of rows) {
    const row = body.insertRow();
    for (const item of items) {
      const cell = row.insertCell();
      cell.append(item);
    }
  }
  // 每轮单独持有自己的表格，更新一轮时不替换相邻的历史记录。
  const wrapper = node("div", undefined, "table-wrap");
  wrapper.append(grid);
  return wrapper;
}

function selectField(id, label, options, current, onChange) {
  const caption = node("label", label);
  caption.htmlFor = id;
  const select = node("select");
  select.id = id;
  for (const [value, text] of options) select.add(new Option(text, value));
  select.value = String(current);
  select.addEventListener("change", () => onChange(select.value));
  toolbar.replaceChildren(caption, select);
}

function paginate(hasMore) {
  const navigation = element("pagination");
  navigation.replaceChildren();
  if (offset) navigation.append(link("上一页", pageLink({ sid, offset: Math.max(0, offset - pageSize) })));
  if (offset || hasMore) navigation.append(node("span", `第 ${Math.floor(offset / pageSize) + 1} 页`));
  if (hasMore) navigation.append(link("下一页", pageLink({ sid, offset: offset + pageSize })));
  navigation.hidden = !offset && !hasMore;
}

// 每格对应一个可用名额。启动中与等待重启的槽位已经占用名额，不能算作空闲进程。
function poolCard(title, pool) {
  const panel = node("section", undefined, "surface worker-pool");
  const heading = node("div", undefined, "pool-head");
  const capacity = node("span", undefined, "pool-capacity");
  capacity.append(node("strong", pool.total), " / " + pool.max);
  const label = node("h2", title);
  // 零进程表示池正在等待事件，与监督器心跳丢失分开显示。
  if (pool.total === 0) label.append(" ", badge(pool.queued ? "waiting" : "idle", pool.queued ? "等待启动" : "等待唤醒"));
  heading.append(label, capacity);
  const meter = node("div", undefined, "pool-meter");
  meter.setAttribute("aria-hidden", "true");
  const stats = node("div", undefined, "pool-stats");
  const pending = pool.total - pool.busy - pool.idle;
  for (const [key, label, count] of [["busy", "忙碌", pool.busy], ["idle", "空闲", pool.idle],
    ["pending", "启动或重启中", pending], ["free", "", pool.max - pool.total]]) {
    for (let i = 0; i < count; i++) meter.append(node("span", undefined, key));
    if (!label || (key === "pending" && !count)) continue;
    const item = node("span", label + " ", key);
    item.append(node("strong", count));
    stats.append(item);
  }
  const queued = node("span", "排队待领取 ", "pool-queue");
  queued.append(node("strong", pool.queued));
  stats.append(queued);
  panel.append(heading, meter, stats);
  return panel;
}

function showProcesses({ online, pools, processes, idle_seconds: idleSeconds }) {
  if (!online) {
    view.replaceChildren(node("p", "暂无有效的启动器心跳，无法确认本机进程状态。", "surface empty"));
    return;
  }
  const cards = node("div", undefined, "pool-cards");
  cards.append(poolCard("Agent Worker", pools.agent), poolCard("Tool Worker", pools.tool));
  const policy = node("p", "任务入队后优先唤醒空闲进程，按需创建新进程。连续空闲 "
    + idleSeconds + " 秒后自动回收，两个池都可缩至 0。", "secondary pool-policy");
  const panel = node("section", undefined, "surface process-list");
  const heading = node("div", undefined, "pool-head");
  heading.append(node("h2", "进程明细"), node("span", "每 2 秒刷新", "secondary"));
  const names = { supervisor: "进程监督器", router: "HTTP API", "router-agent": "Router", dream: "Dream", feishu: "飞书接入", "pr-watch": "GitHub PR 监听" };
  const states = { busy: "忙碌", idle: "空闲", starting: "启动中", restarting: "等待重启", running: "运行中" };
  const rows = processes.map((p) => {
    const title = node("div", undefined, "process-name");
    const name = p.name.replace(/^agent-/, "Agent Worker ").replace(/^tool-/, "Tool Worker ");
    title.append(node("strong", names[p.name] ?? name));
    if (p.elastic) title.append(badge("running", "按需"));
    const state = node("div", undefined, "process-state");
    state.append(badge(p.state, states[p.state]));
    if (p.elastic && p.state === "idle") state.append(node("small", "已空闲 " + p.idle_for + " 秒"));
    // 仅业务任务生成可点击的轮次链接。其他角色不暴露消息原文、命令行或环境变量。
    let task = "—";
    if (p.turn_id) {
      const label = [p.tool, p.title, "轮次 #" + p.turn_id].filter(Boolean).join(" · ");
      task = p.task_id ? link(label, "/dashboard?task=" + encodeURIComponent(p.task_id) + "&turn=" + p.turn_id) : label;
    }
    const seconds = p.uptime;
    const uptime = seconds == null ? "—" : [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60]
      .map((part) => String(part).padStart(2, "0")).join(":");
    return [title, node("span", p.pid ?? "—", "mono"), state, task, node("span", uptime, "mono")];
  });
  panel.append(heading, table(["进程", "PID", "状态", "当前任务", "运行时长"], rows));
  view.replaceChildren(cards, policy, panel);
}

function showBoard({ columns, has_more: more }) {
  const board = node("div", undefined, "board");
  for (const [key, title] of [["queued", "待开始"], ["active", "进行中"], ["closed", "已结束"]]) {
    const column = columns[key];
    const section = lane(title, column.total, key);
    const rows = column.tasks.map((task) => {
      const item = card(task.title ?? "未命名任务", task.state, pageLink({ task: task.task_id }));
      item.append(node("p", chatLabel(task.chat_type, task.chat_name)));
      const note = statusNote(task);
      if (note !== "—") item.append(node("p", note));
      for (const job of task.background_jobs) item.append(node("p", `后台 ${job.tool} · ${stateLabels[job.state]}`));
      return item;
    });
    cards(section, rows, "此列暂无任务");
    board.append(section);
  }
  view.replaceChildren(board);
  paginate(more);
}

function duration(ms) {
  if (ms === null) return "—";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  if (ms < 60000) return `${(ms / 1000).toFixed(1)} 秒`;
  return `${Math.floor(ms / 60000)} 分 ${Math.floor(ms % 60000 / 1000)} 秒`;
}

function resumeButton(task, turn, epoch) {
  // 用所见任务、轮次和认领代次提交，避免双击或旧标签页把下一次失败也自动重试。
  const button = node("button", "从失败的模型步骤续跑", "primary");
  button.type = "button";
  button.addEventListener("click", async () => {
    button.disabled = true;
    button.textContent = "正在重新排队…";
    try {
      await request(`/api/dashboard/tasks/${encodeURIComponent(task.task_id)}/turns/${turn}/resume?epoch=${epoch}`, {});
      button.textContent = "已提交续跑";
    } catch (error) {
      button.disabled = false;
      button.textContent = "重新提交续跑";
      button.nextElementSibling.textContent = error.message;
    }
    // 服务器复用原 ID，直接刷新当前详情页，保留此前的失败记录供对照。
    await refresh(true);
  });
  return button;
}

function showDetail(data) {
  const { task, turns, selected_turn: turn } = data;
  element("page-title").textContent = task.title ?? "未命名任务";
  const meta = element("task-meta");
  meta.replaceChildren(badge(task.state), node("span", chatLabel(task.chat_type, task.chat_name)));
  const reason = statusNote(task);
  if (reason !== "—") meta.append(node("span", reason));
  // 按钮随任务详情轮询刷新，允许用户在当前操作结束前撤销暂停。
  const paused = ["paused", "pausing"].includes(task.state);
  if (task.can_pause || paused) {
    const button = node("button", paused ? "继续任务" : "暂停任务", "primary");
    button.type = "button";
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const action = paused ? "continue" : "pause";
        await request(`/api/dashboard/tasks/${encodeURIComponent(task.task_id)}/${action}`, {});
      } catch (error) {
        window.alert(error.message);
      }
      await refresh(true);
    });
    meta.append(button);
  }
  meta.hidden = false;

  // 后端返回本任务全部轮次（新到旧）及一轮完整时间线。序号按任务内顺序计算，
  // 全局 ID 只用于查询和链接，不能用 ID 的差值推算中间缺了多少轮。
  const initial = !view.classList.contains("turn-history");
  if (initial) {
    view.classList.add("turn-history");
    view.replaceChildren();
  }
  toolbar.replaceChildren(node("h2", "执行历史"), node("span", `共 ${turns.length} 轮`, "count"));
  if (!turns.length) {
    view.replaceChildren(node("p", "当前任务还没有执行轮次。", "empty"));
    return;
  }
  view.querySelector(":scope > .empty")?.remove();
  if (turns.length > 1) {
    const failures = turns.filter((item) => item.state === "failed").length;
    if (failures) toolbar.append(node("span", `${failures} 轮失败`, "secondary"));
    const collapse = node("button", "全部收起", "collapse-turns");
    collapse.type = "button";
    collapse.addEventListener("click", () => {
      for (const group of view.querySelectorAll("details[open]")) group.open = false;
    });
    toolbar.append(collapse);
  }

  // 从早到晚插入到列表头部。后续轮询复用原来的 details 元素，保留独立的展开状态和键盘焦点。
  for (let index = turns.length - 1; index >= 0; index--) {
    const { turn_id: id, state } = turns[index];
    let group = element(`turn-${id}`);
    if (!group) {
      group = makeTurnGroup(id, turns.length - index);
      view.prepend(group);
      group.open = id === turn && (initial || !selectedTurn);
    }
    const current = task.current_turn === id ? "当前" : index === 0 ? "最新" : "";
    group.querySelector(".turn-position").textContent = turns.length > 1 ? current : "";
    if (group.dataset.state !== state) {
      group.dataset.state = state;
      group.querySelector(".badge").replaceWith(badge(state));
    }
    // 轮次可能已经结束，但后台工具还会继续结算。状态改变后让已展开的记录补取真实结果，
    // 折叠的记录等再次展开时再取，避免在列表轮询时反复加载所有历史步骤。
    const pending = JSON.stringify(task.background_jobs.filter((job) => job.turn_id === id));
    if (group.dataset.pending !== pending) {
      group.dataset.pending = pending;
      delete group.dataset.loaded;
    }
    if (id === turn) {
      showTurn(group, data);
    } else if (group.open && group.dataset.loaded !== state) {
      // 队首切到下一轮时，上一轮可能刚刚从运行中变为已完成，补读一次最终结果。
      loadTurn(group, id);
    }
  }
  if (initial && selectedTurn) {
    // 指定轮次的链接首次打开时定位到该行。之后仍轮询任务队首，保持历史展开且不反复滚动。
    if (turn !== turns[0].turn_id) element(`turn-${turn}`).scrollIntoView({ block: "start" });
    query.delete("turn");
  }
}

function makeTurnGroup(id, ordinal) {
  const group = node("details", undefined, "turn-group");
  group.id = `turn-${id}`;
  const header = node("summary");
  header.append(node("strong", `第 ${ordinal} 轮`), node("span", "", "turn-position"),
    node("span", "", "badge"), node("span", "", "turn-count secondary"),
    node("span", `全局 ID ${id}`, "turn-id secondary"));
  const body = node("div", undefined, "turn-body");
  group.append(header, body);
  group.addEventListener("toggle", () => {
    // 同一任务可能有上百轮。用户展开哪一轮才取哪一轮的步骤，已完成的轮次折叠再展开可直接复用。
    if (group.open && group.dataset.loaded !== group.dataset.state) loadTurn(group, id);
  });
  return group;
}

async function loadTurn(group, id) {
  if (group.dataset.loading) return;
  group.dataset.loading = "true";
  const body = group.querySelector(".turn-body");
  if (!body.childElementCount) body.textContent = "正在读取本轮步骤…";
  try {
    const data = await request(`/api/dashboard/tasks/${encodeURIComponent(taskId)}?turn=${id}`);
    // 如果在历史请求途中主轮询已经更新了这行，丢弃迟到的结果，避免把新状态覆盖回去。
    if (group.dataset.loading && data.selected_turn === id) showTurn(group, data);
  } catch (error) {
    if (group.dataset.loading) {
      const retry = node("button", "重新加载本轮");
      retry.type = "button";
      retry.addEventListener("click", () => loadTurn(group, id));
      body.replaceChildren(node("span", error.message, "secondary"), retry);
    }
  } finally {
    delete group.dataset.loading;
  }
}

function showTurn(group, { task, turns, selected_turn: turn, steps, github_delivery: delivery, resume_epoch: epoch }) {
  // 恢复按钮和 GitHub 发布状态必须紧跟对应轮次，不能错误地挂在另一个已展开的历史记录上。
  delete group.dataset.loading;
  group.dataset.loaded = turns.find((item) => item.turn_id === turn).state;
  group.querySelector(".turn-count").textContent = `${steps.length} 个步骤`;
  const body = group.querySelector(".turn-body");
  // 查看异常时继续轮询后台作业。重建表格后把键盘焦点还给同一轮筛选控件，保持阅读位置。
  const restoreFilter = body.querySelector(".tool-filter") === document.activeElement;
  const meta = node("div", undefined, "meta");
  if (epoch != null) {
    const hint = task.is_feishu ? "复用已完成步骤，结果将回复原飞书消息。" : "继续原轮次，复用已完成步骤。";
    meta.append(resumeButton(task, turn, epoch), node("span", hint));
  }
  if (delivery?.pr) {
    // 审查独立于原始派工，按实际检查的 HEAD 展示，合并始终交给维护者。
    const repo = 'https://github.com/' + delivery.repository;
    meta.append(link('PR #' + delivery.pr, repo + '/pull/' + delivery.pr),
                node('span', '审查版本 ' + delivery.base_commit.slice(0, 9)));
    for (const id of delivery.issue_numbers) meta.append(link('Issue #' + id, repo + '/issues/' + id));
    if (delivery.outcome) meta.append(node('span', delivery.outcome));
    if (delivery.fix) meta.append(link('修复提交', repo + '/commit/' + delivery.fix));
  } else if (delivery) {
    // 用任务记录的固定提交和服务端结算结果展示交付，模型摘要不会生成这些标记。
    const baseline = delivery.base_commit ? ` · ${delivery.base_branch}@${delivery.base_commit.slice(0, 9)}` : "";
    meta.append(node("span", `${delivery.repository}${baseline}`));
    const labels = { github_prepare: "源码准备", github_verify: "验收", github_publish: "GitHub 发布" };
    for (const stage of delivery.stages) {
      const exit = stage.name === "github_verify" && delivery.verify_exit_code !== null
        ? ` · 退出码 ${delivery.verify_exit_code}` : "";
      // GitHub 交付由宿主安排，单独展示各阶段原因，不把一次验收失败挂到模型调用上。
      const stageView = node("div", undefined, "delivery-stage");
      stageView.append(badge(stage.state, `${labels[stage.name]} · ${stateLabels[stage.state]}${exit}`));
      if (stage.reason) stageView.append(toolReason(stage));
      meta.append(stageView);
    }
    // Issue 先于 PR 落盘，部分交付时仍可查看已创建的需求。
    if (delivery.issue_url) meta.append(link("查看需求 Issue", delivery.issue_url));
    if (delivery.pull_request_url) meta.append(link("查看 Draft PR", delivery.pull_request_url));
  }
  // 长轮次中可能夹杂少量异常，即便任务最后成功，也能直接定位这些工具调用。
  const issues = steps.filter((step) => step.kind === "tool" && step.reason).length;
  if (issues) {
    const filter = node("button", undefined, "tool-filter");
    filter.type = "button";
    function applyFilter(active) {
      body.classList.toggle("issues-only", active);
      filter.setAttribute("aria-pressed", String(active));
      filter.textContent = active ? "显示全部步骤" : `只看工具异常（${issues}）`;
    }
    applyFilter(body.classList.contains("issues-only"));
    filter.addEventListener("click", () => applyFilter(!body.classList.contains("issues-only")));
    meta.append(filter);
  } else {
    body.classList.remove("issues-only");
  }
  meta.append(link("本轮链接", pageLink({ task: taskId, turn }), "turn-link"));
  body.replaceChildren(meta);
  if (restoreFilter) body.querySelector(".tool-filter")?.focus({ preventScroll: true });
  if (!steps.length) {
    body.append(node("p", "这一轮没有可展示的步骤记录。", "empty"));
    return;
  }
  body.append(table(["环节", "步骤", "状态", "执行耗时", "排队耗时"], steps.map((step) => {
    const name = node("div");
    name.append(node("span", step.name, step.kind === "tool" ? "mono" : ""));
    // 只有确实多次执行的步骤显示尝试编号，复用已完成检查点时仍是一行。
    if (step.attempt !== null) name.append(node("div", `第 ${step.attempt} 次执行`, "secondary"));
    if (step.kind === "tool" && step.reason) name.append(toolReason(step));
    // 同一模型步骤可能包含两次 HTTP 请求，分别显示真实用量。缺失值与 0 区分。
    for (const item of step.requests ?? []) {
      const label = item.retry ? `重试 ${item.retry}` : "首次请求";
      const status = [item.finish_reason, item.error].filter(Boolean).join(" · ");
      const tokens = `输入 ${item.prompt_tokens ?? "—"} · 输出 ${item.completion_tokens ?? "—"} / ${item.max_tokens} tokens`;
      name.append(node("div", `${label} · ${status} · ${tokens}`, "secondary"));
    }
    if (step.kind === "model" && step.state === "failed" && !step.requests?.length) {
      name.append(node("div", "未记录请求停止原因", "secondary"));
    }
    return [node("span", stepLabels[step.kind], "secondary"), name, badge(step.state),
      node("span", duration(step.duration_ms), "duration"), node("span", duration(step.queue_ms), "duration")];
  })));
}

function toolReason(step) {
  // 仅渲染后端生成的安全摘要。取消、租约中断和执行结果未知都有各自的含义。
  const label = step.state === "failed" ? "失败原因" : "状态说明";
  const reason = node("div", `${label} · ${step.reason}`, "tool-reason");
  reason.dataset.state = step.state;
  return reason;
}

function showExecution({ queues, support, has_more: more }) {
  const auxiliary = node("div", undefined, "support");
  for (const [label, count] of [
    ["飞书收件", support.feishu_in], ["飞书发件", support.feishu_out], ["待投递插话", support.inbox],
  ]) auxiliary.append(node("span", `${label} ${count}`));
  auxiliary.append(link(`Dream 队列 ${queues.dream.total}`, sessionLink("dream"), "support-item"));

  const board = node("div", undefined, "board");
  for (const [key, title, tone] of [["router", "Router 队列", "queued"], ["worker", "Worker 进程", "active"], ["tool", "Tool", "closed"]]) {
    const queue = queues[key];
    const section = lane(title, queue.total, tone);
    const summary = node("div", undefined, "queue-summary");
    summary.append(badge("running", `执行中 ${queue.states.running ?? 0}`), badge("ready", `排队 ${queue.states.ready ?? 0}`));
    for (const state of ["waiting", "review", "interrupted"]) {
      if (queue.states[state]) summary.append(badge(state, `${stateLabels[state]} ${queue.states[state]}`));
    }
    section.append(summary);
    const rows = queue.items.map((item) => {
      const target = key === "router" ? sessionLink("router", item.sid) :
        item.parent ? pageLink({ view: "", offset: 0, task: item.sid, turn: item.turn ?? item.id }) :
        sessionLink("worker", item.sid);
      const name = key === "tool" ? item.tool : (item.title || (key === "router" ? chatLabel(item.chat_type) : "未命名任务"));
      const row = card(name, item.state, target);
      row.append(node("p", `轮次 ${item.turn ?? (key === "tool" ? "—" : item.id)}${item.background ? " · 后台" : ""}`));
      if (item.id !== item.head) {
        row.append(node("p", key === "tool" ? "等待同一 Workspace 的前序工具" : `等待队首轮次 ${item.head}`));
      } else if (item.wait_sid) {
        row.append(node("p", "等待子会话"));
      } else if (item.state === "waiting") {
        row.append(node("p", "等待工具作业或执行结果"));
      }
      if (key === "tool" && item.title) row.append(node("p", item.title));
      return row;
    });
    cards(section, rows, "当前无待处理记录");
    board.append(section);
  }
  view.replaceChildren(auxiliary, board);
  paginate(more);
}

function sessionName(session) {
  if (session.role === "router") return chatLabel(session.chat_type, session.title);
  return session.title || (session.role === "dream" ? "整理长期记忆" : "未命名任务");
}

function showSessions({ counts, sessions, selected, has_more: more }) {
  const split = node("div", undefined, "split");
  const list = node("section", undefined, "surface");
  list.append(node("h2", archivedSessions ? "已归档 Session" : role ? `${roles[role]} Session` : "全部 Session"));
  const rows = sessions.map((session) => {
    const item = card(sessionName(session), null, pageLink({ sid: session.id }));
    if (session.id === selected?.id) item.setAttribute("aria-current", "page");
    item.append(node("p", `${roles[session.role]} · ${session.pending} 个待处理轮次`));
    if (session.parent_type) item.append(node("p", chatLabel(session.parent_type, session.parent_name)));
    return item;
  });
  cards(list, rows, "暂无 Session");
  const detail = node("section", undefined, "surface");
  if (selected) {
    detail.append(node("h2", sessionName(selected)));
    if (selected.role !== "router") {
      const action = archivedSessions ? "restore" : "archive";
      const button = node("button", archivedSessions ? "恢复会话" : "归档会话");
      const status = node("p", selected.archive_blocker ?? "", "secondary");
      button.type = "button";
      button.disabled = Boolean(selected.archive_blocker);
      status.setAttribute("role", "status");
      button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          await request(`/api/dashboard/sessions/${encodeURIComponent(selected.id)}/${action}`, {});
          // 归档后清除已移出的选中项；恢复后直接打开原 Session。
          location.href = archivedSessions ? pageLink({ archived: "", offset: 0, sid: selected.id }) : pageLink({ offset: 0 });
        } catch (error) {
          status.textContent = error.message;
          button.disabled = false;
        }
      });
      const actions = node("div", undefined, "session-actions");
      actions.append(button, status);
      detail.append(actions);
    }
    const head = selected.turns[0];
    const state = node("div", undefined, "task-row");
    const description = archivedSessions ? `已归档 · ${new Date(selected.archived_at * 1000).toLocaleString()}` :
      head ? `队首轮次 ${head.id}` : "当前无待处理轮次";
    state.append(node("span", description));
    if (head) state.append(badge(head.state));
    detail.append(state);
    for (const turn of selected.turns) {
      const row = node("div", undefined, "task-row");
      row.append(node("span", `轮次 ${turn.id} · ${turn.pending_messages} 条待投递插话`), badge(turn.state));
      detail.append(row);
    }
    const tasks = selected.parent && selected.role !== "router"
      ? [{ id: selected.id, title: selected.title }] : selected.tasks;
    if (tasks.length) {
      const taskList = node("div", undefined, "section-gap");
      taskList.append(node("h2", "关联任务"));
      for (const task of tasks) {
        const row = node("div", undefined, "task-row");
        row.append(link(task.title ?? "未命名任务", `/dashboard?task=${encodeURIComponent(task.id)}`));
        taskList.append(row);
      }
      detail.append(taskList);
    }
    if (selected.last_turn && !head) detail.append(node("p", `最近轮次 ${selected.last_turn}`, "secondary section-gap"));
  } else detail.append(node("p", "选择会话后查看队首及关联任务。", "empty"));
  split.append(list, detail);
  view.replaceChildren(split);
  showCounts(counts);
  paginate(more);
}

let countStamp;
function showCounts(counts) {
  if (!counts || JSON.stringify(counts) === countStamp) return;
  countStamp = JSON.stringify(counts);
  const links = [
    ["", "Session", Object.values(counts).reduce((total, count) => total + count, 0)],
    ...Object.entries(roles).map(([key, title]) => [key, title, counts[key]]),
  ];
  element("sessions").replaceChildren(...links.map(([key, title, total]) => {
    const item = link(title, sessionLink(key), "session-link");
    item.append(node("strong", total));
    if (page === "sessions" && !archivedSessions && role === key) item.setAttribute("aria-current", "page");
    return item;
  }));
}

// 查询参数保存当前视图、分页、筛选和定位，标准链接可直接复制或回退。
const query = new URLSearchParams(taskId ? {} : { limit: pageSize, offset });
const endpoints = { tasks: "board", execution: "execution", processes: "processes", sessions: "sessions",
  memory: "memory", systemPrompt: "system-prompt" };
let endpoint = endpoints[page];
if (taskId) {
  endpoint = `tasks/${encodeURIComponent(taskId)}`;
  if (selectedTurn) query.set("turn", selectedTurn);
  element("back").href = pageLink();
  element("back").hidden = false;
} else if (page === "tasks") {
  if (filter) query.set("state", filter);
  const filters = Object.entries(stateLabels).filter(([state]) => state !== "interrupted");
  selectField("state-filter", "任务状态", [["", "全部状态"], ...filters], filter, (value) => {
    location.href = pageLink({ state: value, offset: 0 });
  });
} else if (page === "sessions") {
  if (role) query.set("role", role);
  if (sid) query.set("sid", sid);
  if (archivedSessions) query.set("archived", "true");
  const filters = node("nav", undefined, "session-links");
  filters.setAttribute("aria-label", "Session 归档状态");
  for (const [title, value] of [["当前会话", ""], ["已归档", "1"]]) {
    const item = link(title, pageLink({ archived: value, offset: 0 }), "session-link");
    if (Boolean(value) === archivedSessions) item.setAttribute("aria-current", "page");
    filters.append(item);
  }
  toolbar.append(filters);
}
element("page-title").textContent = taskId ? "任务详情" : pages[page][0];
element("page-subtitle").textContent = taskId ? "展开任意轮次，查看分派、模型调用和工具执行记录" : pages[page][1];
document.querySelector(`[data-nav="${page}"]`)?.setAttribute("aria-current", "page");

let lastSnapshot;
let timer;
let refreshing = false;
let forceRender = false;
const render = taskId ? showDetail : { tasks: showBoard, execution: showExecution, processes: showProcesses,
  sessions: showSessions, memory: renderMemory, systemPrompt: renderSystemPrompt }[page];
async function refresh(force = false) {
  // 轮询与手动操作共用调度。重连时保留最近一次成功的画面，写入后确保再读一次。
  clearTimeout(timer);
  forceRender ||= force;
  if (refreshing) return;
  refreshing = true;
  const renderWithoutFocusCheck = forceRender;
  forceRender = false;
  try {
    const countsRequest = ["execution", "processes", "sessions", "systemPrompt"].includes(page) ? Promise.resolve(null) :
      request("/api/dashboard/sessions?limit=1").catch(() => null);
    const [data, sessions] = await Promise.all([request(`/api/dashboard/${endpoint}?${query}`), countsRequest]);
    showCounts(data.counts ?? sessions?.counts);
    const snapshot = JSON.stringify(data);
    // 保留用户正在键盘操作的控件和打开的证据详情，下一次刷新再更新。
    // 轮次标题本身不会被替换，点击展开后仍可刷新；操作轮内按钮时则保留原焦点。
    const readingTurn = taskId && document.activeElement?.matches(".turn-group > summary, .tool-filter");
    if (lastSnapshot !== snapshot && (renderWithoutFocusCheck || readingTurn || !view.contains(document.activeElement))) {
      render(data, view);
      lastSnapshot = snapshot;
    }
    connection.dataset.state = "online";
    connection.textContent = "本机服务已连接";
    notice.hidden = true;
  } catch (error) {
    if (error.status === 404) {
      view.replaceChildren(node("p", error.message, "empty"));
      element("pagination").hidden = true;
      connection.dataset.state = "online";
      connection.textContent = "本机服务已连接";
    } else {
      // 浏览器开发工具保留异常栈，页面只显示可恢复的连接状态。
      console.error("看板刷新失败", error);
      connection.dataset.state = "offline";
      connection.textContent = "刷新失败";
      notice.textContent = lastSnapshot ? "暂时无法刷新，正在显示上次读取的状态。" : "暂时无法读取记录，稍后自动重试。";
      notice.hidden = false;
    }
  } finally {
    refreshing = false;
    timer = setTimeout(refresh, forceRender ? 0 : 2000);
  }
}

if (page === "memory") memoryPage(toolbar, refresh);
if (page === "systemPrompt") systemPromptPage(toolbar, refresh);
githubAccount();
modelSettings();
// 表单由用户显式保存和刷新，避免两秒轮询覆盖编辑内容或重复消耗 GitHub 额度。
if (page === "repositories") repositoryPage(view, connection);
else refresh();
