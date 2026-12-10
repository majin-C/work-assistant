import { badge, card, cards, element, lane, link, node, request, stateLabels } from "./components.js";
import { memoryPage, renderMemory } from "./memory.js";
import { githubAccount } from "./github.js";
import { modelSettings } from "./model_settings.js";

const stepLabels = { routing: "Router", model: "Worker 模型", tool: "Worker 工具" };
const roles = { router: "Router", worker: "Worker", dream: "Dream" };
const pages = {
  tasks: ["任务状态", "查看各会话下的任务进度与执行记录"],
  execution: ["执行环节", "查看正在处理的工作、各队列及阻塞原因"],
  sessions: ["Session", "按角色查看会话、队首轮次和关联任务"],
  memory: ["Memory", "审阅长期记忆、候选及 Dream 运行记录"],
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
  const kind = type === "group" ? "群聊" : "私聊";
  return name ? `${kind} · ${name}` : kind;
}

function statusNote(task) {
  const block = task.blocked_on;
  if (block?.kind === "review") return block.tool ? `${block.tool} 结果待核对` : "执行结果待核对";
  if (block?.kind === "job") return `等待 ${block.tool ?? "工具作业"}`;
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
  const wrapper = node("div", undefined, "surface table-wrap");
  wrapper.append(grid);
  view.replaceChildren(wrapper);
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

function showDetail({ task, turns, selected_turn: turn, steps, github_delivery: delivery }) {
  element("page-title").textContent = task.title ?? "未命名任务";
  const meta = element("task-meta");
  meta.replaceChildren(badge(task.state), node("span", chatLabel(task.chat_type, task.chat_name)));
  const reason = statusNote(task);
  if (reason !== "—") meta.append(node("span", reason));
  if (delivery) {
    // 用任务记录的固定提交和服务端结算结果展示交付，模型摘要不会生成这些标记。
    const baseline = delivery.base_commit ? ` · ${delivery.base_branch}@${delivery.base_commit.slice(0, 9)}` : "";
    meta.append(node("span", `${delivery.repository}${baseline}`));
    const labels = { github_prepare: "源码准备", github_verify: "验收", github_publish: "GitHub 发布" };
    for (const stage of delivery.stages) {
      const exit = stage.name === "github_verify" && delivery.verify_exit_code !== null
        ? ` · 退出码 ${delivery.verify_exit_code}` : "";
      meta.append(badge(stage.state, `${labels[stage.name]} · ${stateLabels[stage.state]}${exit}`));
    }
    if (delivery.pull_request_url) meta.append(link("查看 Draft PR", delivery.pull_request_url));
  }
  meta.hidden = false;

  const options = turns.map((item) => [item.turn_id, `轮次 ${item.turn_id} · ${stateLabels[item.state] ?? item.state}`]);
  if (options.length) {
    options.unshift(["", "当前或最近轮次"]);
    // 每次状态变化时更新选项，避免正在用键盘选择轮次时重建控件。
    const stamp = JSON.stringify(options);
    if (toolbar.dataset.options !== stamp && !toolbar.contains(document.activeElement)) {
      selectField("turn-filter", "执行轮次", options, selectedTurn ?? "", (value) => {
        location.href = pageLink({ task: taskId, turn: value });
      });
      toolbar.dataset.options = stamp;
    }
  }
  if (!steps.length) {
    view.textContent = turn ? "这一轮还没有可展示的步骤。" : "当前任务还没有执行轮次。";
    return;
  }
  table(["环节", "步骤", "状态", "执行耗时", "排队耗时"], steps.map((step) => {
    const name = node("div");
    name.append(node("span", step.name, step.kind === "tool" ? "mono" : ""));
    // 只有确实多次执行的步骤显示尝试编号，复用已完成检查点时仍是一行。
    if (step.attempt !== null) name.append(node("div", `第 ${step.attempt} 次执行`, "secondary"));
    return [node("span", stepLabels[step.kind], "secondary"), name, badge(step.state),
      node("span", duration(step.duration_ms), "duration"), node("span", duration(step.queue_ms), "duration")];
  }));
}

function showExecution({ queues, support, has_more: more }) {
  const auxiliary = node("div", undefined, "support");
  for (const [label, count] of [
    ["飞书收件", support.feishu_in], ["飞书发件", support.feishu_out], ["待投递插话", support.inbox],
  ]) auxiliary.append(node("span", `${label} ${count}`));
  auxiliary.append(link(`Dream 队列 ${queues.dream.total}`, sessionLink("dream"), "support-item"));

  const board = node("div", undefined, "board");
  for (const [key, title, tone] of [["router", "Router 研判", "queued"], ["worker", "Worker 执行", "active"], ["tool", "工具作业", "closed"]]) {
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
const endpoints = { tasks: "board", execution: "execution", sessions: "sessions", memory: "memory" };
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
element("page-subtitle").textContent = taskId ? "查看每轮分派、模型和工具的执行时间线" : pages[page][1];
document.querySelector(`[data-nav="${page}"]`)?.setAttribute("aria-current", "page");

let lastSnapshot;
let timer;
let refreshing = false;
let forceRender = false;
const render = taskId ? showDetail : { tasks: showBoard, execution: showExecution, sessions: showSessions, memory: renderMemory }[page];
async function refresh(force = false) {
  // 轮询与手动操作共用调度。重连时保留最近一次成功的画面，写入后确保再读一次。
  clearTimeout(timer);
  forceRender ||= force;
  if (refreshing) return;
  refreshing = true;
  const renderWithoutFocusCheck = forceRender;
  forceRender = false;
  try {
    const countsRequest = ["execution", "sessions"].includes(page) ? Promise.resolve(null) :
      request("/api/dashboard/sessions?limit=1").catch(() => null);
    const [data, sessions] = await Promise.all([request(`/api/dashboard/${endpoint}?${query}`), countsRequest]);
    showCounts(data.counts ?? sessions?.counts);
    const snapshot = JSON.stringify(data);
    // 保留用户正在键盘操作的控件和打开的证据详情，下一次刷新再更新。
    if (lastSnapshot !== snapshot && (renderWithoutFocusCheck || !view.contains(document.activeElement))) {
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
githubAccount();
modelSettings();
refresh();
