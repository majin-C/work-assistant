import { badge, card, cards, element, lane, link, node, request, stateLabels } from "./components.js";

const endpoint = "/api/dashboard/memory";
const kinds = { experience: "执行经验", project_fact: "项目事实", team_convention: "团队约定" };
const actions = { add: "新增条目", merge: "合并来源", replace: "更新条目", hold: "暂缓", stale: "来源较旧", duplicate: "证据重复" };
let refreshMemory;
let dreamButton;
let draft;
let saving = false;

function candidatePath(id) {
  return `${endpoint}/candidates/${encodeURIComponent(id)}`;
}

function noteCard(note, evidence, version) {
  const item = card(`${note.entity} · ${note.attribute}`);
  item.classList.add("note-card");
  item.append(node("p", `${kinds[note.kind]}${version ? ` · 版本 ${version}` : ""}`));
  item.append(node("p", note.claim, "claim"), node("p", `适用条件 · ${note.conditions}`));
  const sources = node("details");
  sources.append(node("summary", `证据来源 · ${evidence.length} 条`));
  const list = node("ul");
  for (const source of evidence) {
    const row = node("li");
    if (source.task_id) {
      row.append(link("来源任务", `/dashboard?task=${encodeURIComponent(source.task_id)}`), " · ");
    }
    if (source.trigger_id) {
      row.append(`用户消息 ${source.trigger_id}`);
      if (source.quote) row.append(node("p", source.quote));
    } else {
      row.append(`失败 ${source.failure_job_id} · 修复 ${source.repair_job_id} · 重测 ${source.retest_job_id}`);
    }
    list.append(row);
  }
  sources.append(list);
  item.append(sources);
  return item;
}

function setStatus(id, text) {
  const status = element(id);
  status.textContent = text;
  status.hidden = !text;
}

async function preview(id) {
  const dialog = element("publish-dialog");
  const content = element("publish-preview");
  const confirm = element("confirm-publish");
  draft = null;
  confirm.disabled = true;
  setStatus("publish-status", "");
  content.replaceChildren(node("p", "正在读取候选和当前版本…", "secondary"));
  dialog.showModal();
  try {
    const result = await request(`${candidatePath(id)}/preview`);
    // 取消后可能立刻打开另一条候选。只把请求结果写入与其对应的预览。
    if (!dialog.open || dialog.dataset.candidate !== id) return;
    draft = result;
    const changes = node("div", undefined, "split");
    const before = node("section");
    before.append(node("h3", "当前", "secondary"));
    before.append(draft.before ? noteCard(draft.before, draft.before.evidence, draft.before.version)
      : node("p", "暂无对应正式条目", "empty"));
    const after = node("section");
    after.append(node("h3", actions[draft.action], "secondary"));
    after.append(noteCard(draft.after, draft.after.evidence, draft.after.version));
    changes.append(before, after);
    content.replaceChildren(changes);
    confirm.disabled = false;
  } catch (error) {
    if (dialog.open && dialog.dataset.candidate === id) {
      content.replaceChildren();
      setStatus("publish-status", error.message);
    }
  }
}

export function memoryPage(toolbar, refresh) {
  refreshMemory = refresh;
  dreamButton = node("button", "运行 Dream", "primary");
  const feedback = node("span", undefined, "secondary");
  feedback.id = "memory-feedback";
  feedback.setAttribute("role", "status");
  toolbar.append(dreamButton, feedback);
  dreamButton.addEventListener("click", async () => {
    dreamButton.disabled = true;
    try {
      const run = await request(`${endpoint}/dream`, {});
      setStatus("memory-feedback", `Dream 轮次 ${run.turn} · ${stateLabels[run.state]}`);
      refreshMemory(true);
    } catch (error) {
      setStatus("memory-feedback", error.message);
      dreamButton.disabled = false;
    }
  });

  const dialog = element("publish-dialog");
  const confirm = element("confirm-publish");
  const cancel = element("cancel-publish");
  dialog.addEventListener("cancel", (event) => {
    if (saving) event.preventDefault();
  });
  confirm.addEventListener("click", async () => {
    if (!draft || saving) return;
    saving = true;
    confirm.disabled = true;
    cancel.disabled = true;
    setStatus("publish-status", "正在发布…");
    try {
      await request(`${candidatePath(dialog.dataset.candidate)}/publish`, draft);
      dialog.close();
      setStatus("memory-feedback", "已发布到正式记忆");
      refreshMemory(true);
    } catch (error) {
      setStatus("publish-status", error.message);
      // 版本冲突需要重新预览。暂时的连接问题保留当前确认内容以供重试。
      confirm.disabled = [404, 409].includes(error.status);
    } finally {
      saving = false;
      cancel.disabled = false;
    }
  });
}

export function renderMemory({ entries, candidates, active, last }, view) {
  dreamButton.disabled = Boolean(active);
  const dream = node("section", undefined, "surface");
  dream.append(node("h2", "Dream"));
  if (active) {
    const row = node("div", undefined, "task-row");
    row.append(link(`当前轮次 ${active.turn}`, `/dashboard?view=sessions&role=dream&sid=${encodeURIComponent(active.sid)}`), badge(active.state));
    dream.append(row);
  }
  const result = node("div", undefined, "task-row");
  if (last) {
    const timestamp = last.completed_ms == null ? "时间未记录" :
      new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" }).format(last.completed_ms);
    result.append(node("span", `上次结束 · ${timestamp}`), badge(last.state));
    dream.append(result);
    if (last.counts) {
      const { add, merge, replace, hold, stale, duplicate } = last.counts;
      dream.append(node("p", `新增 ${add} · 合并 ${merge} · 更新 ${replace} · 暂缓 ${hold} · 较旧 ${stale} · 重复 ${duplicate}`, "secondary section-gap"));
    }
  } else {
    result.append(node("span", "暂无已结束的 Dream"));
    dream.append(result);
  }

  const split = node("div", undefined, "split section-gap");
  const published = lane("正式记忆", entries.length, "closed");
  cards(published, entries.map((entry) => noteCard(entry, entry.evidence, entry.version)), "暂无正式记忆");
  const pending = lane("候选记忆", candidates.length, "active");
  cards(pending, candidates.map(({ candidate, outcome, settled }) => {
    const item = noteCard(candidate.note, [{ ...candidate.note.evidence, task_id: candidate.task }]);
    if (outcome) item.append(node("p", `Dream · ${actions[outcome.action] ?? outcome.action} · ${outcome.reason}`));
    if (!settled) item.append(node("p", "来源轮次尚未结算，或不属于当前实例"));
    const button = node("button", "加入正式记忆");
    button.disabled = !settled;
    button.addEventListener("click", () => {
      element("publish-dialog").dataset.candidate = candidate.id;
      preview(candidate.id);
    });
    item.append(button);
    return item;
  }), "暂无待处理候选");
  split.append(published, pending);
  view.replaceChildren(dream, split);
}
