import { node, link } from "./components.js?v=pause";

// 远程仓库查询可能比本地状态查询慢。只请求本机管理 API，GitHub 凭证由宿主持有。
async function api(path, change) {
  const opts = {signal: AbortSignal.timeout(65000), cache: "no-store"};
  if (change) Object.assign(opts, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(change)});
  const response = await fetch("/api/dashboard/" + path, opts);
  const data = await response.json();
  if (!response.ok) throw new Error(data.detail || "请求未成功，请刷新后重试。");
  return data;
}

export function repositoryPage(view, connection) {
  const panel = node("section", undefined, "surface repo-editor");
  const form = node("form", undefined, "repo-form");
  const list = node("section", undefined, "surface repo-list");
  const feedback = node("p", "", "repo-feedback");
  feedback.setAttribute("role", "status");
  const conversation = node("select"), repo = node("select"), command = node("textarea");
  command.rows = 2;
  command.maxLength = 4000;
  command.spellcheck = false;
  command.placeholder = "例如 python3 -m pytest -q";
  const refresh = node("button", "刷新列表"), save = node("button", "保存绑定", "primary");
  refresh.type = "button";
  const head = node("div", undefined, "repo-actions");
  const add = node("button", "新增绑定", "primary");
  const controls = node("div", undefined, "repo-actions");
  controls.append(refresh, add);
  const title = node("h2", "新增仓库绑定");
  head.append(title, controls);
  for (const [title, field] of [["飞书会话", conversation], ["GitHub 仓库", repo], ["验收命令（选填）", command]]) {
    const label = node("label", title);
    // 只要求会话和仓库，编辑时也允许清空已有命令。
    field.required = field !== command;
    label.append(field);
    form.append(label);
  }
  const note = node("p", "留空时，Agent 根据项目配置选择测试，交付前仍需独立审查。填写后还会在仓库根目录运行此命令，失败则不发布。");
  const action = node("div", undefined, "repo-actions");
  action.append(note, save);
  form.append(action);
  const remote = node("p", "", "repo-help");
  panel.append(head, form, remote, feedback);
  view.replaceChildren(panel, list);
  // 只有从列表点“编辑”才替换已有项，普通保存始终新增，不覆盖同会话其他仓库。
  let state, editing = null, choices = [], busy = false, loading = false;

  function status(text, error = false) {
    feedback.textContent = text;
    feedback.dataset.error = String(error);
  }
  function lock(value) {
    busy = value;
    for (const control of view.querySelectorAll("button,select,textarea")) control.disabled = value;
    refresh.disabled = loading || value;
    save.disabled = value || !conversation.value || !repo.value;
  }
  function selectChat(id, current = null) {
    editing = current;
    title.textContent = current ? "编辑绑定 · " + current.repository : "新增仓库绑定";
    conversation.value = id;
    // 保留已绑定仓库的可见性，远程权限失效时仍允许解绑。
    repo.replaceChildren(new Option("选择可写仓库", ""));
    for (const name of new Set([...choices, ...(current ? [current.repository] : [])])) repo.add(new Option(name, name));
    repo.value = current?.repository || "";
    command.value = current?.verify_command || "";
    save.textContent = current ? "保存修改" : "保存绑定";
    lock(busy);
  }
  function draw(data, selected = "") {
    state = data;
    conversation.replaceChildren(new Option("请选择飞书会话", ""));
    // 会话 ID 只用作表单值。会话名称缺失或接口直接返回 ID 时，页面也不显示 ID。
    // 同一份显示名用于选项、绑定列表与解绑确认，避免同名会话在不同位置序号不一致。
    const labels = new Map(), counts = new Map();
    for (const [id, title] of Object.entries(data.chats)) {
      const name = title?.trim();
      const base = name && name !== id ? name : "未命名会话";
      const count = (counts.get(base) || 0) + 1;
      counts.set(base, count);
      const label = count === 1 ? base : base + "（" + count + "）";
      labels.set(id, label);
      conversation.add(new Option(label, id));
    }
    const entries = Object.entries(data.bindings).flatMap(([id, items]) => items.map(item => [id, item]));
    list.replaceChildren(node("h2", "仓库绑定 · " + entries.length));
    if (!entries.length) list.append(node("p", "暂无绑定。在飞书私聊机器人或在群里 @机器人，然后刷新列表。", "empty"));
    for (const [id, item] of entries) {
      const row = node("article", undefined, "repo-row");
      const chat = node("div"), target = node("div");
      chat.append(node("strong", labels.get(id)));
      const url = link(item.repository + " ↗", "https://github.com/" + item.repository);
      url.target = "_blank";
      url.rel = "noopener noreferrer";
      target.append(url, node("code", item.verify_command || "未配置额外验收命令"));
      const edit = node("button", "编辑"), remove = node("button", "解除绑定", "repo-remove");
      edit.onclick = () => { selectChat(id, item); status(""); command.focus(); };
      remove.onclick = () => {
        if (confirm("解除 " + labels.get(id) + " 与 " + item.repository + " 的绑定？")) update(id, null, item);
      };
      const buttons = node("div", undefined, "repo-actions");
      buttons.append(edit, remove);
      row.append(chat, target, buttons);
      list.append(row);
    }
    selectChat(selected || (conversation.options.length === 2 ? conversation.options[1].value : ""));
  }
  async function update(id, binding, previous) {
    if (busy) return;
    lock(true);
    status(binding ? "正在核验仓库权限并保存…" : "正在解除绑定…");
    try {
      const next = await api("bindings", {chat_id:id, binding, previous});
      draw(next, binding ? id : "");
      status(binding ? "已保存，新任务立即使用此配置。" : "已解除绑定。");
    } catch (e) { status(e.message, true); }
    finally { lock(false); }
  }
  add.onclick = () => { selectChat(conversation.value); status(""); repo.focus(); };
  conversation.onchange = () => { selectChat(conversation.value); status(""); };
  repo.onchange = () => lock(busy);
  form.onsubmit = event => {
    event.preventDefault();
    const old = editing;
    if ((state.bindings[conversation.value] || []).some(item => item !== old && item.repository === repo.value)) {
      return status("该会话已绑定此仓库，请点击对应行的编辑按钮。", true);
    }
    if (old && old.repository !== repo.value && !confirm("将 " + old.repository + " 切换为 " + repo.value + "？")) return;
    update(conversation.value, {repository:repo.value, verify_command:command.value.trim()}, old);
  };
  refresh.onclick = async () => {
    let loaded = false;
    loading = true;
    lock(true);
    status("正在读取会话和仓库…");
    try {
      draw(await api("bindings"), conversation.value);
      loaded = true;
      connection.dataset.state = "online";
      connection.textContent = "本机服务已连接";
      status("");
      // 远程列表独立加载，GitHub 离线时也能操作本地解绑。
      remote.textContent = "正在读取 GitHub 仓库…";
      lock(false);
      // 仅对读取列表重试一次，避免短暂的网络故障被误判为需要重新授权。
      // 提交与解绑请求始终只发送一次，防止重复修改配置。
      const names = await api("repositories").catch(async () => {
        remote.textContent = "GitHub 暂时无法连接，正在重新读取…";
        await new Promise(resolve => setTimeout(resolve, 1000));
        return api("repositories");
      });
      choices = names;
      // 只追加未显示的仓库，保留会话对应的当前选择。
      for (const name of choices) if (![...repo.options].some(o => o.value === name)) repo.add(new Option(name, name));
      remote.textContent = "已发现 " + names.length + " 个可写且启用 Issues 的仓库。找不到会话时，请先私聊机器人或在群里 @机器人，再刷新列表。";
    } catch (e) {
      remote.textContent = e.message;
      if (!loaded) status("请刷新重试。", true);
    } finally {
      loading = false;
      if (!loaded) { lock(false); add.disabled = !state; }
      refresh.disabled = busy;
    }
  };
  refresh.click();
}
