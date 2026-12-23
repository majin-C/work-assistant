export const stateLabels = {
  pausing: "暂停中", paused: "已暂停", ready: "排队中", running: "运行中", waiting: "等待中", review: "待核对",
  done: "已完成", failed: "失败", idle: "空闲", stopped: "已停止", interrupted: "租约已过期",
};

export const element = (id) => document.getElementById(id);

export function node(tag, text, className) {
  const value = document.createElement(tag);
  if (className) value.className = className;
  if (text !== undefined) value.textContent = text;
  return value;
}

export function link(text, href, className) {
  const anchor = node("a", text, className);
  anchor.href = href;
  return anchor;
}

export function badge(state, label = stateLabels[state] ?? state) {
  const mark = node("span", label, "badge");
  mark.dataset.state = state;
  return mark;
}

// 卡片的名称和元数据均通过 DOM 写入，任务标题和记忆内容始终作为纯文本。
export function card(title, state, href) {
  const root = href ? link(undefined, href, "card") : node("article", undefined, "card");
  const heading = node("div", undefined, "card-head");
  heading.append(node("h3", title, "card-title"));
  if (state) heading.append(badge(state));
  root.append(heading);
  return root;
}

export function lane(title, total, tone) {
  const root = node("section", undefined, "lane");
  const heading = node("div", undefined, "column-title");
  heading.append(node("h2", title), node("span", total, "count"));
  root.dataset.tone = tone;
  root.append(heading);
  return root;
}

export function cards(parent, rows, message) {
  const list = node("div", undefined, "cards");
  list.append(...(rows.length ? rows : [node("p", message, "empty")]));
  parent.append(list);
}

export async function request(url, body) {
  const options = { signal: AbortSignal.timeout(8000) };
  if (body !== undefined) Object.assign(options, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  const response = await fetch(url, options);
  if (!response.ok) {
    const data = await response.json().catch(() => null);
    const error = new Error(typeof data?.detail === "string" ? data.detail : `请求失败（${response.status}）`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}
