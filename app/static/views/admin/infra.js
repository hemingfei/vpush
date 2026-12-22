export function createAdminInfraView(dependencies) {
  const {
    $,
    state,
    api,
    flash,
    escapeHtml,
    routeStillActive,
    currentRouteSeq,
    currentAdminSeq,
    sessionOwnerStillActive,
    imaMountState,
    fmtTs,
    imaStoragePanelHtml,
    logout,
    PLATFORM_LABELS,
  showConfirm,
  } = dependencies;

  function renderArmStorage(data) {
    const box = document.getElementById("ima-storage-health");
    const status = document.getElementById("ima-storage-status");
    if (!box) return;
    const pull = data.pull || {};
    let pullText = "未配置 /pull";
    if (pull.configured) {
      pullText = pull.ok ? "ARM /pull 正常" : `ARM /pull 不可达（${pull.status || "失败"}）`;
      if (pull.circuit_open) pullText += " · 熔断打开，短时间内不再打 ARM";
    }
    if (status) status.textContent = pullText;
    const when = data.last_finished_at ? fmtTs(data.last_finished_at) : "无";
    const next = data.next_run_at ? fmtTs(data.next_run_at) : "未排程";
    const err = data.last_error ? `<p class="muted">上次错误：${escapeHtml(data.last_error)}</p>` : "";
    const rows = (data.libraries || []).map((row) => {
      const done = row.finished_at ? fmtTs(row.finished_at) : "—";
      const note = row.error ? escapeHtml(row.error) : "—";
      return `<tr><td>${escapeHtml(row.name || row.id || "")}</td><td>${row.downloaded || 0}</td><td>${row.failed || 0}</td><td>${escapeHtml(done)}</td><td>${note}</td></tr>`;
    }).join("");
    const table = rows
      ? `<table id="ima-arm-groups"><thead><tr><th>知识库</th><th>下载</th><th>失败</th><th>结束</th><th>说明</th></tr></thead><tbody>${rows}</tbody></table>`
      : `<p class="muted">还没有分库记录。</p>`;
    box.innerHTML = `<p class="section-meta">最近采集 ${escapeHtml(when)} · 成功 ${data.groups || 0} 个库 · 下载 ${data.downloaded || 0} · 失败 ${data.failed || 0}</p>${err}${table}<p class="section-meta">下一轮 ${escapeHtml(next)}（每天 01:00 / 09:00 / 17:00）</p>`;
  }

  async function loadStorageHealth() {
    const box = document.getElementById("ima-storage-health");
    const status = document.getElementById("ima-storage-status");
    if (!box) return;
    try {
      renderArmStorage(await api("/api/admin/ima-arm"));
    } catch (err) {
      if (status) status.textContent = "ARM 状态加载失败";
      box.innerHTML = `<p class="muted">${escapeHtml(err.message)}</p>`;
    }
  }

  async function refreshImaStorage() {
    const btn = $("#ima-storage-refresh");
    if (btn?.disabled) return;
    const routeSeq = currentRouteSeq();
    const token = state.token;
    const sessionGeneration = imaMountState.sessionGeneration;
    if (btn) btn.disabled = true;
    try {
      const data = await api("/api/admin/ima-arm");
      if (!sessionOwnerStillActive(routeSeq, token, sessionGeneration)) return;
      renderArmStorage(data);
      flash("ARM 状态已刷新");
    } catch (err) {
      if (!sessionOwnerStillActive(routeSeq, token, sessionGeneration)) return;
      flash(err.message, "error");
    } finally {
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }

  function fmtBytes(n) {
    const v = Number(n) || 0;
    if (v >= 1073741824) return (v / 1073741824).toFixed(2) + " GB";
    if (v >= 1048576) return (v / 1048576).toFixed(1) + " MB";
    if (v >= 1024) return (v / 1024).toFixed(1) + " KB";
    return v + " B";
  }

  function imageCleanMonths() {
    return Number((document.getElementById("img-clean-months") || {}).value) || 3;
  }

  async function loadImageDirectHosts() {
    const ta = document.getElementById("img-direct-hosts");
    if (!ta) return;
    try {
      const data = await api("/api/admin/images/policy");
      ta.value = (data.direct_hosts || []).join("\n");
    } catch (err) {
      flash(`直连名单加载失败：${err.message}`, "error");
    }
  }

  async function saveImageDirectHosts() {
    const ta = document.getElementById("img-direct-hosts");
    if (!ta) return;
    const btn = document.getElementById("img-direct-save");
    if (btn) { btn.disabled = true; }
    try {
      const directHosts = ta.value.split("\n").map((s) => s.trim()).filter(Boolean);
      const data = await api("/api/admin/images/policy", {
        method: "PUT",
        body: JSON.stringify({ direct_hosts: directHosts }),
      });
      ta.value = (data.direct_hosts || []).join("\n");
      flash("直连域名已保存，之后采集的图片按新名单处理");
    } catch (err) {
      flash(`保存失败：${err.message}`, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function loadAdminImages() {
    const body = $("#admin-body");
    if (!body) return;
    body.innerHTML = `
      <section class="section-panel">
        <header class="section-head"><div>
          <h2 class="section-title">图片直连（不缓存）</h2>
          <p class="section-meta">名单内域名的帖子图片不做服务端下载缓存，浏览器直接访问原图地址，图片补缓存任务同样跳过。匹配含子域名（填 dingtalk.com 会命中全部子域）。未配置时默认直连 static.dingtalk.com；清空并保存可关闭直连、恢复全部缓存。</p>
        </div></header>
        <label class="form-label"><span>直连域名</span>
          <textarea id="img-direct-hosts" class="form-control" rows="4" placeholder="static.dingtalk.com&#10;一行一个域名"></textarea>
        </label>
        <div class="cfg-save-row"><button type="button" class="btn-normal" id="img-direct-save" onclick="saveImageDirectHosts()">保存直连域名</button></div>
      </section>
      <section class="section-panel">
        <header class="section-head"><div>
          <h2 class="section-title">本地图片缓存清理</h2>
          <p class="section-meta">删除帖子图片的本地缓存文件以释放磁盘。帖子与正文保留，但被清理的图片将无法再显示。同一张图若仍被时间范围外的帖子引用则自动保留；「孤儿图片」指帖子已被定期清理删除、文件却留在磁盘的老图，无法归属大V，按文件时间单独勾选清理。</p>
        </div></header>
        <div class="toolbar">
          <label>清理 <select id="img-clean-months" class="form-control">
            <option value="1">1 个月</option>
            <option value="3" selected>3 个月</option>
            <option value="6">6 个月</option>
            <option value="12">12 个月</option>
            <option value="24">24 个月</option>
          </select> 前的图片</label>
          <button type="button" class="btn-normal" id="img-clean-scan" onclick="scanImageCleanup()">统计</button>
        </div>
        <div id="img-clean-result"><p class="muted">先选时间范围，点「统计」看可清理量。</p></div>
      </section>`;
    loadImageDirectHosts();
  }

  function renderImageCleanupPreview(data) {
    const box = document.getElementById("img-clean-result");
    if (!box) return;
    const kols = data.kols || [];
    const orphan = data.orphans || { images: 0, bytes: 0 };
    if (!kols.length && !orphan.images) {
      box.innerHTML = `<p class="section-meta">没有可清理的图片——该时间范围内没有老图。</p>`;
      return;
    }
    const rows = kols.map((k) => `
      <tr>
        <td><input type="checkbox" class="imgclean-kol" data-id="${k.kol_id}" checked></td>
        <td data-label="大V">${escapeHtml(k.kol_name || `KOL ${k.kol_id}`)}</td>
        <td class="ak-hide-mobile" data-label="平台">${escapeHtml(PLATFORM_LABELS[k.platform] || k.platform || "—")}</td>
        <td data-label="图片">${k.images} 张</td>
        <td data-label="体积">${fmtBytes(k.bytes)}</td>
      </tr>`).join("");
    const orphanRow = orphan.images ? `
      <tr>
        <td><input type="checkbox" id="imgclean-orphans" checked></td>
        <td data-label="大V">无引用孤儿图片</td>
        <td class="ak-hide-mobile" data-label="平台">—</td>
        <td data-label="图片">${orphan.images} 张</td>
        <td data-label="体积">${fmtBytes(orphan.bytes)}</td>
      </tr>` : "";
    const skips = [];
    if ((data.skipped_undated ?? 0) > 0) skips.push(`${data.skipped_undated} 个帖子时间无法判定已跳过`);
    if ((data.skipped_invalid ?? 0) > 0) skips.push(`${data.skipped_invalid} 条异常图片记录已跳过`);
    box.innerHTML = `
      ${skips.length ? `<p class="section-meta">${escapeHtml(skips.join("；"))}</p>` : ""}
      <div class="table-wrap">
        <table class="ak-table">
          <thead><tr>
            <th><input type="checkbox" onchange="toggleAllImageCleanup(this)" checked></th>
            <th>大V</th><th class="ak-hide-mobile">平台</th><th>图片</th><th>体积</th>
          </tr></thead>
          <tbody>${rows}${orphanRow}</tbody>
        </table>
      </div>
      <div class="cfg-save-row">
        <button type="button" class="btn-normal danger" id="img-clean-run" onclick="runImageCleanup()">执行清理</button>
      </div>`;
  }

  async function scanImageCleanup() {
    const box = document.getElementById("img-clean-result");
    const btn = document.getElementById("img-clean-scan");
    if (!box) return;
    if (btn) { btn.disabled = true; btn.textContent = "统计中…"; }
    try {
      const data = await api("/api/admin/images/cleanup/preview", {
        method: "POST",
        body: JSON.stringify({ months: imageCleanMonths() }),
      });
      renderImageCleanupPreview(data);
    } catch (err) {
      box.innerHTML = `<p class="muted">统计失败：${escapeHtml(err.message)}</p>`;
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "统计"; }
    }
  }

  function toggleAllImageCleanup(cb) {
    document.querySelectorAll(".imgclean-kol").forEach((el) => { el.checked = cb.checked; });
    const orphan = document.getElementById("imgclean-orphans");
    if (orphan) orphan.checked = cb.checked;
  }

  async function runImageCleanup() {
    const kolIds = [...document.querySelectorAll(".imgclean-kol:checked")].map((el) => Number(el.dataset.id));
    const includeOrphans = !!(document.getElementById("imgclean-orphans") || {}).checked;
    if (!kolIds.length && !includeOrphans) {
      flash("请先勾选要清理的大V或孤儿图片", "error");
      return;
    }
    if (!(await showConfirm("确认删除选中的本地图片文件？删除后对应帖子的图片将无法再显示。"))) return;
    const btn = document.getElementById("img-clean-run");
    if (btn) { btn.disabled = true; btn.textContent = "清理中…"; }
    try {
      const r = await api("/api/admin/images/cleanup", {
        method: "POST",
        body: JSON.stringify({
          months: imageCleanMonths(),
          kol_ids: kolIds,
          include_orphans: includeOrphans,
        }),
      });
      const totalDeleted = (r.deleted_files || 0) + (r.orphan_files || 0);
      const parts = [`已删除图片 ${totalDeleted} 张`, `释放 ${fmtBytes((r.freed_bytes || 0) + (r.orphan_bytes || 0))}`];
      if (r.kept_shared) parts.push(`${r.kept_shared} 张因仍被其他帖子引用而保留`);
      flash(parts.join("，"));
      scanImageCleanup();
    } catch (err) {
      flash(`清理失败：${err.message}`, "error");
    } finally {
      if (btn && document.body.contains(btn)) { btn.disabled = false; btn.textContent = "执行清理"; }
    }
  }

  function proxyStatusLabel(status) {
    return { unknown: "未测", ok: "可用", dead: "失效" }[status] || "未知";
  }

  function proxyStatusClass(status) {
    return { ok: "status-ok", dead: "status-fail" }[status] || "";
  }

  function proxyOptionLabel(row) {
    const auth = row.username ? `${escapeHtml(row.username)}@` : "";
    return `#${row.id} ${row.protocol} ${auth}${escapeHtml(row.host)}:${row.port}`;
  }

  function proxyBusy(btn, on) {
    if (!btn) return false;
    if (on && btn.disabled) return true;
    btn.disabled = on;
    return false;
  }

  async function loadProxyAdmin() {
    const box = $("#st-proxies");
    if (!box) return;
    const drafts = {};
    document.querySelectorAll("textarea[id^='pp-import-']").forEach((el) => {
      if (el.value) drafts[el.id] = el.value;
    });
    try {
      const [routes, pools, proxies] = await Promise.all([
        api("/api/admin/proxy-routes"),
        api("/api/admin/proxy-pools"),
        api("/api/admin/proxies"),
      ]);
      box.innerHTML = renderProxyAdmin(routes, pools.items || [], proxies.items || []);
      Object.entries(drafts).forEach(([id, text]) => {
        const el = document.getElementById(id);
        if (el) el.value = text;
      });
      ["xueqiu", "combination", "weibo", "twitter"].forEach((p) => {
        const r = routes[p] || {};
        if (r.pool_id && $(`#pr-${p}-pool`)) $(`#pr-${p}-pool`).value = String(r.pool_id);
        if (r.proxy_id && $(`#pr-${p}-proxy`)) $(`#pr-${p}-proxy`).value = String(r.proxy_id);
        syncProxyRouteInputs(p);
      });
    } catch (err) {
      box.innerHTML = `<p class="muted">${escapeHtml(err.message || "加载代理失败")}</p>
        <div class="toolbar"><button type="button" class="btn-ghost" onclick="loadProxyAdmin()">重试</button></div>`;
    }
  }

  function renderProxyAdmin(routes, pools, proxies) {
    const platforms = ["xueqiu", "combination", "weibo", "twitter"];
    const poolOpts = pools.length
      ? pools.map((p) => `<option value="${p.id}">${escapeHtml(p.name)}（${p.proxy_count}）</option>`).join("")
      : `<option value="">先创建代理池</option>`;
    const proxyOpts = proxies.length
      ? proxies.map((p) => `<option value="${p.id}">${proxyOptionLabel(p)}</option>`).join("")
      : `<option value="">先导入或提取代理</option>`;
    const routeRows = platforms.map((p) => {
      const r = routes[p] || { mode: "direct" };
      const label = PLATFORM_LABELS[p];
      return `<div class="proxy-route">
        <label class="cfg-field">
          <span>${label}</span>
          <select id="pr-${p}-mode" class="form-control" onchange="syncProxyRouteInputs('${p}')">
            <option value="direct"${r.mode === "direct" ? " selected" : ""}>直连</option>
            <option value="pool"${r.mode === "pool" ? " selected" : ""}>指定池</option>
            <option value="proxy"${r.mode === "proxy" ? " selected" : ""}>指定代理</option>
          </select>
        </label>
        <label class="cfg-field" id="pr-${p}-pool-wrap"${r.mode === "pool" ? "" : " hidden"}>
          <span>代理池</span>
          <select id="pr-${p}-pool" class="form-control" aria-label="${label} 代理池">${poolOpts}</select>
        </label>
        <label class="cfg-field" id="pr-${p}-proxy-wrap"${r.mode === "proxy" ? "" : " hidden"}>
          <span>指定代理</span>
          <select id="pr-${p}-proxy" class="form-control" aria-label="${label} 指定代理">${proxyOpts}</select>
        </label>
      </div>`;
    }).join("");
    const poolCards = pools.map((p) => {
      const rows = proxies.filter((x) => x.pool_id === p.id);
      const lines = rows.map((x) => {
        const statusClass = proxyStatusClass(x.status);
        return `<tr>
        <td class="ak-hide-mobile" data-label="协议">${escapeHtml(x.protocol)}</td>
        <td data-label="地址">${escapeHtml(x.host)}:${x.port}</td>
        <td class="ak-hide-mobile" data-label="账号">${escapeHtml(x.username || "—")}</td>
        <td data-label="状态"${statusClass ? ` class="${statusClass}"` : ""}>${escapeHtml(proxyStatusLabel(x.status))}</td>
        <td class="ak-hide-mobile" data-label="来源">${x.source === "extract" ? "提取" : "手动"}</td>
        <td data-label="过期">${x.expires_at ? fmtTs(x.expires_at) : "—"}</td>
        <td class="ak-actions" data-label="操作">
          <button type="button" class="btn-sm" data-proxy-test="${x.id}" onclick="testProxyNode(${x.id})">测试</button>
          <button type="button" class="btn-sm danger" onclick="deleteProxyNode(${x.id})">删除</button>
        </td>
      </tr>`;
      }).join("");
      const extract = p.kind === "extract"
        ? `<p class="section-meta proxy-extract-url">提取 ${escapeHtml(p.extract_url || "未填")}${p.last_error ? ` · 上次错误 ${escapeHtml(p.last_error)}` : ""}</p>
           <div class="toolbar"><button type="button" class="btn-ghost" data-proxy-extract="${p.id}" onclick="extractProxyPool(${p.id})">立即提取</button></div>`
        : "";
      return `<section class="section-panel">
        <header class="section-head rc-list-head"><div>
          <h2 class="section-title">${escapeHtml(p.name)} <span class="hint">${p.kind === "extract" ? "提取池" : "静态池"} · ${escapeHtml(p.protocol)}</span></h2>
          ${extract}
        </div>
        <button type="button" class="btn-ghost danger" onclick="deleteProxyPool(${p.id})">删除池</button></header>
        <label class="form-label" for="pp-import-${p.id}"><span>导入节点</span>
          <textarea id="pp-import-${p.id}" class="form-control cookie-paste proxy-import" rows="3" placeholder="host:port 或 socks5://user:pass@host:port，一行一条"></textarea>
        </label>
        <div class="toolbar">
          <button type="button" class="btn-normal" data-proxy-import="${p.id}" onclick="importProxyPool(${p.id})">导入</button>
        </div>
        <div class="table-wrap proxy-nodes-wrap">
          <table class="ak-table proxy-nodes">
            <thead><tr><th>协议</th><th>地址</th><th>账号</th><th>状态</th><th>来源</th><th>过期</th><th>操作</th></tr></thead>
            <tbody>${lines || `<tr class="ak-empty"><td colspan="7" class="muted">还没有节点，先导入或提取。</td></tr>`}</tbody>
          </table>
        </div>
      </section>`;
    }).join("");
    return `
      <section class="section-panel">
        <header class="section-head"><div>
          <h2 class="section-title">抓取出口</h2>
          <p class="section-meta">按平台选择直连、指定池或指定代理。组合与雪球常同出口，但不强制绑定。池空时本轮抓取失败，不会偷偷直连。</p>
        </div></header>
        <div class="cfg-fields">${routeRows}</div>
        <div class="cfg-save-row"><button type="button" class="btn-normal" id="pr-save" onclick="saveProxyRoutes()">保存出口</button></div>
      </section>
      <section class="section-panel">
        <header class="section-head"><div>
          <h2 class="section-title">新建代理池</h2>
          <p class="section-meta">静态池粘贴导入；提取池填商家提取 URL（一行一个 IP），按过期秒数刷新。</p>
        </div></header>
        <div class="cfg-fields">
          <label class="cfg-field"><span>名称</span><input id="pp-name" class="form-control" maxlength="40" placeholder="海外S5"></label>
          <label class="cfg-field"><span>类型</span>
            <select id="pp-kind" class="form-control" onchange="syncProxyPoolForm()">
              <option value="static">静态</option>
              <option value="extract">提取 URL</option>
            </select>
          </label>
          <label class="cfg-field"><span>协议</span>
            <select id="pp-protocol" class="form-control">
              <option value="http">HTTP</option>
              <option value="socks5">SOCKS5</option>
            </select>
          </label>
          <label class="cfg-field" id="pp-extract-wrap" hidden><span>提取 URL</span><input id="pp-extract-url" class="form-control" placeholder="https://api.example.com/get?key="></label>
          <label class="cfg-field" id="pp-expire-wrap" hidden><span>过期<span class="cfg-unit">秒</span></span><input id="pp-expire" type="number" class="form-control" min="0" value="300"></label>
          <label class="cfg-field" id="pp-refresh-wrap" hidden><span>刷新<span class="cfg-unit">秒</span></span><input id="pp-refresh" type="number" class="form-control" min="0" value="180"></label>
        </div>
        <div class="cfg-save-row"><button type="button" class="btn-normal" id="pp-create" onclick="createProxyPool()">创建</button></div>
      </section>
      ${poolCards || `<p class="muted">还没有代理池。先创建一个，再导入或提取。</p>`}`;
  }

  function syncProxyRouteInputs(platform) {
    const mode = $(`#pr-${platform}-mode`)?.value;
    const poolWrap = $(`#pr-${platform}-pool-wrap`);
    const proxyWrap = $(`#pr-${platform}-proxy-wrap`);
    if (poolWrap) poolWrap.hidden = mode !== "pool";
    if (proxyWrap) proxyWrap.hidden = mode !== "proxy";
  }

  function syncProxyPoolForm() {
    const extract = $("#pp-kind")?.value === "extract";
    ["pp-extract-wrap", "pp-expire-wrap", "pp-refresh-wrap"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.hidden = !extract;
    });
  }

  async function saveProxyRoutes() {
    const body = {};
    for (const p of ["xueqiu", "combination", "weibo", "twitter"]) {
      const mode = $(`#pr-${p}-mode`).value;
      body[p] = { mode };
      if (mode === "pool") {
        const poolId = $(`#pr-${p}-pool`).value;
        if (!poolId) {
          flash("请先创建代理池", "error");
          return;
        }
        body[p].pool_id = Number(poolId);
      }
      if (mode === "proxy") {
        const proxyId = $(`#pr-${p}-proxy`).value;
        if (!proxyId) {
          flash("请先导入或提取代理", "error");
          return;
        }
        body[p].proxy_id = Number(proxyId);
      }
    }
    const btn = $("#pr-save");
    if (proxyBusy(btn, true)) return;
    try {
      await api("/api/admin/proxy-routes", { method: "PUT", body: JSON.stringify(body) });
      flash("抓取出口已保存");
      loadProxyAdmin();
    } catch (err) {
      flash(err.message || "保存失败", "error");
    } finally {
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }

  async function createProxyPool() {
    const name = $("#pp-name").value.trim();
    if (!name) {
      flash("请填写代理池名称", "error");
      return;
    }
    const kind = $("#pp-kind").value;
    if (kind === "extract" && !$("#pp-extract-url").value.trim()) {
      flash("提取池需要填写提取 URL", "error");
      return;
    }
    const btn = $("#pp-create");
    if (proxyBusy(btn, true)) return;
    try {
      await api("/api/admin/proxy-pools", {
        method: "POST",
        body: JSON.stringify({
          name,
          kind,
          protocol: $("#pp-protocol").value,
          extract_url: $("#pp-extract-url").value,
          expire_seconds: Number($("#pp-expire").value || 0),
          refresh_interval_seconds: Number($("#pp-refresh").value || 0),
        }),
      });
      flash("代理池已创建");
      loadProxyAdmin();
    } catch (err) {
      flash(err.message || "创建失败", "error");
    } finally {
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }

  async function importProxyPool(poolId) {
    const text = $(`#pp-import-${poolId}`)?.value || "";
    if (!text.trim()) {
      flash("请先粘贴要导入的代理", "error");
      return;
    }
    const btn = document.querySelector(`[data-proxy-import="${poolId}"]`);
    if (proxyBusy(btn, true)) return;
    try {
      const result = await api(`/api/admin/proxy-pools/${poolId}/import`, {
        method: "POST",
        body: JSON.stringify({ text }),
      });
      const ta = $(`#pp-import-${poolId}`);
      if (ta) ta.value = "";
      flash(`导入 ${result.imported} 条`);
      loadProxyAdmin();
    } catch (err) {
      flash(err.message || "导入失败", "error");
    } finally {
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }

  async function extractProxyPool(poolId) {
    const btn = document.querySelector(`[data-proxy-extract="${poolId}"]`);
    if (proxyBusy(btn, true)) return;
    try {
      const result = await api(`/api/admin/proxy-pools/${poolId}/extract`, { method: "POST" });
      flash(`提取 ${result.imported} 条`);
      loadProxyAdmin();
    } catch (err) {
      flash(err.message || "提取失败", "error");
    } finally {
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }

  async function deleteProxyPool(poolId) {
    if (!(await showConfirm("删除这个代理池及其节点？"))) return;
    try {
      await api(`/api/admin/proxy-pools/${poolId}`, { method: "DELETE" });
      flash("已删除");
      loadProxyAdmin();
    } catch (err) {
      flash(err.message || "删除失败", "error");
    }
  }

  async function deleteProxyNode(proxyId) {
    if (!(await showConfirm("删除后需要重新导入。确定删除这个节点？"))) return;
    try {
      await api(`/api/admin/proxies/${proxyId}`, { method: "DELETE" });
      flash("已删除");
      loadProxyAdmin();
    } catch (err) {
      flash(err.message || "删除失败", "error");
    }
  }

  async function testProxyNode(proxyId) {
    const btn = document.querySelector(`[data-proxy-test="${proxyId}"]`);
    if (proxyBusy(btn, true)) return;
    try {
      const result = await api(`/api/admin/proxies/${proxyId}/test`, { method: "POST" });
      flash(result.ok ? "测试成功" : (result.error || `测试失败 ${result.status_code || ""}`), result.ok ? "success" : "error");
      await loadProxyAdmin();
    } catch (err) {
      flash(err.message || "测试失败", "error");
      if (btn && document.body.contains(btn)) btn.disabled = false;
    }
  }
  function backupStatusHtml(s) {
    const parts = [];
    if (s.last_ok_at) {
      parts.push(`上次<span class="status-ok">成功</span> ${escapeHtml(s.last_ok_at)}`);
    }
    if (s.last_error) {
      parts.push(`上次<span class="status-fail">失败</span> ${escapeHtml(s.last_error)}`);
    }
    if (s.last_remote_name) parts.push(`远端 ${escapeHtml(s.last_remote_name)}`);
    if (s.next_run_at) parts.push(`下次 ${escapeHtml(s.next_run_at)}`);
    if (!parts.length) {
      return `<p class="section-meta backup-status" id="backup-status">尚未执行过定时备份</p>`;
    }
    return `<p class="section-meta backup-status" id="backup-status">${parts.join(" · ")}</p>`;
  }

  function backupWebDAVBody() {
    const body = {
      url: $("#bk-url").value.trim(),
      username: $("#bk-user").value.trim(),
      path: $("#bk-path").value.trim() || "/vpush-backups",
      hour: Number($("#bk-hour").value),
      keep: Number($("#bk-keep").value),
    };
    const password = $("#bk-pass").value;
    if (password) body.password = password;
    return body;
  }

  async function loadDatabase() {
    let root = $("#db-workspace");
    if (!root) {
      $("#admin-body").innerHTML = '<div id="db-workspace" class="backup-stack"></div>';
      root = $("#db-workspace");
    }
    root.innerHTML = '<p class="section-meta">正在统计数据库占用…</p>';
    const base = "/api/admin/database";
    const read = path => api(base + path, { signal: AbortSignal.timeout(180000) });
    const marker = root.firstChild;
    const data = await read("");
    if (!marker.isConnected) return;
    const bytes = n => n == null ? "—" : n < 1024 ? n + " B" : n < 1048576 ?
      (n / 1024).toFixed(1) + " KiB" : (n / 1048576).toFixed(2) + " MiB";
    const table = (heads, rows) => `<div class="table-wrap"><table class="ak-table">
      <thead><tr>${heads.map(h => `<th>${h}</th>`).join("")}</tr></thead>
      <tbody>${rows.map(row => `<tr>${row.map(v => `<td>${escapeHtml(String(v ?? "—"))}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
    const names = { posts:"大V消息", news_articles:"新闻文章", ai_analysis_logs:"AI 分析日志",
      push_logs:"推送日志", error_logs:"错误日志", source_events:"采集事件", admin_logs:"操作日志" };
    const logs = Object.keys(names).slice(2);
    const today = new Date(Date.now()+8*3600000).toISOString().slice(0,10);
    root.innerHTML = `
      <section class="section-panel backup-page">
        <header class="section-head"><div><h2 class="section-title">数据库占用 · ${bytes(data.logical)}</h2>
        <p class="section-meta">库内可复用 ${bytes(data.free)} · ${Object.entries(data.files).map(([k,v]) => escapeHtml(k)+" "+bytes(v)).join(" · ")}</p></div>
        <button class="btn-ghost" id="db-refresh">刷新</button></header>
        <details><summary>查看各表与索引（${data.tables.length}）</summary>
        ${table(["数据表","行数","合计","数据","索引"],data.tables.map(([key,n,...sizes])=>[names[key] || key,n,...sizes.map(bytes)]))}
        <p class="section-meta">— 表示当前 SQLite 环境无法单独统计该项。</p></details>
        <div class="toolbar backup-actions"><button class="btn-ghost" id="db-dist">分析每月数据量与大V排行</button>
        <span class="section-meta">需扫描全库，建议低峰运行</span></div><div id="db-analysis"></div>
      </section>
      <section class="section-panel backup-page">
        <h2 class="section-title">导出消息</h2>
        <p class="section-meta">按北京时间发布日期筛选，包含首尾两天。留空不限范围，含私有和隐藏消息。</p>
        <div class="db-fields">
          <label class="form-label">开始日期<input class="form-control" type="date" id="db-start"></label>
          <label class="form-label">结束日期<input class="form-control" type="date" id="db-end"></label>
          <label class="form-label">大V（可多选，默认全部）<select class="form-control" multiple size="4" id="db-kols">
          ${data.kols.map(([id,name,platform])=>`<option value="${id}">${escapeHtml(name)} · ${escapeHtml(platform)} #${id}</option>`).join("")}</select></label>
        </div>
        <button id="db-export" class="btn-normal">下载 JSONL 压缩包</button>
      </section>
      <section class="section-panel backup-page">
        <h2 class="section-title">清理历史日志</h2>
        <p class="section-meta">执行前自动创建并校验本机备份。删除后空间可复用，文件大小通常不变。</p>
        <div class="db-fields">
          <label class="form-label">清理内容<select id="db-table" class="form-control">
            <option value="prompts">仅清空 AI 提示词（保留记录）</option>
            ${logs.map(k=>`<option value="${k}">删除${names[k]}</option>`).join("")}</select></label>
          <label class="form-label">清理此日期之前（北京时间）<input class="form-control" type="date" id="db-before" max="${today}"></label>
        </div>
        <div class="toolbar backup-actions"><button id="db-preview" class="btn-ghost">预览清理</button>
        <button id="db-apply" class="btn-ghost danger" disabled>备份并清理</button></div>
        <p id="db-result" role="status" class="section-meta"></p>
      </section>`;
    const el = key => root.querySelector("#db-"+key);
    const bind = (key, task) => {
      const button = el(key);
      button.onclick = async () => {
        const label = button.textContent;
        button.disabled = true;
        button.textContent = "处理中…";
        try { await task(); } catch (err) { flash(err.message,"error"); }
        finally { button.textContent = label; button.disabled = key === "apply" && !plan; }
      };
    };
    let plan = null;
    bind("refresh",loadDatabase);
    bind("dist",async () => {
      const panel = el("analysis");
      const stats = await read("/distribution");
      panel.innerHTML = `<p class="section-meta">按入库月统计现存内容字节，不含索引和页开销。</p>` +
        table(["月份","类型","记录数","内容大小"],stats.months.map(([m,t,n,b])=>[m,names[t]||t,n,bytes(b)])) +
        table(["消息占用前 20 名","ID","消息数","内容大小"],stats.authors.map(([id,n,b,name])=>[name,id,n,bytes(b)]));
    });
    bind("export",async () => {
      const start = el("start").value || null, end = el("end").value || null;
      const kol_id = [...el("kols").selectedOptions].map(o=>Number(o.value));
      if (start && end && start>end) throw Error("开始日期不能晚于结束日期");
      if (!start && !end && !kol_id.length && !(await showConfirm("将下载所有大V的全部消息，包含私有和隐藏内容。确认继续？"))) return;
      const filename = "posts-"+today+".jsonl.gz";
      let handle;
      if (window.showSaveFilePicker) {
        try { handle = await window.showSaveFilePicker({suggestedName:filename}); }
        catch (err) { if (err.name === "AbortError") return; throw err; }
      }
      const resp = await fetch(base+"/export",{method:"POST",headers:{"Content-Type":"application/json",Authorization:"Bearer "+state.token},body:JSON.stringify({start,end,kol_id})});
      if (!resp.ok) throw Error("导出失败，请检查登录状态和服务器空间");
      if (handle && resp.body) {
        await resp.body.pipeTo(await handle.createWritable());
        flash("导出完成");
        return;
      }
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await resp.blob());
      a.download = filename;
      a.click();
      setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    });
    const result = el("result"), apply = el("apply"), field = el("table"), before = el("before");
    const reset = () => { plan = null; apply.disabled = true; result.textContent = ""; };
    field.oninput = before.oninput = reset;
    const selection = () => ({table:field.value==="prompts"?"ai_analysis_logs":field.value,
      prompts_only:field.value==="prompts",before:before.value});
    const cleanup = body => api(base+"/cleanup",{method:"POST",body:JSON.stringify(body)});
    bind("preview",async () => {
      reset();
      if (!before.value || before.value>today) throw Error("请选择不晚于今天的日期");
      const body = selection();
      const expected = await cleanup(body);
      if (JSON.stringify(selection()) !== JSON.stringify(body)) return;
      result.textContent = `匹配 ${expected.count} 条，内容约 ${bytes(expected.size)}`;
      if (expected.count) { plan = {...body,expected}; apply.disabled = false; }
    });
    bind("apply",async () => {
      const current = plan;
      if (!current || !(await showConfirm(`${field.selectedOptions[0].textContent}，范围为 ${current.before} 之前的 ${current.expected.count} 条记录。确认执行？`,{danger:true})) || plan!==current) return;
      reset();
      let done;
      try {
        done = await cleanup({...current,apply:true});
      } catch (err) {
        result.textContent = err.message + "。请刷新占用并重新预览，核对剩余记录。";
        throw err;
      }
      result.textContent = `已备份并处理 ${done.changed} 条。可刷新查看最新占用。`;
    });
  }

  async function loadAdminBackup() {
    const s = await api("/api/admin/backup");
    if (!routeStillActive(currentAdminSeq())) return;
    $("#admin-body").innerHTML = `
      <section class="section-panel backup-page">
        <header class="section-head">
          <div>
            <h2 class="section-title">本机备份</h2>
            <p class="section-meta">下载当前数据库，不经过 WebDAV。</p>
          </div>
        </header>
        <div class="toolbar backup-actions">
          <button class="btn-ghost" onclick="backupDownload()">下载当前数据库</button>
        </div>
      </section>
      <section class="section-panel backup-page">
        <header class="section-head">
          <div>
            <h2 class="section-title">WebDAV 定时</h2>
            <p class="section-meta">填好后由调度每天自动上传；密码只写不回显。</p>
          </div>
        </header>
        <label class="form-label">地址
          <input id="bk-url" class="form-control" type="url" autocomplete="off" placeholder="https://example.com/webdav" value="${escapeHtml(s.url || "")}">
        </label>
        <label class="form-label">用户名
          <input id="bk-user" class="form-control" autocomplete="off" value="${escapeHtml(s.username || "")}">
        </label>
        <label class="form-label">密码
          <input id="bk-pass" class="form-control" type="password" autocomplete="new-password" placeholder="${s.password_set ? "已设置" : "WebDAV 密码"}">
        </label>
        <div class="backup-grid">
          <label class="form-label backup-path">远端目录
            <input id="bk-path" class="form-control" autocomplete="off" placeholder="/vpush-backups" value="${escapeHtml(s.path || "/vpush-backups")}">
          </label>
          <label class="form-label backup-num">每天几点
            <input id="bk-hour" class="form-control" type="number" min="0" max="23" value="${s.hour ?? 3}">
          </label>
          <label class="form-label backup-num">保留份数
            <input id="bk-keep" class="form-control" type="number" min="1" max="90" value="${s.keep ?? 14}">
          </label>
        </div>
        ${backupStatusHtml(s)}
        <div class="cfg-save-row backup-actions">
          <button class="btn-normal" onclick="saveBackupWebDAV()">保存</button>
          <button class="btn-ghost" onclick="testBackupWebDAV()">测试连接</button>
        </div>
      </section>
      <section class="section-panel backup-page">
        <header class="section-head">
          <div>
            <h2 class="section-title">恢复</h2>
            <p class="section-meta">会覆盖当前账号、订阅和帖子。恢复失败时现库不变。</p>
          </div>
        </header>
        <div class="backup-stack">
          <div class="toolbar backup-actions">
            <button id="bk-restore-webdav" class="btn-ghost danger" onclick="backupRestoreWebDAV()">从 WebDAV 恢复最新一份</button>
          </div>
          <label class="form-label">本地 .db 文件
            <input id="bk-file" class="backup-file-input" type="file" accept=".db">
          </label>
          <div class="toolbar backup-actions">
            <button id="bk-restore-upload" class="btn-ghost danger" onclick="backupRestoreUpload()">用本地备份恢复</button>
          </div>
        </div>
      </section>`;
  }

  async function saveBackupWebDAV() {
    try {
      await api("/api/admin/backup/webdav", {
        method: "PUT",
        body: JSON.stringify(backupWebDAVBody()),
      });
      flash("WebDAV 配置已保存");
      $("#bk-pass").value = "";
      await loadAdminBackup();
    } catch (err) {
      flash(err.message, "error");
    }
  }

  async function testBackupWebDAV() {
    try {
      await api("/api/admin/backup/webdav/test", {
        method: "POST",
        body: JSON.stringify(backupWebDAVBody()),
      });
      flash("WebDAV 连接正常");
    } catch (err) {
      flash(err.message, "error");
    }
  }

  async function backupDownload() {
    const resp = await fetch("/api/admin/backup/download", {
      headers: { Authorization: `Bearer ${state.token}` },
    });
    if (resp.status === 401) {
      logout();
      return;
    }
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      flash(typeof data.detail === "string" ? data.detail : "下载失败", "error");
      return;
    }
    const blob = await resp.blob();
    const match = /filename="?([^";]+)"?/.exec(resp.headers.get("content-disposition") || "");
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = match ? match[1] : "dav-backup.db";
    a.click();
    URL.revokeObjectURL(a.href);
  }

  async function backupRestoreWebDAV() {
    if (!(await showConfirm("确认用备份覆盖当前数据库？当前账号、订阅和帖子都会被替换。"))) return;
    const btn = $("#bk-restore-webdav");
    if (btn) btn.disabled = true;
    try {
      await api("/api/admin/backup/restore/webdav", { method: "POST" });
      flash("已从 WebDAV 恢复");
      await loadAdminBackup();
    } catch (err) {
      flash(err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function backupRestoreUpload() {
    if (!(await showConfirm("确认用备份覆盖当前数据库？当前账号、订阅和帖子都会被替换。"))) return;
    const input = $("#bk-file");
    if (!input?.files?.[0]) {
      flash("请选择 .db 备份文件", "error");
      return;
    }
    const btn = $("#bk-restore-upload");
    if (btn) btn.disabled = true;
    try {
      const fd = new FormData();
      fd.append("file", input.files[0]);
      const resp = await fetch("/api/admin/backup/restore/upload", {
        method: "POST",
        headers: { Authorization: `Bearer ${state.token}` },
        body: fd,
      });
      if (resp.status === 401) {
        logout();
        return;
      }
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) {
        flash(typeof data.detail === "string" ? data.detail : "恢复失败", "error");
        return;
      }
      flash("已从本地备份恢复");
      await loadAdminBackup();
    } catch (err) {
      flash(err.message, "error");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  return {
    loadStorageHealth,
    refreshImaStorage,
    loadProxyAdmin,
    syncProxyRouteInputs,
    syncProxyPoolForm,
    saveProxyRoutes,
    createProxyPool,
    importProxyPool,
    extractProxyPool,
    deleteProxyPool,
    deleteProxyNode,
    testProxyNode,
    loadDatabase,
    loadAdminBackup,
    saveBackupWebDAV,
    testBackupWebDAV,
    backupDownload,
    backupRestoreWebDAV,
    backupRestoreUpload,
    loadAdminImages,
    loadImageDirectHosts,
    saveImageDirectHosts,
    scanImageCleanup,
    toggleAllImageCleanup,
    runImageCleanup,
  };
}
