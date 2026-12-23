import { node, request } from "./components.js";

// 前后端只围绕项目根目录的 AGENTS.md 交换正文，不再维护第二份数据库配置。
const endpoint = "/api/dashboard/system-prompt";

let saveButton;
let status;
let textarea;
let meta;
let serverContent = "";
let updatedAt = null;
let dirty = false;
let saving = false;

function setStatus(text, state = "") {
  status.textContent = text;
  status.dataset.state = state;
}

function syncControls() {
  if (!saveButton || !textarea) return;
  // 空白正文会被服务端拒绝，界面提前禁用可以避免无意义的往返请求。
  saveButton.disabled = saving || !dirty || !textarea.value.trim();
  textarea.disabled = saving;
}

function updateMeta() {
  if (!meta || !textarea) return;
  const saved = updatedAt == null ? "AGENTS.md · 尚未保存" :
    `AGENTS.md · 更新于 ${new Intl.DateTimeFormat("zh-CN", { dateStyle: "medium", timeStyle: "medium" }).format(updatedAt)}`;
  meta.textContent = `${saved} · ${textarea.value.length.toLocaleString("zh-CN")} 个字符`;
}

export function systemPromptPage(toolbar, refresh) {
  saveButton = node("button", "保存", "primary");
  saveButton.id = "system-prompt-save";
  saveButton.disabled = true;
  status = node("span", "正在读取 AGENTS.md…", "prompt-status");
  status.id = "system-prompt-status";
  status.setAttribute("role", "status");
  toolbar.append(saveButton, status);

  saveButton.addEventListener("click", async () => {
    if (saving || !textarea) return;
    saving = true;
    syncControls();
    setStatus("正在保存 AGENTS.md…");
    try {
      const result = await request(endpoint, { content: textarea.value });
      // 用服务端规范化后的正文回填，确保首尾空白处理和文件实际内容保持一致。
      textarea.value = result.content;
      serverContent = result.content;
      updatedAt = result.updated_at;
      dirty = false;
      setStatus("已保存，下一个新开始的 Worker 轮次会读取这份约束。", "saved");
      refresh(true);
    } catch (error) {
      setStatus(error.message || "保存 AGENTS.md 失败。", "failed");
    } finally {
      saving = false;
      syncControls();
      updateMeta();
    }
  });
}

export function renderSystemPrompt(data, view) {
  if (!textarea || !view.contains(textarea)) {
    // 首次进入页面时只创建一次编辑器；后续轮询保留同一 DOM，避免吞掉用户焦点和输入。
    textarea = node("textarea", undefined, "system-prompt-editor");
    textarea.id = "system-prompt-editor";
    textarea.setAttribute("aria-label", "Worker System Prompt");
    textarea.setAttribute("spellcheck", "false");
    textarea.value = data.content;
    serverContent = data.content;
    updatedAt = data.updated_at;
    dirty = false;
    meta = node("p", undefined, "system-prompt-meta");

    const panel = node("section", undefined, "surface system-prompt-panel");
    panel.append(textarea, meta);
    view.replaceChildren(panel);

    textarea.addEventListener("input", () => {
      dirty = textarea.value !== serverContent;
      // 用户重新编辑后清除上一轮冲突提示；保存时仍会以当前编辑内容覆盖文件。
      if (status.dataset.state === "conflict" && dirty) setStatus("");
      syncControls();
      updateMeta();
    });
    setStatus("");
  } else if (dirty) {
    // 其他窗口更新了文件时不能覆盖正在编辑的草稿，只提示这次保存将覆盖最新版。
    if (data.content !== serverContent) {
      serverContent = data.content;
      updatedAt = data.updated_at;
      setStatus("AGENTS.md 已在其他窗口更新；当前保存会覆盖最新内容。", "conflict");
    }
  } else {
    // 没有未保存修改时跟随文件变化，例如在外部编辑器中直接修改 AGENTS.md。
    serverContent = data.content;
    updatedAt = data.updated_at;
    if (textarea.value !== data.content) textarea.value = data.content;
  }
  syncControls();
  updateMeta();
}
