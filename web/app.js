/* ============================================================
   界面逻辑
   各栏目独立维护自己的账号选择：同步、备份、静音互不干扰。
   状态集中在 S，写操作返回后重新拉取环境快照。
   ============================================================ */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const S = {
  data: null,
  sync: { source: null, targets: new Set(), cats: new Set() },
  pack: { accounts: new Set(), cats: new Set(), all: false },
  voice: { targets: new Set() },
  logSeq: 0,
  backups: [],
  exports: [],
  filesCache: {},
  busy: false,
};

const TYPE_LABEL = {
  copy: "账号同步",
  import: "导入前备份",
  prerestore: "还原前快照",
  delete: "删除前快照",
  package: "设置包",
  unknown: "其他",
};

/* --------------------------------------------------------- 基础 */

function esc(text) {
  return String(text == null ? "" : text).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

function bytesText(n) {
  if (!n) return "0 B";
  if (n < 1024) return n + " B";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
  return (n / 1024 / 1024).toFixed(2) + " MB";
}

async function api(path, body) {
  const options = { method: body === undefined ? "GET" : "POST", headers: {} };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const res = await fetch(path, options);
  let payload = null;
  try {
    payload = await res.json();
  } catch (err) {
    throw new Error("服务无响应，请确认程序仍在运行");
  }
  if (!res.ok || !payload.ok) {
    throw new Error(payload.error || ("请求失败（" + res.status + "）"));
  }
  return payload.data !== undefined ? payload.data : payload;
}

function toast(message, bad) {
  const node = document.createElement("div");
  node.className = "toast" + (bad ? " bad" : "");
  node.innerHTML = '<svg class="ico"><use href="#' + (bad ? "i-alert" : "i-check") + '"></use></svg><span>' + esc(message) + "</span>";
  $("#toasts").appendChild(node);
  setTimeout(() => {
    node.style.opacity = "0";
    node.style.transition = "opacity .25s";
    setTimeout(() => node.remove(), 260);
  }, bad ? 5200 : 3200);
}

/* 操作完成后把结果块带入视野 */
function focusResult(node) {
  if (!node) return;
  setTimeout(() => node.scrollIntoView({ behavior: "smooth", block: "center" }), 80);
}

function openModal({ title, body, actions }) {
  $("#modalTitle").textContent = title;
  $("#modalBody").innerHTML = body;
  const foot = $("#modalFoot");
  foot.innerHTML = "";
  (actions || []).forEach((action) => {
    const btn = document.createElement("button");
    btn.className = "btn " + (action.kind === "primary" ? "btn-primary" : action.kind === "danger" ? "btn-danger" : "");
    btn.textContent = action.label;
    btn.disabled = !!action.disabled;
    btn.addEventListener("click", () => action.onClick && action.onClick(btn));
    foot.appendChild(btn);
  });
  const cancel = document.createElement("button");
  cancel.className = "btn";
  cancel.textContent = "取消";
  cancel.addEventListener("click", closeModal);
  foot.insertBefore(cancel, foot.firstChild);
  $("#modal").hidden = false;
}

function closeModal() {
  $("#modal").hidden = true;
}

$("#modalClose").addEventListener("click", closeModal);
$("#modal").addEventListener("click", (e) => {
  if (e.target.id === "modal") closeModal();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#modal").hidden) closeModal();
});

/* --------------------------------------------------------- 状态 */

async function refresh(soft) {
  try {
    const data = await api("/api/state");
    applyState(data);
    if (!soft) await Promise.all([loadBackups(), loadExports()]);
  } catch (err) {
    toast(err.message, true);
  }
}

function accountById(id) {
  if (!S.data) return null;
  return S.data.accounts.find((a) => a.id === id) || null;
}

function accountName(id) {
  const acc = accountById(id);
  return acc ? acc.persona : String(id);
}

function applyState(data) {
  S.data = data;
  S.filesCache = {};
  const accounts = data.accounts;
  const ids = new Set(accounts.map((a) => a.id));

  if (!accounts.length) {
    S.sync.source = null;
    S.sync.targets.clear();
    S.pack.accounts.clear();
    S.voice.targets.clear();
    renderAll();
    return;
  }

  const richest = [...accounts].sort((a, b) => b.file_count - a.file_count)[0];

  if (!S.sync.source || !ids.has(S.sync.source)) S.sync.source = richest.id;
  if (!S.sync.cats.size) data.categories.filter((c) => c.default).forEach((c) => S.sync.cats.add(c.id));
  [...S.sync.targets].forEach((id) => {
    if (!ids.has(id) || id === S.sync.source) S.sync.targets.delete(id);
  });
  if (!S.sync.targets.size) {
    accounts.forEach((a) => {
      if (a.id !== S.sync.source) S.sync.targets.add(a.id);
    });
  }

  if (!S.pack.cats.size) data.categories.filter((c) => c.default).forEach((c) => S.pack.cats.add(c.id));
  [...S.pack.accounts].forEach((id) => { if (!ids.has(id)) S.pack.accounts.delete(id); });
  if (!S.pack.accounts.size) S.pack.accounts.add(S.sync.source);

  [...S.voice.targets].forEach((id) => { if (!ids.has(id)) S.voice.targets.delete(id); });
  if (!S.voice.targets.size) accounts.forEach((a) => S.voice.targets.add(a.id));

  renderAll();
}

/* --------------------------------------------------------- 渲染 */

function renderAll() {
  renderStrip();
  renderRunstate();
  renderSync();
  renderPack();
  renderVoice();
  renderEnv();
  renderGameCfg();
  $("#version").textContent = "本地控制台 v" + (S.data ? S.data.version : "");
  updateActionBar();
}

function renderStrip() {
  const steam = S.data ? S.data.steam : null;
  $("#steamPath").textContent = steam && steam.root ? steam.root : "未检测到";
  $("#steamPath").title = steam && steam.root ? steam.root : "";
  $("#csgoPath").textContent = steam && steam.csgo ? compactPath(steam.csgo, 2) : "未检测到";
  $("#csgoPath").title = steam && steam.csgo ? steam.csgo : "";
  $("#accCount").textContent = S.data ? S.data.accounts.length : 0;
}

function compactPath(path, keepTail) {
  const parts = String(path).split(/[\\/]/).filter(Boolean);
  if (parts.length <= keepTail + 1) return path;
  const head = /^[A-Za-z]:$/.test(parts[0]) ? parts[0] : parts[0] + ":";
  return head + "\\…\\" + parts.slice(-keepTail).join("\\");
}

function renderRunstate() {
  const rt = S.data ? S.data.runtime : { steam: false, cs2: false };
  $("#runstate").innerHTML =
    '<span class="state-pill ' + (rt.steam ? "on" : "") + '"><i></i>STEAM ' + (rt.steam ? "运行中" : "已退出") + "</span>" +
    '<span class="state-pill ' + (rt.cs2 ? "live" : "") + '"><i></i>CS2 ' + (rt.cs2 ? "运行中" : "已退出") + "</span>" +
    '<button class="btn btn-sm" id="btnRefresh"><svg class="ico"><use href="#i-refresh"></use></svg>刷新</button>';
  $("#btnRefresh").addEventListener("click", () => refresh(true));
}

/* 账号选择卡：hide 用于从列表中剔除账号，radio 为单选样式，locked 标记不可选卡片 */
function buildPicker(el, { selected, locked, lockedTag, radio, hide, metaText, onChange }) {
  const accounts = S.data ? S.data.accounts : [];
  const shown = hide ? accounts.filter((a) => !hide(a.id)) : accounts;
  if (!shown.length) {
    el.innerHTML = '<div class="muted" style="font-size:12px">未发现可选的 CS2 账号</div>';
    return;
  }
  el.innerHTML = shown.map((a) => {
    const on = selected.has(a.id);
    const lock = locked ? locked(a.id) : false;
    const meta = metaText ? metaText(a) : a.file_count + " 文件 · " + a.size;
    return (
      '<button class="pick' + (on ? " on" : "") + (lock ? " locked" : "") + (radio ? " radio" : "") +
      '" data-id="' + a.id + '" type="button" title="AccountID ' + esc(a.id) + '">' +
      '<span class="pick-ava">' + esc((a.persona || "?").charAt(0)) + "</span>" +
      '<span class="pick-body"><span class="pick-name">' + esc(a.persona) + "</span>" +
      '<span class="pick-meta">' + esc(meta) + "</span></span>" +
      (lock ? '<span class="pick-tag">' + esc(lockedTag || "已锁定") + "</span>" : '<span class="pick-mark"></span>') +
      "</button>"
    );
  }).join("");

  $$(".pick", el).forEach((node) => {
    node.addEventListener("click", () => {
      const id = node.dataset.id;
      if (locked && locked(id)) return;
      onChange(id, node);
    });
  });
}

function buildChips(el, catsSet, onChange, countAccount) {
  if (!S.data) return;
  el.innerHTML = S.data.categories.map((c) => {
    const on = catsSet.has(c.id);
    const count = countAccount ? (countAccount.categories[c.id] || 0) : null;
    return (
      '<button class="chip' + (on ? " on" : "") + '" data-cat="' + c.id + '" type="button" title="' + esc(c.desc) + '">' +
      '<span class="tick"></span><span>' + esc(c.label) +
      (count !== null ? "<small>" + (count ? count + " 个文件" : "源账号无此类文件") + "</small>" : "") +
      "</span></button>"
    );
  }).join("");

  $$(".chip", el).forEach((chip) => {
    chip.addEventListener("click", () => {
      const id = chip.dataset.cat;
      if (catsSet.has(id)) catsSet.delete(id);
      else catsSet.add(id);
      onChange();
    });
  });
}

/* --------------------------------------------------------- 同步视图 */

function renderSync() {
  if (!S.data) return;
  const src = accountById(S.sync.source);

  buildPicker($("#srcPicker"), {
    selected: new Set(S.sync.source ? [S.sync.source] : []),
    radio: true,
    onChange: (id) => {
      S.sync.source = id;
      S.sync.targets.clear();
      S.data.accounts.forEach((a) => { if (a.id !== id) S.sync.targets.add(a.id); });
      renderSync();
      renderPack();
    },
  });

  buildPicker($("#tgtPicker"), {
    selected: S.sync.targets,
    hide: (id) => id === S.sync.source,
    onChange: (id) => {
      if (S.sync.targets.has(id)) S.sync.targets.delete(id);
      else S.sync.targets.add(id);
      renderSync();
    },
  });

  $("#srcNote").textContent = src ? "userdata\\" + src.id + "\\730" : "—";
  $("#tgtCount").textContent = S.sync.targets.size;

  buildChips($("#catChips"), S.sync.cats, () => { renderSync(); }, src);
  const names = S.data.categories.filter((c) => S.sync.cats.has(c.id)).map((c) => c.label);
  $("#payloadNote").textContent = names.length ? names.join(" · ") : "尚未选择类别";

  const fileCount = src ? [...S.sync.cats].reduce((n, id) => n + (src.categories[id] || 0), 0) : 0;
  $("#actionHint").textContent = src
    ? "写入 " + S.sync.targets.size + " 个账号 · 每个账号 " + fileCount + " 个文件"
    : "";

  loadFiles();
}

/* 待写入清单：展示源账号在所选类别下会被复制的文件 */
async function loadFiles() {
  const wrap = $("#filePreview");
  if (!wrap) return;
  if (!S.sync.source) {
    wrap.innerHTML = '<div class="muted" style="font-size:12px">未选择主账号</div>';
    $("#fileNote").textContent = "—";
    return;
  }
  let files = S.filesCache[S.sync.source];
  if (!files) {
    try {
      const data = await api("/api/files?account=" + encodeURIComponent(S.sync.source));
      files = S.filesCache[S.sync.source] = data.files || [];
    } catch (err) {
      wrap.innerHTML = '<div class="muted" style="font-size:12px">读取文件清单失败</div>';
      return;
    }
  }
  const visible = files.filter((f) => S.sync.cats.has(f.cat));
  const total = visible.reduce((sum, f) => sum + f.bytes, 0);
  $("#fileNote").textContent = visible.length + " 个文件 · " + bytesText(total);
  wrap.innerHTML = visible.length
    ? visible.map((f) =>
        '<div class="file-cell"><span class="fn" title="' + esc(f.rel) + '">' +
        esc(f.rel.replace(/\//g, "\\")) + '</span><span class="fs">' + bytesText(f.bytes) + "</span></div>"
      ).join("")
    : '<div class="muted" style="font-size:12px">所选类别下没有文件</div>';
}

$("#btnSelectOthers").addEventListener("click", () => {
  if (!S.data) return;
  S.sync.targets.clear();
  S.data.accounts.forEach((a) => { if (a.id !== S.sync.source) S.sync.targets.add(a.id); });
  renderSync();
});

$("#btnClearTargets").addEventListener("click", () => {
  S.sync.targets.clear();
  renderSync();
});

$("#btnPreview").addEventListener("click", async () => {
  if (!S.sync.source) return toast("请先选择主账号", true);
  if (!S.sync.targets.size) return toast("请至少选择一个被覆盖账号", true);
  if (!S.sync.cats.size) return toast("请至少选择一个设置类别", true);
  try {
    const data = await api("/api/preview", {
      source: S.sync.source,
      targets: [...S.sync.targets],
      categories: [...S.sync.cats],
    });
    showPreviewModal(data);
  } catch (err) {
    toast(err.message, true);
  }
});

function showPreviewModal(data) {
  const blocked = data.runtime.cs2;
  const rows = data.targets.filter((t) => t.id !== S.sync.source).map((t) => {
    const acc = accountById(t.id) || { persona: t.id, id: t.id, size: "" };
    return (
      '<div class="modal-row"><div><div class="name">' + esc(acc.persona) + '</div>' +
      '<div class="meta">' + esc(t.id) + " · 现有 " + esc(acc.size || "") + "</div></div>" +
      '<div class="val">覆盖 ' + t.overwrite + " · 新建 " + t.create + "<br>" + esc(t.size) + "</div></div>"
    );
  }).join("");

  const cats = S.data.categories.filter((c) => S.sync.cats.has(c.id)).map((c) => c.label).join("、");

  const body =
    "<p>主账号 <b>" + esc(accountName(S.sync.source)) + "</b> 的 <b>" + data.source_files +
    "</b> 个文件（" + esc(data.source_size) + "）将写入以下账号：</p>" +
    '<div class="modal-list">' + rows + "</div>" +
    '<p>同步内容：<span class="mono">' + esc(cats) + "</span></p>" +
    "<p>被覆盖的文件会先完整备份，可从备份历史一键回滚；目标账号独有的同类文件保持原样。</p>" +
    (blocked
      ? '<div class="hint" style="margin-top:14px"><svg class="ico"><use href="#i-warn"></use></svg><div>' +
        "<b>CS2 正在运行。</b>此时写入可能产生冲突。" +
        '<br><label class="check" style="margin-top:8px"><input type="checkbox" id="forceOk"><span>我已退出游戏，或了解风险并坚持执行</span></label>' +
        "</div></div>"
      : "");

  openModal({
    title: "确认同步",
    body,
    actions: [{
      label: "执行同步",
      kind: "primary",
      disabled: blocked,
      onClick: (btn) => {
        if (blocked && !$("#forceOk").checked) return toast("请先勾选确认，或退出 CS2 后重试", true);
        btn.disabled = true;
        btn.textContent = "写入中…";
        runCopy(blocked);
      },
    }],
  });

  if (blocked) {
    const box = $("#forceOk");
    const actionBtn = $$("#modalFoot .btn").find((b) => b.textContent === "执行同步");
    box.addEventListener("change", () => { actionBtn.disabled = !box.checked; });
  }
}

async function runCopy(force) {
  try {
    const data = await api("/api/copy", {
      source: S.sync.source,
      targets: [...S.sync.targets],
      categories: [...S.sync.cats],
      force: !!force,
    });
    closeModal();
    renderSyncResult(data);
    toast("同步完成，" + data.targets + " 个账号已更新");
    await refresh(true);
    await loadBackups();
  } catch (err) {
    closeModal();
    toast(err.message, true);
  }
}

function renderSyncResult(data) {
  const failed = data.failed || [];
  $("#syncResult").innerHTML =
    '<div class="result' + (failed.length ? " bad" : "") + '">' +
    '<div class="result-title"><svg class="ico"><use href="#' + (failed.length ? "i-alert" : "i-check") + '"></use></svg>' +
    (failed.length ? "同步完成，部分文件写入失败" : "同步完成") + "</div>" +
    '<div class="result-rows">' +
    '<div class="r"><span>已写账号</span><b>' + data.targets + " 个</b></div>" +
    '<div class="r"><span>每个账号</span><b>' + data.files_per_target + " 个文件</b></div>" +
    '<div class="r"><span>备份编号</span><b>' + esc(data.backup_id) + "</b></div>" +
    (failed.length ? '<div class="r"><span>失败</span><b>' + failed.length + " 项</b></div>" : "") +
    "</div>" +
    '<div class="result-actions">' +
    '<button class="btn btn-sm" data-undo="' + esc(data.backup_id) + '">撤销本次同步</button>' +
    '<button class="btn btn-sm" data-reveal="backups">打开备份目录</button>' +
    "</div></div>";
  const undo = $("[data-undo]", $("#syncResult"));
  undo.addEventListener("click", () => confirmRestore(undo.dataset.undo));
  $("[data-reveal]", $("#syncResult")).addEventListener("click", reveal);
  focusResult($("#syncResult .result"));
}

/* --------------------------------------------------------- 备份与恢复 */

function renderPack() {
  if (!S.data) return;
  buildPicker($("#packPicker"), {
    selected: S.pack.all ? new Set(S.data.accounts.map((a) => a.id)) : S.pack.accounts,
    locked: () => S.pack.all,
    lockedTag: "全部",
    onChange: (id) => {
      if (S.pack.all) return;
      if (S.pack.accounts.has(id)) S.pack.accounts.delete(id);
      else S.pack.accounts.add(id);
      renderPack();
    },
  });

  buildChips($("#packChips"), S.pack.cats, () => renderPack(), null);

  const chosen = S.pack.all ? S.data.accounts : S.data.accounts.filter((a) => S.pack.accounts.has(a.id));
  const files = chosen.reduce((sum, a) => sum + [...S.pack.cats].reduce((n, id) => n + (a.categories[id] || 0), 0), 0);
  $("#packSummary").textContent = chosen.length ? chosen.length + " 个账号 · " + files + " 个文件" : "尚未选择账号";
  $("#packAll").checked = S.pack.all;
}

$("#packAll").addEventListener("change", (e) => {
  S.pack.all = e.target.checked;
  renderPack();
});

$("#btnExport").addEventListener("click", async () => {
  if (!S.pack.cats.size) return toast("请至少选择一个设置类别", true);
  const accounts = S.pack.all ? S.data.accounts.map((a) => a.id) : [...S.pack.accounts];
  if (!accounts.length) return toast("请至少选择一个账号", true);
  const btn = $("#btnExport");
  btn.disabled = true;
  try {
    const data = await api("/api/export", { accounts, categories: [...S.pack.cats] });
    $("#exportResult").innerHTML =
      '<div class="result"><div class="result-title"><svg class="ico"><use href="#i-check"></use></svg>设置包已生成</div>' +
      '<div class="result-rows">' +
      '<div class="r"><span>文件</span><b>' + esc(data.name) + "</b></div>" +
      '<div class="r"><span>包含</span><b>' + data.accounts + " 个账号 · " + data.files + " 个文件 · " + esc(data.size) + "</b></div>" +
      (data.game_cfg ? '<div class="r"><span>自定义 cfg</span><b>' + data.game_cfg + " 个</b></div>" : "") +
      "</div><div class=\"result-actions\">" +
      '<button class="btn btn-sm" data-reveal="exports">打开导出目录</button>' +
      "</div></div>";
    $("[data-reveal]", $("#exportResult")).addEventListener("click", reveal);
    focusResult($("#exportResult .result"));
    await loadExports();
    toast("设置包已生成");
  } catch (err) {
    toast(err.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("#btnRevealExports").addEventListener("click", () => reveal("exports"));
$("#btnUpload").addEventListener("click", () => $("#fileInput").click());

$("#fileInput").addEventListener("change", async (e) => {
  const file = e.target.files && e.target.files[0];
  if (!file) return;
  try {
    const res = await fetch("/api/upload?name=" + encodeURIComponent(file.name), {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
    });
    const payload = await res.json();
    if (!res.ok || !payload.ok) throw new Error(payload.error || "上传失败");
    toast("已上传 " + file.name);
    await loadExports();
    const sel = $("#importSelect");
    if ([...sel.options].some((o) => o.value === file.name)) sel.value = file.name;
  } catch (err) {
    toast(err.message, true);
  } finally {
    e.target.value = "";
  }
});

$("#btnImport").addEventListener("click", async () => {
  const name = $("#importSelect").value;
  if (!name) return toast("请先选择设置包", true);
  const mode = ($('input[name="importMode"]:checked') || {}).value || "apply";
  const targets = S.pack.all ? S.data.accounts.map((a) => a.id) : [...S.pack.accounts];
  if (mode === "apply" && !targets.length) return toast("请先选择要写入的账号", true);

  const rt = S.data.runtime;
  const blocked = rt.cs2;
  const body =
    "<p>设置包：<span class=\"mono\">" + esc(name) + "</span></p>" +
    "<p>写入方式：<b>" + (mode === "apply" ? "覆盖所选 " + targets.length + " 个账号" : "按包内原账号回灌") + "</b></p>" +
    "<p>被覆盖前的文件会自动备份。</p>" +
    (blocked ? '<div class="hint"><svg class="ico"><use href="#i-warn"></use></svg><div><b>CS2 正在运行。</b>此时写入可能产生冲突，建议先退出游戏。</div></div>' : "");

  openModal({
    title: "确认导入",
    body,
    actions: [{
      label: "执行导入",
      kind: "primary",
      onClick: async (btn) => {
        btn.disabled = true;
        btn.textContent = "导入中…";
        try {
          const data = await api("/api/import", {
            name,
            mode,
            targets,
            categories: [...S.pack.cats],
            force: blocked,
            restore_game_cfg: $("#importGameCfg").checked,
          });
          closeModal();
          const res = data.applied || {};
          let applied;
          if (Array.isArray(res.applied)) {
            applied = res.applied.map((x) => "账号 " + x.account + "：" + x.files + " 个文件").join("<br>");
          } else if (res.targets) {
            applied = "写入 " + res.targets + " 个账号 · 每账号 " + res.files_per_target + " 个文件";
          } else {
            applied = "";
          }
          $("#importResult").innerHTML =
            '<div class="result"><div class="result-title"><svg class="ico"><use href="#i-check"></use></svg>导入完成</div>' +
            '<div class="result-rows">' +
            '<div class="r"><span>结果</span><b>' + (applied || "无写入") + "</b></div>" +
            (res.backup_id ? '<div class="r"><span>备份编号</span><b>' + esc(res.backup_id) + "</b></div>" : "") +
            (data.game_cfg ? '<div class="r"><span>游戏 cfg</span><b>' + esc(data.game_cfg) + "</b></div>" : "") +
            "</div></div>";
          focusResult($("#importResult .result"));
          toast("导入完成");
          await refresh(true);
          await loadBackups();
        } catch (err) {
          closeModal();
          toast(err.message, true);
        }
      },
    }],
  });
});

async function loadExports() {
  try {
    const data = await api("/api/exports");
    S.exports = data.items || [];
    const sel = $("#importSelect");
    sel.innerHTML = S.exports.length
      ? S.exports.map((f) => '<option value="' + esc(f.name) + '">' + esc(f.name) + " · " + esc(f.size) + "</option>").join("")
      : '<option value="">暂无设置包，请先生成或上传</option>';
  } catch (err) {
    /* 设置包列表读取失败时保留下拉框原内容 */
  }
}

async function loadBackups() {
  try {
    const data = await api("/api/backups");
    S.backups = data.backups || [];
    const tbody = $("#backupTable tbody");
    if (!S.backups.length) {
      tbody.innerHTML = '<tr><td colspan="7" class="empty">暂无备份记录</td></tr>';
      return;
    }
    tbody.innerHTML = S.backups.map((b) => {
      const src = b.source && b.source.id ? b.source.id : "—";
      return (
        "<tr><td>" + esc((b.created || "").replace("T", " ")) + "</td>" +
        "<td>" + esc(TYPE_LABEL[b.kind] || b.kind) + "</td>" +
        '<td class="num">' + esc(src) + "</td>" +
        '<td class="num">' + (b.targets ? b.targets.length : 0) + "</td>" +
        '<td class="num">' + b.files + "</td>" +
        '<td class="num">' + bytesText(b.bytes) + "</td>" +
        '<td style="text-align:right">' + (b.restorable
          ? '<button class="btn btn-sm" data-restore="' + esc(b.id) + '">恢复</button>'
          : '<span class="muted" style="font-size:11px">不可恢复</span>') + "</td></tr>"
      );
    }).join("");
    $$("[data-restore]", tbody).forEach((btn) => {
      btn.addEventListener("click", () => confirmRestore(btn.dataset.restore));
    });
  } catch (err) {
    toast(err.message, true);
  }
}

/* --------------------------------------------------------- 语音 */

function renderVoice() {
  if (!S.data) return;
  buildPicker($("#voicePicker"), {
    selected: S.voice.targets,
    metaText: (a) => {
      const vb = a.voice_ban;
      if (!vb.exists) return "无记录文件";
      return vb.size > 0 ? "存在默认静音 · " + bytesText(vb.size) : "已清空";
    },
    onChange: (id) => {
      if (S.voice.targets.has(id)) S.voice.targets.delete(id);
      else S.voice.targets.add(id);
      renderVoice();
    },
  });
  $("#voiceCount").textContent = S.voice.targets.size;
  $("#btnVoiceRun").disabled = S.voice.targets.size === 0;

  const list = S.data.accounts;
  const wrap = $("#voiceList");
  const head = '<div class="voice-head"><span>账号</span><span>文件大小</span><span>状态</span></div>';
  wrap.innerHTML = list.length
    ? head + list.map((a) => {
        const vb = a.voice_ban;
        const state = !vb.exists ? "无记录文件" : vb.size > 0 ? "存在默认静音" : "已清空";
        const sizeCls = vb.exists && vb.size === 0 ? "size zero" : "size";
        return (
          '<div class="voice-row">' +
          '<div class="vb-name"><span class="name">' + esc(a.persona) + '</span><span class="id">' + esc(a.id) + "</span></div>" +
          '<div class="' + sizeCls + '">' + (vb.exists ? esc(bytesText(vb.size)) : "—") + "</div>" +
          '<div class="state">' + state + "</div></div>"
        );
      }).join("")
    : '<div class="voice-row"><span class="muted">未发现账号</span></div>';

  $("#paramText").textContent = S.data.voice_param || "-worldwide";
}

$("#btnVoiceSelectAll").addEventListener("click", () => {
  if (!S.data) return;
  S.data.accounts.forEach((a) => S.voice.targets.add(a.id));
  renderVoice();
});

$("#btnVoiceClear").addEventListener("click", () => {
  S.voice.targets.clear();
  renderVoice();
});

$("#btnVoiceRun").addEventListener("click", () => {
  if (!S.voice.targets.size) return toast("请先选择账号", true);
  const list = S.data.accounts.filter((a) => S.voice.targets.has(a.id));
  const rows = list.map((a) => {
    const vb = a.voice_ban;
    const val = !vb.exists ? "无文件" : vb.size > 0 ? bytesText(vb.size) : "已清空";
    return '<div class="modal-row"><div><div class="name">' + esc(a.persona) + "</div>" +
      '<div class="meta">' + esc(a.id) + '</div></div><div class="val">' + val + "</div></div>";
  }).join("");

  const body =
    "<p>将把下列账号的 <span class=\"mono\">voice_ban.dt</span> 清空，文件本身保留为空文件：</p>" +
    '<div class="modal-list">' + rows + "</div>" +
    "<p>清空后所有人默认可听，demo 语音同样恢复。之后按需在平台启动参数中填入 <span class=\"mono\">-worldwide</span>。</p>";

  openModal({
    title: "确认清空语音名单",
    body,
    actions: [{
      label: "清空文件",
      kind: "danger",
      onClick: async (btn) => {
        btn.disabled = true;
        btn.textContent = "处理中…";
        try {
          const data = await api("/api/voiceban", { targets: [...S.voice.targets] });
          closeModal();
          renderVoiceResult(data);
          toast("已处理 " + data.hit + " 个文件");
          await refresh(true);
        } catch (err) {
          closeModal();
          toast(err.message, true);
        }
      },
    }],
  });
});

function renderVoiceResult(data) {
  const rows = (data.results || []).map((r) => {
    return '<div class="r"><span>' + esc(accountName(r.account)) + " · " + esc(r.account) + "</span><b>" +
      (r.ok ? bytesText(r.before) + " → 0 B" : (r.error || "失败")) + "</b></div>";
  }).join("");

  $("#voiceResult").innerHTML =
    '<div class="result">' +
    '<div class="result-title"><svg class="ico"><use href="#i-check"></use></svg>' +
    "已清空 " + data.cleared + " 个文件（命中 " + data.hit + " 个）</div>" +
    '<div class="result-rows">' + (rows || '<div class="r"><span>没有找到 voice_ban.dt</span><b>—</b></div>') + "</div>" +
    '<p style="margin:12px 0 0;font-size:12px">下一步：按需加入启动参数 <span class="mono">-worldwide</span>，启动游戏验证语音。</p>' +
    "</div>";
  focusResult($("#voiceResult .result"));
}

$("#btnCopyParam").addEventListener("click", async () => {
  const text = $("#paramText").textContent.trim();
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制 " + text);
  } catch (err) {
    const range = document.createRange();
    range.selectNodeContents($("#paramText"));
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
    toast("已选中，请按 Ctrl+C 复制", true);
  }
});

/* --------------------------------------------------------- 环境 */

function renderEnv() {
  if (!S.data) return;
  const steam = S.data.steam;
  const rows = [
    ["STEAM 根目录", steam.root || "未检测到"],
    ["USERDATA", steam.userdata || "—"],
    ["CS2 目录", steam.csgo || "未在游戏库中找到"],
    ["识别方式", { registry: "注册表", manual: "手动指定", scan: "磁盘扫描", none: "未识别" }[steam.source] || steam.source],
    ["备份目录", S.data.backup_dir],
    ["导出目录", S.data.export_dir],
  ];
  $("#envPaths").innerHTML = rows.map(([k, v]) => "<dt>" + esc(k) + "</dt><dd>" + esc(v) + "</dd>").join("");

  $("#accTable tbody").innerHTML = S.data.accounts.map((a) => {
    const voice = !a.voice_ban.exists ? "无文件" : a.voice_ban.size > 0 ? a.voice_ban.size + " B" : "空文件";
    const cls = !a.voice_ban.exists ? "" : a.voice_ban.size > 0 ? "red" : "green";
    return (
      "<tr><td><span class='who'>" + esc(a.persona) + "</span><span class='sub'>" + esc(a.id) + "</span></td>" +
      "<td>" + esc(a.login || "—") + "</td>" +
      '<td class="num">' + esc(a.id) + "</td>" +
      '<td class="num">' + a.file_count + "</td>" +
      '<td class="num">' + esc(a.size) + "</td>" +
      "<td>" + esc(a.updated || "—") + "</td>" +
      '<td><span class="badge ' + cls + '">' + voice + "</span></td>" +
      '<td style="text-align:right"><button class="btn btn-sm" data-del="' + a.id + '">删除</button></td></tr>'
    );
  }).join("");

  $$("[data-del]", $("#accTable tbody")).forEach((btn) => {
    btn.addEventListener("click", () => confirmDelete(btn.dataset.del));
  });
}

/* 删除账号：移除本机 CS2 数据，删除前留快照并移入回收站 */
function confirmDelete(id) {
  const acc = accountById(id);
  if (!acc) return;
  openModal({
    title: "删除账号数据",
    body:
      "<p>将移除账号 <b>" + esc(acc.persona) + "</b>（" + esc(id) + "）在本机的 CS2 数据目录：<br>" +
      '<span class="mono">userdata\\' + esc(id) + "\\730</span></p>" +
      "<p>包含控制台设置、键位、视频设置、购买偏好与语音名单。</p>" +
      '<div class="hint"><svg class="ico"><use href="#i-warn"></use></svg><div>' +
      "删除前会在 <b>backups</b> 下保存一份完整快照；数据目录移入回收站，可从回收站还原。<br>" +
      "Steam 登录信息不受影响，账号仍可在 Steam 中切换。</div></div>",
    actions: [{
      label: "删除",
      kind: "danger",
      onClick: async (btn) => {
        btn.disabled = true;
        btn.textContent = "删除中…";
        try {
          const data = await api("/api/account/delete", { account: id });
          closeModal();
          toast((data.method === "recycle" ? "已移入回收站：" : "已移至隔离区：") + acc.persona);
          await refresh(false);
        } catch (err) {
          closeModal();
          toast(err.message, true);
        }
      },
    }],
  });
}

function renderGameCfg() {
  if (!S.data) return;
  const list = S.data.game_cfg || [];
  $("#gameCfgList").innerHTML = list.length
    ? list.map((f) => '<div class="file-item"><span>' + esc(f.name) + "</span><span>" + bytesText(f.bytes) + "</span></div>").join("")
    : '<div class="muted" style="font-size:12px">未在游戏目录中找到自定义 cfg</div>';
}

/* --------------------------------------------------------- 还原 */

function confirmRestore(id) {
  const backup = S.backups.find((b) => b.id === id);
  const rt = S.data.runtime;
  const body =
    "<p>将把备份 <span class=\"mono\">" + esc(id) + "</span> 中的文件回写到对应账号，" +
    "备份中标记为“新增”的文件会被移除，恢复为备份时的状态。</p>" +
    (backup ? "<p>涉及账号：<b>" + (backup.targets || []).map(accountName).join("、") + "</b>，共 " + backup.files + " 条记录。</p>" : "") +
    "<p>还原前会再次快照当前状态。</p>" +
    (rt.cs2 ? '<div class="hint"><svg class="ico"><use href="#i-warn"></use></svg><div><b>CS2 正在运行</b>，还原可能产生冲突。</div></div>' : "");

  openModal({
    title: "确认恢复",
    body,
    actions: [{
      label: "执行恢复",
      kind: "danger",
      onClick: async (btn) => {
        btn.disabled = true;
        btn.textContent = "恢复中…";
        try {
          const data = await api("/api/restore", { id, force: true });
          closeModal();
          toast("已回写 " + data.restored + " 个文件，移除 " + data.removed + " 个新增文件");
          await refresh(true);
          await loadBackups();
        } catch (err) {
          closeModal();
          toast(err.message, true);
        }
      },
    }],
  });
}

/* --------------------------------------------------------- 日志 */

async function pollLogs() {
  try {
    const data = await api("/api/logs?since=" + S.logSeq);
    if (data.logs && data.logs.length) {
      const body = $("#consoleBody");
      const stick = body.scrollTop + body.clientHeight >= body.scrollHeight - 24;
      data.logs.forEach((item) => {
        S.logSeq = Math.max(S.logSeq, item.seq);
        const line = document.createElement("div");
        line.className = "log-line " + (item.level || "info");
        line.innerHTML = '<span class="t">' + esc(item.time) + "</span><span>" + esc(item.msg) + "</span>";
        body.appendChild(line);
      });
      while (body.childElementCount > 400) body.removeChild(body.firstChild);
      if (stick) body.scrollTop = body.scrollHeight;
    }
  } catch (err) {
    /* 服务重启期间日志轮询自动跳过 */
  }
}

/* --------------------------------------------------------- 目录与检测 */

async function reveal(e) {
  const which = e && e.currentTarget ? e.currentTarget.dataset.reveal : e;
  try {
    await api("/api/reveal", { which });
  } catch (err) {
    toast(err.message, true);
  }
}

$("#btnRevealBackups").addEventListener("click", () => reveal("backups"));
$("#btnRevealApp").addEventListener("click", () => reveal("app"));
$("#btnRevealLogs").addEventListener("click", () => reveal("logs"));
$("#btnReloadBackups").addEventListener("click", loadBackups);

$("#btnDetect").addEventListener("click", async () => {
  try {
    const data = await api("/api/detect", {});
    applyState(data);
    toast("检测完成");
  } catch (err) {
    toast(err.message, true);
  }
});

$("#btnSetPath").addEventListener("click", () => {
  const current = S.data && S.data.steam.root ? S.data.steam.root : "";
  openModal({
    title: "指定 Steam 目录",
    body:
      "<p>填写 Steam 根目录（包含 <span class=\"mono\">config</span> 与 <span class=\"mono\">userdata</span> 文件夹）。留空则恢复自动检测。</p>" +
      '<input class="select" id="pathInput" style="margin-top:6px" placeholder="C:\\Program Files (x86)\\Steam" value="' + esc(current) + '">',
    actions: [{
      label: "保存并检测",
      kind: "primary",
      onClick: async (btn) => {
        btn.disabled = true;
        try {
          const data = await api("/api/detect", { steam_root: $("#pathInput").value.trim() });
          closeModal();
          applyState(data);
          toast(data.steam.found ? "目录已更新" : "目录无效，已保留自动检测", !data.steam.found);
        } catch (err) {
          toast(err.message, true);
          btn.disabled = false;
        }
      },
    }],
  });
});

$("#btnQuit").addEventListener("click", () => {
  openModal({
    title: "退出程序",
    body: "<p>退出后本地服务停止，页面失去连接。再次使用请运行程序目录下的“启动.bat”。</p>",
    actions: [{
      label: "退出",
      kind: "danger",
      onClick: async (btn) => {
        btn.disabled = true;
        try {
          await api("/api/shutdown", {});
        } catch (err) {
          /* 服务关闭后本页不再刷新 */
        }
        document.body.innerHTML =
          '<div style="display:grid;place-items:center;height:100vh;font-family:Segoe UI,sans-serif;color:#8b9894">' +
          '<div style="text-align:center"><div style="font-size:15px;color:#e7ede9;margin-bottom:8px">程序已退出</div>' +
          '<div style="font-size:12px">可关闭此页面</div></div></div>';
      },
    }],
  });
});

$("#btnToggleLog").addEventListener("click", (e) => {
  const box = $("#console");
  box.classList.toggle("collapsed");
  e.target.textContent = box.classList.contains("collapsed") ? "展开" : "收起";
});

$("#btnClearLog").addEventListener("click", () => {
  $("#consoleBody").innerHTML = "";
});

/* --------------------------------------------------------- 视图切换 */

$$(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    $$(".tab").forEach((t) => t.classList.toggle("active", t === tab));
    $$(".view").forEach((v) => v.classList.toggle("active", v.dataset.view === tab.dataset.view));
    $(".viewport").scrollTop = 0;
    updateActionBar();
  });
});

/* 操作条跟随同步页显隐 */
function updateActionBar() {
  const bar = $("#syncBar");
  if (!bar) return;
  const active = $(".view.active");
  bar.hidden = !(active && active.dataset.view === "sync");
  const note = $(".actionbar-note", bar);
  if (note) note.hidden = !(S.data && S.data.runtime.cs2);
}

/* --------------------------------------------------------- 启动 */

(async function boot() {
  await refresh(false);
  await pollLogs();
  setInterval(pollLogs, 2200);
  setInterval(() => {
    if (S.busy) return;
    api("/api/state").then((d) => {
      if (JSON.stringify(S.data && S.data.runtime) !== JSON.stringify(d.runtime)) applyState(d);
    }).catch(() => {});
  }, 15000);
})();
