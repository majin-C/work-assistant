import { element, request } from "./components.js";

export function githubAccount() {
  const settings = element("github-settings");
  const trigger = element("github-settings-trigger");
  const accountName = element("github-account-name");
  const status = element("github-status");
  const button = element("github-login");
  const logout = element("github-logout");
  const device = element("github-device");
  const code = element("github-code");
  const copy = element("github-copy");
  const copyStatus = element("github-copy-status");
  const authorize = element("github-authorize");
  const endpoint = "/api/dashboard/github";
  let timer;
  let checkOnly = false;

  async function update(action) {
    clearTimeout(timer);
    button.disabled = true;
    try {
      const result = action ? await request(endpoint + "/" + action, {}) : await request(endpoint);
      const pending = result.state === "authorizing";
      // 初次加载和退出后的账号文案相同，仅在 GitHub 身份核实后显示用户名。
      const login = result.state === "signed_in" ? result.login : "";
      const name = login ? "@" + login : "未登录";
      if (accountName.textContent !== name) accountName.textContent = name;
      const messages = {
        signed_in: result.login && ("已登录 @" + result.login),
        signed_out: result.expected_login ? "待登录 @" + result.expected_login : "尚未登录",
        authorizing: result.expected_login ? "等待 @" + result.expected_login + " 授权" : "等待 GitHub 授权",
        mismatch: result.login && ("当前 @" + result.login + "，请登录 @" + result.expected_login),
      };
      status.dataset.state = result.state;
      const label = result.message || messages[result.state] || "暂时无法读取 GitHub 账号";
      if (status.textContent !== label) status.textContent = label;
      status.hidden = Boolean(login) || (result.state === "signed_out" && !result.expected_login);
      checkOnly = result.state === "unavailable";
      button.hidden = result.state === "signed_in" || (pending && Boolean(result.code));
      button.disabled = pending;
      logout.hidden = !login;
      logout.disabled = false;
      if (action === "logout" && settings.open) button.focus();
      button.textContent = checkOnly ? "重新检查" : pending ? "正在申请授权码…" :
        result.state === "mismatch" ? "重新登录" : "登录 GitHub";

      // 授权码只在当前授权期间显示。链接指向 GitHub，口令和令牌由 CLI 管理。
      device.hidden = !pending || !result.code;
      const visibleCode = device.hidden ? "" : result.code;
      if (code.textContent !== visibleCode) {
        code.textContent = visibleCode;
        // 同一次授权轮询期间保留反馈，只有授权码变化时才清空。
        copyStatus.textContent = "";
      }
      if (device.hidden) authorize.removeAttribute("href");
      else authorize.href = result.verification_url;
      if (pending) timer = setTimeout(update, 1200);
    } catch (error) {
      status.dataset.state = "failed";
      status.hidden = false;
      if (action === "logout") {
        // 退出操作失败时保留已经确认的账号，让用户可以再次尝试退出。
        status.textContent = error.message || "退出 GitHub 登录失败";
        logout.disabled = false;
        return;
      }
      status.textContent = error.message || "读取 GitHub 登录状态失败";
      device.hidden = true;
      code.textContent = "";
      copyStatus.textContent = "";
      authorize.removeAttribute("href");
      button.hidden = false;
      button.disabled = false;
      checkOnly = !action || error.status === undefined;
      button.textContent = checkOnly ? "重新检查" : "登录 GitHub";
    }
  }

  // 收起设置面板只改变界面，正在申请或等待确认的设备授权由既有轮询继续跟踪。
  document.addEventListener("click", (event) => {
    if (settings.open && !settings.contains(event.target)) settings.open = false;
  });
  settings.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !settings.open) return;
    settings.open = false;
    trigger.focus();
  });
  copy.addEventListener("click", async () => {
    const visibleCode = code.textContent;
    if (device.hidden || !visibleCode) return;
    let message = "授权码已复制";
    try {
      await navigator.clipboard.writeText(visibleCode);
    } catch {
      message = "复制失败，请手动复制授权码。";
    }
    // 剪贴板请求等待期间，轮询可能已经结束或更新了授权。
    if (!device.hidden && code.textContent === visibleCode) copyStatus.textContent = message;
  });
  button.addEventListener("click", () => update(checkOnly ? undefined : "login"));
  logout.addEventListener("click", () => {
    logout.disabled = true;
    update("logout");
  });
  update();
}
