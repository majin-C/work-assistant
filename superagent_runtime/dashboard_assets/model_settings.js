import { element, request } from "./components.js";

export function modelSettings() {
  const endpoint = "/api/dashboard/model";
  const open = element("model-settings-open");
  const dialog = element("model-dialog");
  const form = element("model-form");
  const fields = element("model-fields");
  const model = element("model-name");
  const url = element("model-url");
  const key = element("model-key");
  const keyStatus = element("model-key-status");
  const status = element("model-config-status");
  const save = element("model-save");

  function render(result) {
    model.value = result.model;
    url.value = result.base_url;
    key.value = "";
    key.required = !result.has_api_key;
    keyStatus.textContent = result.has_api_key ? "已配置。留空会继续使用现有 Key。" : "尚未配置 API Key。";
  }

  open.addEventListener("click", async () => {
    element("github-settings").open = false;
    form.reset();
    fields.disabled = save.disabled = open.disabled = true;
    keyStatus.textContent = "";
    status.textContent = "正在读取配置…";
    dialog.showModal();
    try {
      render(await request(endpoint));
      fields.disabled = save.disabled = false;
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message || "读取模型配置失败。";
    } finally {
      open.disabled = false;
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    // 只有用户输入了新 Key 才提交，现有 Key 始终由服务端保留。
    const data = {model: model.value.trim(), base_url: url.value.trim()};
    if (key.value.trim()) data.api_key = key.value.trim();
    fields.disabled = save.disabled = open.disabled = true;
    status.textContent = "正在保存…";
    try {
      render(await request(endpoint, data));
      status.textContent = "已保存。重启 SuperAgent 后生效。";
    } catch (error) {
      status.textContent = error.message || "保存模型配置失败。";
    } finally {
      fields.disabled = save.disabled = open.disabled = false;
    }
  });

  dialog.addEventListener("close", () => {
    // 关闭后移除输入过的密钥，并把键盘焦点还给已经收起的账号卡片。
    key.value = "";
    element("github-settings-trigger").focus();
  });
}
