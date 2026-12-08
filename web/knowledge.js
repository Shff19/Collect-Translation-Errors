"use strict";

const TEKnowledge = (() => {
  const statuses = {pending:"待复核", reviewed:"已复核", deprecated:"已停用"};
  const ruleStatuses = {draft:"规则草案", active:"已启用", retired:"已停用"};
  const defaultTypes = {reported:"来源报告的实例", reconstructed:"教学重构", statistical:"研究统计结论", pattern:"语言错误模式", source_note:"正文研究线索"};
  const state = {tab:"items", filters:{}, page:1, ruleFilters:{}, rulePage:1, taxonomyQuery:"", dashboard:null, preview:null, filtersDirty:false, exporting:false};
  const snapshots = {dashboard:null, rules:null};
  let cacheEpoch = 0, viewSerial = 0, detailSerial = 0, detailController = null;
  const {escape, safeUrl} = typeof TECommon !== "undefined" ? TECommon : require("./common.js");
  const short = (value, n=110) => String(value ?? "").length > n ? String(value).slice(0,n) + "…" : String(value ?? "");
  const stamp = value => value ? new Date(value).toLocaleString("zh-CN", {hour12:false}) : "—";
  const types = () => ({...defaultTypes, ...(state.dashboard?.entry_type_labels || {})});
  const badge = (value, labels) => `<span class="badge ${escape(value || "")}">${escape(labels[value] || value || "未知")}</span>`;
  const options = (mapping, selected="", empty="不限") => `${empty === null ? "" : `<option value="">${escape(empty)}</option>`}${Object.entries(mapping).map(([key,value]) => `<option value="${escape(key)}"${key === selected ? " selected" : ""}>${escape(value)}</option>`).join("")}`;
  const input = (name, label, value="", attrs="") => `<label>${escape(label)}<input name="${escape(name)}" value="${escape(value)}" ${attrs}></label>`;
  const field = (label, value) => `<div class="evidence"><strong>${escape(label)}</strong><pre class="source-text">${escape(value || "未提供")}</pre></div>`;
  const taxonomy = () => state.dashboard?.taxonomy || [];
  const taxonomyLabel = code => { const row = taxonomy().find(item => item.code === code); return row ? `${row.code} · ${row.label || row.name || row.name_zh || ""}` : code || "未映射"; };
  const sourceLink = (url, title) => {
    const safe = safeUrl(url);
    return safe ? `<a href="${escape(safe)}" target="_blank" rel="noopener noreferrer">${escape(title || url)} ↗</a>` : escape(title || url || "无外部来源网址");
  };
  function cancelledRead() {
    const error = new Error("读取已取消。"); error.name = "AbortError"; return error;
  }
  function cancelDetails() {
    detailSerial++;
    detailController?.abort(); detailController = null;
  }
  function invalidate() {
    cacheEpoch++; viewSerial++;
    snapshots.dashboard = null; snapshots.rules = null;
    cancelDetails();
  }
  function currentRead(serial, epoch, signal) {
    if (serial !== viewSerial || epoch !== cacheEpoch || signal?.aborted) throw cancelledRead();
  }
  async function readSnapshot(key, path, api, signal, serial, epoch) {
    currentRead(serial,epoch,signal);
    if (snapshots[key] !== null) return snapshots[key];
    const data = await api(path,"GET",undefined,signal);
    currentRead(serial,epoch,signal);
    return data;
  }
  async function openDetail(path, title, formatter, ctx) {
    cancelDetails();
    const serial = detailSerial, controller = detailController = new AbortController();
    try {
      const data = await ctx.api(path,"GET",undefined,controller.signal);
      if (serial !== detailSerial || controller.signal.aborted || ctx.isKnowledgeView?.() === false) return;
      openEditor(ctx,title,formatter(data, ctx));
    } catch (error) {
      if (serial !== detailSerial || controller.signal.aborted || error.name === "AbortError") return;
      throw error;
    } finally {
      if (serial === detailSerial) detailController = null;
    }
  }
  function filterQuery(page=true) {
    const params = new URLSearchParams(Object.entries(state.filters).filter(([,value]) => value));
    if (page) params.set("page", String(state.page));
    return params.toString();
  }
  function ruleFilterQuery() {
    return new URLSearchParams(Object.entries(state.ruleFilters).filter(([,value]) => value)).toString();
  }
  function exportUrl(kind) {
    if (!["csv","jsonl"].includes(kind)) throw new Error("导出格式无效。");
    return `/api/knowledge/export.${kind}?${filterQuery(false)}`;
  }
  function ruleExportUrl(kind) {
    if (!["checklist","csv","jsonl"].includes(kind)) throw new Error("规则导出格式无效。");
    return `/api/knowledge/rules/export.${kind}?${ruleFilterQuery()}`;
  }
  function updateFilterDraft(form) {
    const fields = {"knowledge-filters":["q","entry_type","status","pair","domain","taxonomy_code"],"knowledge-rule-filters":["q","status","pair","taxonomy_code"],"knowledge-taxonomy-filters":["q"]}[form.id];
    if (!fields) return false;
    const applied = form.id === "knowledge-filters" ? state.filters : form.id === "knowledge-rule-filters" ? state.ruleFilters : {q:state.taxonomyQuery};
    const data = new FormData(form);
    state.filtersDirty = fields.some(key => String(data.get(key) || "").trim() !== (applied[key] || ""));
    return true;
  }
  function clearFilterDraft() { state.filtersDirty = false; }
  function filterScope(filters=state.filters) {
    const names = {q:"搜索",entry_type:"记录性质",status:"复核状态",pair:"语言对",domain:"领域",taxonomy_code:"分类"};
    return Object.entries(filters).filter(([,value]) => value).map(([key,value]) => `${names[key] || key}：${key === "entry_type" ? types()[value] || value : key === "status" ? statuses[value] || ruleStatuses[value] || value : key === "taxonomy_code" ? taxonomyLabel(value) : value}`).join("；") || "不限条件";
  }
  function filterNote(filters) {
    return `<div class="applied-scope knowledge-scope"><strong>已应用范围：</strong>${escape(filterScope(filters))}<p id="knowledge-filter-draft" role="status"${state.filtersDirty ? "" : " hidden"}>筛选条件尚未应用，请先点击“筛选”；导出使用已应用范围的全部页。</p></div>`;
  }
  function openEditor(ctx, title, html) {
    if (ctx.openEditor) return ctx.openEditor(title, html);
    document.querySelector("#editor-title").textContent = title;
    document.querySelector("#editor-body").innerHTML = html;
    const dialog = document.querySelector("#editor");
    if (!dialog.open) dialog.showModal();
    return true;
  }
  function closeEditor(ctx) {
    if (ctx.closeEditor) ctx.closeEditor();
    else document.querySelector("#editor").close();
  }
  async function finish(ctx, message) {
    invalidate();
    closeEditor(ctx);
    ctx.notice?.(message);
    await ctx.refresh?.();
  }
  function coverageHtml(rows) {
    if (!rows.length) return '<p class="muted">尚无语言对覆盖数据。导入或采集后显示覆盖缺口。</p>';
    return `<div class="table-wrap"><table><thead><tr><th>语言对</th><th>条目 / 已复核</th><th>目标 / 缺口</th><th>模式家族</th><th>补充采集</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(row.pair)}</td><td>${escape(row.total ?? 0)} / ${escape(row.reviewed ?? 0)}</td><td>${escape(row.target ?? 0)} / ${escape(row.deficit ?? 0)}</td><td>${escape(row.pattern_families ?? 0)}</td><td><button data-knowledge-pair="${escape(row.pair)}">创建补充计划</button></td></tr>`).join("")}</tbody></table></div>`;
  }
  function sourceHealthHtml(rows) {
    if (!rows.length) return '<p class="muted">尚无来源访问记录。运行采集计划后显示成功、失败和跨任务退避。</p>';
    return `<div class="table-wrap"><table><thead><tr><th>来源域名</th><th>成功 / 失败</th><th>连续失败</th><th>最近错误</th><th>可再尝试时间</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(row.host || "未知")}</td><td>${escape(row.successes ?? 0)} / ${escape(row.failures ?? 0)}</td><td>${escape(row.consecutive_failures ?? row.consecutive ?? 0)}</td><td>${escape(row.last_error || "—")}</td><td>${escape(stamp(row.next_attempt))}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function cyclesHtml(rows) {
    if (!rows.length) return '<p class="muted">尚未运行整理。</p>';
    return `<div class="table-wrap"><table><thead><tr><th>时间</th><th>方式</th><th>知识条目</th><th>规则 / 更新</th><th>待映射</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(stamp(row.created))}</td><td>${row.automatic ? "定时整理" : "采集后 / 手动整理"}</td><td>${escape(row.total ?? 0)}</td><td>${escape(row.rules ?? 0)} / ${escape(row.changed_rules ?? 0)}</td><td>${escape(row.unmapped ?? 0)}</td></tr>`).join("")}</tbody></table></div>`;
  }
  function overviewHtml(data) {
    const settings = data.settings || {};
    const cycles = data.cycles || [];
    return `<section class="panel"><div class="panel-head"><h3>覆盖与持续整理</h3><div class="actions"><button data-knowledge-action="organize">立即整理</button><button data-knowledge-action="settings">整理设置</button></div></div><div class="panel-body"><p>${settings.enabled ? "本地定时整理已开启" : "本地定时整理未开启"} · 每 ${escape(settings.interval_minutes || 60)} 分钟 · 每语言对目标 ${escape(settings.pair_target || 0)} 条</p><p class="form-note">整理更新分类、覆盖统计和规则草案；开启本地整理也启用跨任务来源退避，连续失败的来源暂停至可再尝试时间。采集由独立计划控制。新增补充计划保存为手动计划，开启定时后才持续联网。${cycles[0] ? ` 最近整理：${escape(stamp(cycles[0].finished || cycles[0].created))}` : ""}</p>${coverageHtml(data.coverage || [])}<div class="actions section-gap"><button data-knowledge-action="source-plan-rules">从参考来源创建免模型计划</button><button data-knowledge-action="source-plan-llm">从参考来源创建 API 辅助计划</button></div><p class="form-note">使用参考库中的公开网址创建关闭定时的手动计划，页面可读性和 robots 限制仍需在运行时验证。</p><details class="section-gap"><summary>来源访问与自动退避</summary>${sourceHealthHtml(data.source_health || [])}</details><details class="section-gap"><summary>最近整理记录</summary>${cyclesHtml(cycles)}</details></div></section>`;
  }
  function filtersHtml() {
    const f = state.filters;
    const pairs = Object.fromEntries((state.dashboard?.coverage || []).map(row => [row.pair,row.pair]));
    const codes = Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)]));
    return `<form id="knowledge-filters" class="knowledge-filter-grid">${input("q","搜索条目、解释与预防",f.q,"type=\"search\"")}<label>记录性质<select name="entry_type">${options(types(),f.entry_type)}</select></label><label>复核状态<select name="status">${options(statuses,f.status)}</select></label><label>语言对<select name="pair">${options(pairs,f.pair)}</select></label>${input("domain","领域",f.domain)}<label>分类<select name="taxonomy_code">${options(codes,f.taxonomy_code)}</select></label><button class="primary" type="submit">筛选</button><button type="button" data-knowledge-action="reset">重置</button></form>${filterNote(state.filters)}`;
  }
  function itemsHtml(data) {
    const items = data.items || [];
    const total = data.total ?? items.length;
    const pageSize = data.page_size || 40;
    return `${filtersHtml()}<div class="actions"><button data-knowledge-action="import">导入研究工作簿</button><button data-knowledge-export="csv"${total ? "" : " disabled"}>导出当前范围 CSV</button><button data-knowledge-export="jsonl"${total ? "" : " disabled"}>导出当前范围 JSONL</button><span class="muted">${escape(total)} 条 · 导出包含全部页</span></div><section class="panel">${items.length ? `<div class="table-wrap"><table><thead><tr><th>性质 / 状态</th><th>语言对 / 领域</th><th>原文与错误译文</th><th>分类与说明</th><th>复核</th></tr></thead><tbody>${items.map(item => `<tr><td>${badge(item.entry_type,types())}<br>${badge(item.status,statuses)}${item.require_second_review ? '<div class="cell-meta">需要双人复核</div>' : ""}${item.conflicting_sources ? '<div class="danger">合并来源存在差异</div>' : ""}</td><td>${escape(item.pair || `${item.source_lang || "未知"}>${item.target_lang || "未知"}`)}<div class="cell-meta">${escape(item.domain || "未分类")}</div></td><td><b>${escape(short(item.source_text || item.source_title || "待补充句对"))}</b><div>${escape(short(item.translated_text || (item.entry_type === "source_note" ? item.explanation : "")))}</div></td><td>${escape(taxonomyLabel(item.taxonomy_code))}<div class="cell-meta">${escape(short(item.explanation))}</div>${item.unmapped ? '<span class="badge">待映射</span>' : ""}</td><td><button data-knowledge-item="${escape(item.id)}">查看与复核</button></td></tr>`).join("")}</tbody></table></div>` : '<div class="empty"><h3>当前范围没有条目</h3><p>导入研究工作簿，或从已有案例整理研究知识。</p></div>'}<div class="pagination"><span>第 ${escape(state.page)} 页 / 共 ${escape(Math.max(1,Math.ceil(total / pageSize)))} 页 · ${escape(total)} 条</span><button data-knowledge-page="-1"${state.page <= 1 ? " disabled" : ""}>上一页</button><button data-knowledge-page="1"${state.page * pageSize >= total ? " disabled" : ""}>下一页</button></div></section>`;
  }
  function rulesHtml(data) {
    const rows = Array.isArray(data) ? data : data.items || data.rules || [];
    const f = state.ruleFilters;
    const needle = String(f.q || "").toLocaleLowerCase();
    const filtered = rows.filter(rule => (!f.status || rule.status === f.status) && (!f.pair || rule.scope?.pair === f.pair) && (!f.taxonomy_code || rule.taxonomy_code === f.taxonomy_code) && (!needle || [rule.label,rule.check,rule.limitations,rule.taxonomy_code,rule.scope?.pair,rule.scope?.domain].some(value => String(value || "").toLocaleLowerCase().includes(needle))));
    const pageSize = 50, total = filtered.length;
    state.rulePage = Math.min(Math.max(1,state.rulePage),Math.max(1,Math.ceil(total / pageSize)));
    const visible = filtered.slice((state.rulePage - 1) * pageSize,state.rulePage * pageSize);
    const pairs = Object.fromEntries([...new Set(rows.map(rule => rule.scope?.pair).filter(Boolean))].sort().map(pair => [pair,pair]));
    const codes = Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)]));
    return `<div class="help-box">规则按语言对、领域和错误分类整理；草案只作人工检查建议，启用需要已复核支持条目。每页显示 50 条规则。导出的核查清单保持人工清单用途，不自动判错或改写译文。</div><form id="knowledge-rule-filters" class="knowledge-filter-grid">${input("q","搜索分类、领域与检查建议",f.q,'type="search"')}<label>状态<select name="status">${options(ruleStatuses,f.status)}</select></label><label>语言对<select name="pair">${options(pairs,f.pair)}</select></label><label>分类<select name="taxonomy_code">${options(codes,f.taxonomy_code)}</select></label><button type="submit" class="primary">筛选</button><button type="button" data-knowledge-action="reset-rules">重置</button></form>${filterNote(state.ruleFilters)}<div class="actions"><button type="button" data-knowledge-rule-export="checklist"${total ? "" : " disabled"}>导出人工核查清单 JSON</button><button type="button" data-knowledge-rule-export="csv"${total ? "" : " disabled"}>导出规则 CSV</button><button type="button" data-knowledge-rule-export="jsonl"${total ? "" : " disabled"}>导出规则 JSONL</button><span class="muted">筛选后 ${escape(total)} 条 · 兼容 QATrans 人工清单契约</span></div><section class="panel section-gap">${visible.length ? `<div class="table-wrap"><table><thead><tr><th>状态 / 分类</th><th>语言对 / 领域</th><th>检查建议</th><th>支持 / 已复核</th><th>记录性质</th><th>复核</th></tr></thead><tbody>${visible.map(rule => `<tr><td>${badge(rule.status,ruleStatuses)}<div>${escape(rule.label || taxonomyLabel(rule.taxonomy_code))}</div><div class="cell-meta">${escape(rule.taxonomy_code || "")}</div></td><td>${escape(rule.scope?.pair || "不限语言对")}<div class="cell-meta">${escape(rule.scope?.domain || "不限领域")}</div></td><td>${escape(short(rule.check,200))}</td><td>${escape(rule.support_total ?? 0)} / ${escape(rule.support_reviewed ?? 0)}</td><td>来源报告 ${escape(rule.reported_total ?? 0)}<div class="cell-meta">教学重构 / 模式 ${escape(rule.reconstructed_total ?? 0)}</div></td><td><button data-knowledge-rule="${escape(rule.id)}">查看与复核</button></td></tr>`).join("")}</tbody></table></div>` : '<div class="empty"><h3>当前范围没有规则</h3><p>调整筛选，或在“覆盖与整理”运行本地整理。</p></div>'}<div class="pagination"><span>第 ${escape(state.rulePage)} / ${escape(Math.max(1,Math.ceil(total / pageSize)))} 页 · 筛选后 ${escape(total)} 条 / 全部 ${escape(rows.length)} 条</span><button data-knowledge-rule-page="-1"${state.rulePage <= 1 ? " disabled" : ""}>上一页</button><button data-knowledge-rule-page="1"${state.rulePage * pageSize >= total ? " disabled" : ""}>下一页</button></div></section>`;
  }
  function taxonomyHtml() {
    const needle = state.taxonomyQuery.toLocaleLowerCase();
    const rows = taxonomy().filter(row => !needle || [row.code,row.dimension,row.label,row.definition,row.check,row.limitations].some(value => String(value || "").toLocaleLowerCase().includes(needle)));
    return `<div class="help-box">本地分类按七维结构整理参考库标签；原分类与映射依据继续保留。检查建议和适用边界须按项目复核，不自动判错、调整严重度或计算标准扣分。</div><form id="knowledge-taxonomy-filters" class="toolbar">${input("q","搜索分类代码、定义与边界",state.taxonomyQuery,'type="search"')}<button type="submit" class="primary">筛选</button><button type="button" data-knowledge-action="reset-taxonomy">重置</button><span class="muted">${escape(rows.length)} / ${escape(taxonomy().length)} 个分类</span></form>${filterNote({q:state.taxonomyQuery})}<section class="panel"><div class="table-wrap"><table><thead><tr><th>维度</th><th>分类 / 代码</th><th>定义</th><th>检查建议</th><th>适用边界</th></tr></thead><tbody>${rows.map(row => `<tr><td>${escape(row.dimension || "")}</td><td><b>${escape(row.label || row.name || "")}</b><div class="cell-meta">${escape(row.code)}</div></td><td>${escape(row.definition || "")}</td><td>${escape(row.check || "")}</td><td>${escape(row.limitations || "")}</td></tr>`).join("")}</tbody></table></div>${rows.length ? "" : '<div class="empty">没有符合当前关键词的分类。</div>'}</section>`;
  }
  function headlineHtml(data) {
    const labels = {total:"知识条目",pending:"待复核",reviewed:"已复核",rules:"规则草案与规则",active_rules:"已启用规则"};
    return `<div class="stats">${Object.entries(labels).map(([key,label]) => `<div class="stat"><span>${escape(label)}</span><strong>${escape(data.counts?.[key] ?? 0)}</strong></div>`).join("")}</div><p class="form-note">来源报告、教学重构、研究统计、语言模式与正文线索分别标记。重建示例不代表模型实际输出；研究知识不会自动进入原有训练导出。</p>`;
  }
  function render(data, tab=state.tab) {
    state.dashboard = data.dashboard || data;
    const tabs = {items:"知识条目",rules:"分类与规则",overview:"覆盖与整理",taxonomy:"分类体系"};
    const content = tab === "overview" ? overviewHtml(state.dashboard) : tab === "taxonomy" ? taxonomyHtml() : tab === "rules" ? rulesHtml(data.rules || state.dashboard.rules || []) : itemsHtml(data.items || {items:[]});
    return `${headlineHtml(state.dashboard)}<div class="actions section-gap">${Object.entries(tabs).map(([key,label]) => `<button data-knowledge-tab="${key}"${tab === key ? ' class="primary"' : ""}>${label}</button>`).join("")}</div>${content}`;
  }
  async function renderView(api, signal) {
    cancelDetails();
    const serial = ++viewSerial, epoch = cacheEpoch, tab = state.tab;
    const calls = [readSnapshot("dashboard","/api/knowledge/dashboard",api,signal,serial,epoch)];
    if (tab === "items") calls.push(api(`/api/knowledge/items?${filterQuery()}`,"GET",undefined,signal));
    else if (tab === "rules") calls.push(readSnapshot("rules","/api/knowledge/rules",api,signal,serial,epoch));
    const [dashboard,initial] = await Promise.all(calls);
    currentRead(serial,epoch,signal);
    let data = initial;
    if (tab === "items") {
      const lastPage = Math.max(1,Math.ceil(data.total / (data.page_size || 30)));
      if (state.page > lastPage) {
        state.page = lastPage;
        data = await api(`/api/knowledge/items?${filterQuery()}`,"GET",undefined,signal);
        currentRead(serial,epoch,signal);
      }
    }
    const html = render({dashboard, ...(tab === "items" || tab === "rules" ? {[tab]:data} : {})},tab);
    snapshots.dashboard = dashboard;
    if (tab === "rules") snapshots.rules = data;
    return html;
  }
  function reviewFields(status, reviewer, note, labels=statuses, disableActive=false) {
    return `<div class="form-grid"><label>复核状态<select name="status">${Object.entries(labels).map(([key,label]) => `<option value="${escape(key)}"${key === status ? " selected" : ""}${key === "active" && disableActive ? " disabled" : ""}>${escape(label)}</option>`).join("")}</select></label>${input("reviewer","复核人",reviewer)}<div class="full"><label>复核说明<textarea name="review_note" rows="3">${escape(note || "")}</textarea></label></div></div>`;
  }
  function sourceHtml(source, item) {
    const type = source.entry_type || item.entry_type;
    const hasVariant = ["source_text","translated_text","corrected_text","explanation"].some(key => Object.hasOwn(source,key));
    return `<div class="evidence"><div>${sourceLink(source.source_url,source.source_title)}</div><div class="cell-meta">${escape(source.file || "")} · ${escape(source.sheet || "")} · 行 ${escape(source.row ?? "—")} · 原 ID ${escape(source.external_id || "未提供")}</div><p>记录性质：${escape(types()[type] || type)} · 引用类型：${escape(source.citation_kind || "未知")} · 来源状态：${escape(source.source_status || "未核对")}</p><p>来源所述模型：${escape(source.model_reported || "未披露")} · 记录日期：${escape(source.record_date || "未知")}</p>${hasVariant ? `<details${item.conflicting_sources ? " open" : ""}><summary>此来源的原始句对与说明</summary>${field("此来源原文",source.source_text)}${field("此来源错译 / 易错译法",source.translated_text)}${field("此来源参考译法",source.corrected_text)}${field("此来源说明",source.explanation)}<p>此来源原分类：${escape([source.error_l1,source.error_l2].filter(Boolean).join(" / ") || "未提供")} · ${escape(source.domain || "未分类")}</p></details>` : ""}</div>`;
  }
  function itemDetail(data, ctx) {
    const item = data.item || data;
    const sources = item.sources || [];
    const reviews = data.reviews || item.reviews || [];
    const reviewer = item.reviewer || ctx?.defaultReviewer?.() || "";
    const nature = item.entry_type === "source_note" ? "这是正文研究线索，尚未提取完整原文与错译句对；正文摘录不构成已确认案例。分类或复核不会将其变成实际实例；可查看缓存全文并人工补录有正文证据的案例。" : item.entry_type === "reconstructed" ? "这是教学重构，不代表某模型实际出错。" : item.entry_type === "statistical" ? "这是研究统计结论，不是可核验的实际句对；占位示例不能充当模型输出或错误事件。" : item.entry_type === "pattern" ? "这是语言错误模式；示例不能直接作为公开事件证据。" : "这是来源报告的实例；核对原始报告及引用证据后再复核。";
    const conflict = item.conflicting_sources ? '<div class="help-box danger"><strong>合并来源存在差异。</strong> 当前主记录保留首份来源的记录性质与句对，不代表所有来源均认可该性质或译法。请逐份核对下方原始句对、分类和引用性质；来源差异尚未自动裁决。</div>' : "";
    const review = item.source_case_id ? `<div class="help-box">本条来自已有案例库，复核状态跟随原案例。请在原案例复核后重新整理。<div class="actions"><button type="button" data-case="${escape(item.source_case_id)}">打开原案例复核</button></div></div>` : `<form id="knowledge-review" data-id="${escape(item.id)}" data-version="${escape(item.version)}" class="section-gap"><fieldset class="form-section"><legend>人工复核</legend>${reviewFields(item.status,reviewer,item.review_note)}<label>本地分类映射<select name="taxonomy_code">${options(Object.fromEntries(taxonomy().map(row => [row.code,taxonomyLabel(row.code)])),item.taxonomy_code,"保持当前 / 尚未映射")}</select></label><label>人工预防与检查建议<textarea name="prevention" rows="4" maxlength="6000">${escape(item.prevention || "")}</textarea></label><p class="form-note">复核只确认这条研究记录；不会将教学重构变为来源报告或自动进入训练集。停用保留来源与历史。任何状态的复核均需署名和说明。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">保存复核</button></div></form>`;
    return `<div class="pill-line">${badge(item.entry_type,types())}${badge(item.status,statuses)}<span class="muted">版本 ${escape(item.version)} · ${escape(item.pair || "")}</span></div>${conflict}<div class="help-box">${escape(nature)}${item.require_second_review ? " 此条需要两位不同复核人；第一位保存后记录首审，条目仍为待复核。" : ""}</div>${item.source_article_id ? `<div class="actions"><button type="button" data-article="${escape(item.source_article_id)}">查看缓存全文与人工补录</button></div>` : ""}${field("来源标题",item.source_title)}${field("原文",item.source_text)}${field("错误译文 / 易错译法",item.translated_text)}${field("正确译文 / 参考译法",item.corrected_text)}${field(item.entry_type === "source_note" ? "正文摘录（尚未提取完整句对）" : "说明与原因",item.explanation)}${field("预防与检查方法",item.prevention)}${field("语境",item.context)}<div class="evidence"><p>来源所述模型：${escape(item.model_reported || "未披露")}</p><p>来源严重度：${escape(item.severity_original || "未提供")} · 来源频率：${escape(item.frequency || "未提供")}</p><p class="form-note">保留来源原口径；频率和严重度不自动换算为标准扣分或总体发生率。</p></div><section class="evidence"><h3>分类依据</h3><p>${escape(taxonomyLabel(item.taxonomy_code))} · ${escape(item.dimension || "")}</p><p>原分类：${escape([item.error_l1,item.error_l2].filter(Boolean).join(" / ") || "未提供")}</p><p>${escape(item.classification_basis || "待补充")}</p>${item.unmapped ? '<p class="danger">原分类尚未映射，需要人工核对。</p>' : ""}</section><h3>引用与导入来源</h3>${sources.length ? sources.map(source => sourceHtml(source,item)).join("") : '<p class="muted">尚无来源记录。</p>'}${review}${reviews.length ? `<details><summary>复核历史（${escape(reviews.length)} 次）</summary>${reviews.map(row => `<div class="evidence">${escape(row.reviewer || "未署名")} · ${escape(stamp(row.time || row.created || row.reviewed_at))}<p>${escape(row.review_note || row.note || "")}</p></div>`).join("")}</details>` : ""}`;
  }
  function ruleDetail(data, ctx) {
    const rule = data.rule || data;
    const examples = rule.examples || [];
    const reviewer = rule.reviewer || ctx?.defaultReviewer?.() || "";
    return `<div class="pill-line">${badge(rule.status,ruleStatuses)}<b>${escape(rule.label || taxonomyLabel(rule.taxonomy_code))}</b><span class="muted">版本 ${escape(rule.version)}</span></div><p>${escape(rule.scope?.pair || "不限语言对")} · ${escape(rule.scope?.domain || "不限领域")}</p>${field("检查建议",rule.check)}${field("适用边界与限制",rule.limitations)}<div class="help-box">共 ${escape(rule.support_total ?? 0)} 条支持，已复核 ${escape(rule.support_reviewed ?? 0)}；来源报告 ${escape(rule.reported_total ?? 0)}，重建示例 ${escape(rule.reconstructed_total ?? 0)}。规则命中只是复核提示，不能直接判错。</div><h3>支持条目</h3>${examples.map(item => `<div class="evidence">${badge(item.entry_type,types())}${badge(item.status,statuses)} <button type="button" data-knowledge-item="${escape(item.id)}">核对条目</button><p>${escape(item.source_text || "")}</p><p>错译：${escape(item.translated_text || "未提供")}</p><p>参考：${escape(item.corrected_text || "未提供")}</p></div>`).join("") || '<p class="muted">没有可展示的示例。</p>'}<h3>来源链接</h3>${(rule.sources || []).map(source => `<p>${sourceLink(typeof source === "string" ? source : source.url || source.source_url,typeof source === "string" ? source : source.title || source.source_title)}</p>`).join("")}<form id="knowledge-rule-review" data-id="${escape(rule.id)}" data-version="${escape(rule.version)}" data-reviewed="${escape(rule.support_reviewed ?? 0)}"><fieldset class="form-section"><legend>规则复核</legend>${reviewFields(rule.status,reviewer,rule.review_note,ruleStatuses,!rule.support_reviewed)}<p class="form-note">草案不会自动启用。启用须有已复核支持记录；停用规则保留历史。支持条目变化会将已启用规则退回草案，需重新复核。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">关闭</button><button type="submit" class="primary">保存规则状态</button></div></form>`;
  }
  function settingsHtml() {
    const s = state.dashboard?.settings || {};
    return `<form id="knowledge-settings"><fieldset class="form-section"><legend>本地持续整理</legend><label class="check"><input name="enabled" type="checkbox"${s.enabled ? " checked" : ""}>开启定时分类与规则草案整理</label><div class="form-grid">${input("interval_minutes","整理间隔（分钟）",s.interval_minutes || 60,'type="number" min="15" max="525600" required')}${input("pair_target","每语言对覆盖目标",s.pair_target || 100,'type="number" min="1" max="100000" required')}</div><p class="form-note">仅在工具运行时执行；不调用模型、不启用采集计划、不修改程序代码。开启后也根据来源访问记录启用跨任务退避，达到可再尝试时间后由后续采集计划处理。分类与规则草案会随新增记录更新，已启用规则需保留人工复核依据。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">保存设置</button></div></form>`;
  }
  function importHtml() {
    return '<form id="knowledge-import"><fieldset class="form-section"><legend>导入研究工作簿</legend><label>选择 .xlsx / UTF-8 .csv 文件<input name="workbook" type="file" accept=".xlsx,.csv" required></label><p class="form-note">先预览行数、记录性质和校验结果，再确认写入。原文件不会被修改；工作簿名、表名、行号和原 ID 保留为出处。导入条目从待复核开始。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button type="submit" class="primary">预览导入</button></div></form>';
  }
  function summaryHtml(summary) {
    const typeCounts = Object.entries(summary.entry_types || {}).map(([key,count]) => `${types()[key] || key} ${count}`).join("；");
    const pairs = Object.entries(summary.pairs || {}).map(([key,count]) => `${key} ${count}`).join("；");
    return `<section class="evidence"><h3>导入预览统计</h3><p>文件：${escape(summary.file || "未提供")}</p><p>读取行数 ${escape(summary.rows ?? 0)} · 有效条目 ${escape(summary.valid ?? summary.accepted ?? 0)} · 无效条目 ${escape(summary.invalid ?? summary.rejected ?? 0)} · 预计重复合并 ${escape(summary.duplicates ?? 0)} · 待映射 ${escape(summary.unmapped ?? 0)}</p><p>记录性质：${escape(typeCounts || "无有效条目")}</p><p>语言对：${escape(pairs || "未提供")}</p><p>读取工作表：${escape((summary.sheets || []).join("、") || "无")}</p>${summary.ignored_sheets?.length ? `<p>未导入的说明 / 汇总表：${escape(summary.ignored_sheets.join("、"))}</p>` : ""}</section>`;
  }
  function previewHtml(data) {
    const errors = data.errors || [];
    const samples = data.samples || [];
    const valid = Number(data.summary?.valid ?? data.summary?.accepted ?? samples.length);
    return `<div class="help-box">这是导入预览。确认后仅将有效条目写入本机知识库；不会改写原工作簿或旧案例库。${errors.length ? "校验失败的条目不会导入，问题见下方列表。" : ""}</div>${summaryHtml(data.summary || {})}${errors.length ? `<section class="evidence"><h3>校验问题（${escape(errors.length)}）</h3><pre class="source-text">${escape(errors.slice(0,50).map(error => typeof error === "string" ? error : `${error.sheet || ""} · 行 ${error.row ?? "—"}：${error.error || error.message || JSON.stringify(error)}`).join("\n"))}</pre></section>` : '<p>未发现导入校验问题。</p>'}<h3>样例</h3>${samples.slice(0,8).map(item => `<div class="evidence">${badge(item.entry_type,types())}<p>${escape(item.source_text || item.title || "")}</p><p>${escape(item.translated_text || "")}</p><p>${escape(item.explanation || "")}</p></div>`).join("")}<div class="form-footer"><button type="button" data-knowledge-action="import">另选文件</button><button type="button" class="primary" data-knowledge-action="commit-import" data-preview-id="${escape(data.preview_id)}"${data.can_commit === false || valid < 1 ? " disabled" : ""}>确认导入</button></div>`;
  }
  function reviewPayload(form) {
    const values = new FormData(form);
    const payload = {version:Number(form.dataset.version),status:String(values.get("status") || ""),reviewer:String(values.get("reviewer") || "").trim(),review_note:String(values.get("review_note") || "").trim()};
    const labels = form.id === "knowledge-rule-review" ? ruleStatuses : statuses;
    if (!Number.isInteger(payload.version) || payload.version < 1 || !Object.hasOwn(labels,payload.status)) throw new Error("复核状态或版本无效，请刷新后重试。");
    if (!payload.reviewer || !payload.review_note) throw new Error("保存复核前请填写复核人和复核说明。");
    if (payload.status === "active" && Number(form.dataset.reviewed) < 1) throw new Error("没有已复核支持记录，不能启用此规则。");
    if (form.id === "knowledge-review") {
      if (values.has("taxonomy_code")) payload.taxonomy_code = String(values.get("taxonomy_code") || "");
      if (values.has("prevention")) payload.prevention = String(values.get("prevention") || "");
    }
    return payload;
  }
  function readFile(file) {
    return new Promise((resolve,reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
      reader.onerror = () => reject(new Error("无法读取所选工作簿。"));
      reader.readAsDataURL(file);
    });
  }
  async function handleClick(button, ctx) {
    const d = button.dataset || {};
    if (d.knowledgeExport) {
      if (state.filtersDirty) throw new Error("知识筛选条件尚未应用，请先点击“筛选”，再导出当前范围。");
      if (state.exporting) return true;
      const url = exportUrl(d.knowledgeExport);
      state.exporting = true; button.disabled = true;
      ctx.notice?.("正在准备已应用知识筛选范围的全部页…");
      try {
        await ctx.downloadFile(url,`translation-knowledge.${d.knowledgeExport}`);
        ctx.notice?.("已导出知识条目的已应用范围（全部页）；知识复核不替代原案例复核。");
      } finally { state.exporting = false; button.disabled = false; }
      return true;
    }
    if (d.knowledgeRuleExport) {
      if (state.filtersDirty) throw new Error("规则筛选条件尚未应用，请先点击“筛选”，再导出当前范围。");
      if (state.exporting) return true;
      const format = d.knowledgeRuleExport;
      const url = ruleExportUrl(format);
      const filename = format === "checklist" ? "translation-knowledge-checklist.json" : `translation-knowledge-rules.${format}`;
      state.exporting = true; button.disabled = true;
      ctx.notice?.("正在准备已应用规则筛选范围的导出文件…");
      try {
        await ctx.downloadFile(url,filename);
        ctx.notice?.(format === "checklist" ? "已导出人工核查清单 JSON；规则默认不自动启用、不自动判错。" : "已导出分类规则当前筛选范围（全部页）。");
      } finally { state.exporting = false; button.disabled = false; }
      return true;
    }
    if ((d.knowledgeTab || d.knowledgeRulePage || d.knowledgePage || ["reset","reset-rules","reset-taxonomy"].includes(d.knowledgeAction)) && ctx.discardFilters?.() === false) return true;
    if (d.knowledgeTab || d.knowledgeRulePage || d.knowledgePage || d.knowledgePair || d.knowledgeAction) cancelDetails();
    if (d.knowledgeTab) { state.tab = ["items","rules","overview","taxonomy"].includes(d.knowledgeTab) ? d.knowledgeTab : "items"; await ctx.refresh(); return true; }
    if (d.knowledgeRulePage) { state.rulePage = Math.max(1,state.rulePage + Number(d.knowledgeRulePage)); await ctx.refresh(); return true; }
    if (d.knowledgePage) { state.page = Math.max(1,state.page + Number(d.knowledgePage)); await ctx.refresh(); return true; }
    if (d.knowledgeItem) { await openDetail(`/api/knowledge/items/${encodeURIComponent(d.knowledgeItem)}`,"研究知识详情与复核",itemDetail,ctx); return true; }
    if (d.knowledgeRule) { await openDetail(`/api/knowledge/rules/${encodeURIComponent(d.knowledgeRule)}`,"分类规则与支持依据",ruleDetail,ctx); return true; }
    if (d.knowledgePair) {
      openEditor(ctx,"创建覆盖补充计划",`<form id="knowledge-gap-plan"><fieldset class="form-section"><legend>补充采集范围</legend>${input("pair","语言对",d.knowledgePair,'required readonly')}<label>采集方式<select name="use_llm"><option value="false">免模型采集</option><option value="true">API 辅助提取</option></select></label><p class="form-note">保存关闭定时的新计划，按该语言对和知识分类补充搜索词。API 模式仍需配置提取模型；本操作不会立即联网。</p></fieldset><div class="form-footer"><button type="button" data-close="editor">取消</button><button class="primary" type="submit">创建手动计划</button></div></form>`);
      return true;
    }
    const action = d.knowledgeAction;
    if (!action) return false;
    if (action === "reset") { state.filters = {}; state.page = 1; await ctx.refresh(); }
    else if (action === "reset-rules") { state.ruleFilters = {}; state.rulePage = 1; await ctx.refresh(); }
    else if (action === "reset-taxonomy") { state.taxonomyQuery = ""; await ctx.refresh(); }
    else if (action === "source-plan-rules" || action === "source-plan-llm") {
      const result = await ctx.api("/api/knowledge/source-plan","POST",{use_llm:action === "source-plan-llm"});
      invalidate();
      ctx.notice?.(`已创建参考来源手动计划“${result.name || ""}”，请到采集计划检查预算和来源后运行。`);
      await ctx.refresh();
    }
    else if (action === "settings") openEditor(ctx,"持续整理设置",settingsHtml());
    else if (action === "organize") { await ctx.api("/api/knowledge/organize","POST",{}); invalidate(); ctx.notice?.("本地整理已完成，分类与规则草案已更新。"); await ctx.refresh(); }
    else if (action === "import") { state.preview = null; openEditor(ctx,"导入研究工作簿",importHtml()); }
    else if (action === "commit-import") {
      if (!d.previewId || state.preview?.preview_id !== d.previewId) throw new Error("导入预览已失效，请重新预览。");
      const result = await ctx.api(`/api/knowledge/import/${encodeURIComponent(d.previewId)}/commit`,"POST",{});
      state.preview = null;
      await finish(ctx,`导入已完成：新增 ${result.inserted ?? result.imported ?? 0} 条，合并 ${result.merged ?? 0} 条。条目需复核后使用。`);
    } else return false;
    return true;
  }
  async function handleSubmit(form, ctx) {
    if (!form.id.startsWith("knowledge-")) return false;
    cancelDetails();
    const data = new FormData(form);
    if (form.id === "knowledge-filters") {
      state.filters = Object.fromEntries(["q","entry_type","status","pair","domain","taxonomy_code"].map(key => [key,String(data.get(key) || "").trim()])); state.page = 1;
      clearFilterDraft();
      await ctx.refresh();
    } else if (form.id === "knowledge-rule-filters") {
      state.ruleFilters = Object.fromEntries(["q","status","pair","taxonomy_code"].map(key => [key,String(data.get(key) || "").trim()])); state.rulePage = 1; clearFilterDraft(); await ctx.refresh();
    } else if (form.id === "knowledge-taxonomy-filters") {
      state.taxonomyQuery = String(data.get("q") || "").trim(); clearFilterDraft(); await ctx.refresh();
    } else if (form.id === "knowledge-review" || form.id === "knowledge-rule-review") {
      const kind = form.id === "knowledge-review" ? "items" : "rules";
      const payload = reviewPayload(form);
      ctx.rememberReviewer?.(payload.reviewer);
      const result = await ctx.api(`/api/knowledge/${kind}/${encodeURIComponent(form.dataset.id)}`,"PUT",payload);
      const saved = result.item || result.rule || result;
      await finish(ctx,kind === "items" && payload.status === "reviewed" && saved.status === "pending" && saved.require_second_review ? "首审已记录，仍需另一位复核人完成复核。" : "复核已保存，历史记录已保留。");
    } else if (form.id === "knowledge-settings") {
      const settings = {enabled:data.has("enabled"),interval_minutes:Number(data.get("interval_minutes")),pair_target:Number(data.get("pair_target"))};
      if (!Number.isInteger(settings.interval_minutes) || settings.interval_minutes < 15 || settings.interval_minutes > 525600 || !Number.isInteger(settings.pair_target) || settings.pair_target < 1 || settings.pair_target > 100000) throw new Error("整理间隔或覆盖目标超出允许范围。");
      await ctx.api("/api/knowledge/settings","PUT",settings); await finish(ctx,"持续整理设置已保存。");
    } else if (form.id === "knowledge-gap-plan") {
      const result = await ctx.api("/api/knowledge/coverage-plan","POST",{pair:String(data.get("pair") || ""),use_llm:data.get("use_llm") === "true"});
      await finish(ctx,`已创建手动采集计划${(result.plan || result).name ? `“${(result.plan || result).name}”` : ""}，请到采集计划检查来源、预算和范围后运行。`);
    } else if (form.id === "knowledge-import") {
      const file = form.querySelector('input[name="workbook"]').files[0];
      if (!file || !/\.(xlsx|csv)$/i.test(file.name)) throw new Error("请选择 .xlsx 工作簿或 UTF-8 .csv 文件。");
      if (file.size > 20 * 1024 * 1024) throw new Error("文件最多 20 MB，请拆分后导入。");
      const preview = await ctx.api("/api/knowledge/import/preview","POST",{filename:file.name,content_base64:await readFile(file)});
      state.preview = preview; closeEditor(ctx); openEditor(ctx,"核对导入预览",previewHtml(preview));
    } else return false;
    return true;
  }
  function reset() { invalidate(); state.tab = "items"; state.filters = {}; state.page = 1; state.ruleFilters = {}; state.rulePage = 1; state.taxonomyQuery = ""; state.dashboard = null; state.preview = null; state.filtersDirty = false; }
  return {render,renderView,handleClick,handleSubmit,exportUrl,ruleExportUrl,itemDetail,ruleDetail,reviewPayload,invalidate,cancelDetails,reset,updateFilterDraft,hasFilterDraft:() => state.filtersDirty,clearFilterDraft};
})();
if (typeof window !== "undefined") window.TEKnowledge = TEKnowledge;
if (typeof module !== "undefined" && module.exports) module.exports = TEKnowledge;
