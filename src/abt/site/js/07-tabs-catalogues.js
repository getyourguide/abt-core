import { hljs } from './vendor.js';

(function () {
  window.ABT = window.ABT || {};
  const DATA = window.ABT.DATA;
  const {
    escapeHtml, promptMarkdownBlock, cardAccentClass, chipGroup,
  } = window.ABT;

// ── SHARED: sidebar init helper ────────────────────────────────────────────
function initSidebarList(listEl, items, onSelect) {
  if (!listEl) return;
  listEl.querySelectorAll('.sidebar-item-btn').forEach(btn => {
    btn.addEventListener('click', () => onSelect(btn.closest('.sidebar-item').dataset.name));
  });
  listEl.querySelectorAll('.sidebar-item').forEach(li => {
    li.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onSelect(li.dataset.name);
      }
    });
  });
}

// ── SKILLS TAB ─────────────────────────────────────────────────────────────
function renderSkillDetailCard(s) {
  if (!s) return '<span class="empty">Skill not found.</span>';
  return `<div class="sk-full-card" style="max-width:720px">
    <div class="skf-header">
      <div class="skf-name">${escapeHtml(s.name)}</div>
    </div>
    <div class="skf-desc">${escapeHtml(s.description) || '<em style="color:var(--muted2)">no description</em>'}</div>
    <div class="skf-path">${escapeHtml(s.path)}</div>
    <div class="skf-keywords">${(s.keywords || []).map(k => `<span class="sk-kw">${escapeHtml(k)}</span>`).join('')}</div>
    ${s.content ? promptMarkdownBlock('Skill content', s.content) : ''}
  </div>`;
}

function selectSkillSidebar(name, opts = {}) {
  window.ABT.selectedSkillSidebar = name;
  document.querySelectorAll('#skills-sidebar-list .sidebar-item').forEach(li => {
    li.classList.toggle('active', li.dataset.name === name);
  });
  const body = document.getElementById('skills-body');
  if (body) {
    const skill = (DATA.skills || []).find(s => s.name === name);
    body.innerHTML = skill ? renderSkillDetailCard(skill) : '<span class="empty">Select a skill from the list.</span>';
  }
  if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
    window.location.hash = name ? `#/skills/${encodeURIComponent(name)}` : '#/skills';
  }
}

function filterSkillsSidebar() {
  const q = (document.getElementById('skills-sidebar-search')?.value || '').toLowerCase().trim();
  const items = document.querySelectorAll('#skills-sidebar-list .sidebar-item');
  let first = '';
  items.forEach(li => {
    const vis = !q || (li.dataset.search || '').includes(q);
    li.style.display = vis ? '' : 'none';
    if (vis && !first) first = li.dataset.name || '';
  });
  if (window.ABT.selectedSkillSidebar && !Array.from(items).some(
    li => li.dataset.name === window.ABT.selectedSkillSidebar && li.style.display !== 'none'
  )) {
    if (first) selectSkillSidebar(first, { skipHash: true });
  }
}

function initSkillsTab() {
  const skills = (DATA.skills || []).slice().sort((a, b) => a.name.localeCompare(b.name));
  const countEl = document.getElementById('skills-count');
  if (countEl) countEl.textContent = skills.length + ' skill' + (skills.length !== 1 ? 's' : '');

  const listEl = document.getElementById('skills-sidebar-list');
  if (!listEl) return;

  listEl.innerHTML = skills.map(s => {
    const searchBlob = [s.name, s.description || '', (s.keywords || []).join(' '), s.path || '']
      .join(' ').toLowerCase();
    const kws = (s.keywords || []).slice(0, 3).map(k => `<span class="sidebar-item-tag">${escapeHtml(k)}</span>`).join('');
    return `<li class="sidebar-item" data-name="${escapeHtml(s.name)}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
      <button type="button" class="sidebar-item-btn">
        <span class="sidebar-item-name">${escapeHtml(s.name)}</span>
        ${kws ? `<span class="sidebar-item-tags">${kws}</span>` : ''}
      </button>
    </li>`;
  }).join('');

  initSidebarList(listEl, skills, selectSkillSidebar);

  if (skills.length) {
    selectSkillSidebar(skills[0].name, { skipHash: true });
  } else {
    const body = document.getElementById('skills-body');
    if (body) body.innerHTML = '<span class="empty">No skills in this project.</span>';
  }
}
initSkillsTab();

// ── CONTEXT TAB ─────────────────────────────────────────────────────────────
function renderContextDetailCard(c) {
  if (!c) return '<span class="empty">Context resource not found.</span>';
  const cls = cardAccentClass(c.provider || 'local');
  const prov = (c.provider || 'local').toUpperCase();
  return `<div class="sa-full-card ${cls}" style="max-width:720px">
    <div class="sa-full-header">
      <span class="sa-badge ${cls === 'default' ? 'default' : cls}">${escapeHtml(prov)}</span>
      <span class="sa-full-name mcp-source-title">${escapeHtml(c.name)}</span>
    </div>
    <div class="mcp-vendor-note" style="margin-top:6px"><strong>source</strong> ${escapeHtml(c.source || '—')}</div>
    ${c.content_preview ? `<div class="sa-full-section" style="margin-top:10px">${promptMarkdownBlock('Content preview', c.content_preview)}</div>` : ''}
  </div>`;
}

function selectContextSidebar(name, opts = {}) {
  window.ABT.selectedContextSidebar = name;
  document.querySelectorAll('#contexts-sidebar-list .sidebar-item').forEach(li => {
    li.classList.toggle('active', li.dataset.name === name);
  });
  const body = document.getElementById('contexts-context-body');
  if (body) {
    const ctx = (DATA.contexts || []).find(c => c.name === name);
    body.innerHTML = ctx ? renderContextDetailCard(ctx) : '<span class="empty">Select a context resource from the list.</span>';
  }
  if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
    window.location.hash = name ? `#/contexts/${encodeURIComponent(name)}` : '#/contexts';
  }
}

function filterContextSidebar() {
  const q = (document.getElementById('contexts-sidebar-search')?.value || '').toLowerCase().trim();
  const items = document.querySelectorAll('#contexts-sidebar-list .sidebar-item');
  let first = '';
  items.forEach(li => {
    const n = li.dataset.name || '';
    const vis = !q || (li.dataset.search || '').includes(q);
    li.style.display = vis ? '' : 'none';
    if (vis && !first) first = n;
  });
  if (window.ABT.selectedContextSidebar && !Array.from(items).some(
    li => li.dataset.name === window.ABT.selectedContextSidebar && li.style.display !== 'none'
  )) {
    if (first) selectContextSidebar(first, { skipHash: true });
  }
}

function initContextTab() {
  const ctx = (DATA.contexts || []).slice().sort((a, b) => a.name.localeCompare(b.name));
  const countEl = document.getElementById('contexts-tab-count');
  if (countEl) countEl.textContent = ctx.length + ' resource' + (ctx.length !== 1 ? 's' : '');

  const listEl = document.getElementById('contexts-sidebar-list');
  if (!listEl) return;

  listEl.innerHTML = ctx.map(c => {
    const prov = (c.provider || 'local').toUpperCase();
    const searchBlob = [c.name, c.provider || '', c.source || ''].join(' ').toLowerCase();
    return `<li class="sidebar-item" data-name="${escapeHtml(c.name)}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
      <button type="button" class="sidebar-item-btn">
        <span class="sidebar-item-name">${escapeHtml(c.name)}</span>
        <span class="sidebar-item-meta">${escapeHtml(prov)}</span>
      </button>
    </li>`;
  }).join('');

  initSidebarList(listEl, ctx, name => selectContextSidebar(name));

  if (ctx.length) {
    selectContextSidebar(ctx[0].name, { skipHash: true });
  } else {
    const body = document.getElementById('contexts-context-body');
    if (body) body.innerHTML = '<span class="empty">No context resources in this manifest.</span>';
  }
  filterContextSidebar();
}
initContextTab();

// ── HANDLERS TAB ────────────────────────────────────────────────────────────
function paramChipLabel(p) {
  const ann = p.annotation ? `: ${p.annotation}` : '';
  const def = p.default_repr ? ` = ${p.default_repr}` : '';
  return `${p.name}${ann}${def}`;
}

function renderHandlerDetailCard(h) {
  if (!h) return '<span class="empty">Handler not found.</span>';
  const params = h.init_signature || [];
  const required = params.filter(p => p.required).map(paramChipLabel);
  const optional = params.filter(p => !p.required).map(paramChipLabel);
  const desc = (h.description || '').trim();
  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(h.class_name)}</h1>
      <div class="agent-meta">
        <div class="meta-row">resource &nbsp;<em>HANDLER</em></div>
        <div class="meta-row">run &nbsp;<em>${h.is_async_run ? 'async' : 'sync'}</em></div>
        <div class="meta-row">module &nbsp;<em>${escapeHtml(h.module_path || '')}</em></div>
        <div class="meta-row">file &nbsp;<em>${escapeHtml(h.file_path || '')}</em></div>
      </div>
    </div>
    ${desc ? `<div class="section"><div class="section-title">Description</div>${promptMarkdownBlock('Show description', desc)}</div>` : ''}
    <div class="section"><div class="section-title">Init parameters (${params.length})</div>
      <div class="workflow-ref-kv" style="margin-top:8px">
        <span class="workflow-ref-k">Required</span>
        <div class="workflow-ref-v">${chipGroup(required, 'var')}</div>
      </div>
      <div class="workflow-ref-kv">
        <span class="workflow-ref-k">Optional</span>
        <div class="workflow-ref-v">${chipGroup(optional, 'var var--optional')}</div>
      </div>
    </div>
  </div>`;
}

function selectHandlerSidebar(name, opts = {}) {
  window.ABT.selectedHandlerSidebar = name;
  document.querySelectorAll('#handlers-sidebar-list .sidebar-item').forEach(li => {
    li.classList.toggle('active', li.dataset.name === name);
  });
  const body = document.getElementById('handlers-body');
  if (body) {
    const h = (DATA.handlers || []).find(x => x.class_name === name);
    body.innerHTML = h ? renderHandlerDetailCard(h) : '<span class="empty">Select a handler from the list.</span>';
  }
  if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
    window.location.hash = name ? `#/handlers/${encodeURIComponent(name)}` : '#/handlers';
  }
}

function filterHandlersSidebar() {
  const q = (document.getElementById('handlers-sidebar-search')?.value || '').toLowerCase().trim();
  const items = document.querySelectorAll('#handlers-sidebar-list .sidebar-item');
  let first = '';
  items.forEach(li => {
    const vis = !q || (li.dataset.search || '').includes(q);
    li.style.display = vis ? '' : 'none';
    if (vis && !first) first = li.dataset.name || '';
  });
  if (window.ABT.selectedHandlerSidebar && !Array.from(items).some(
    li => li.dataset.name === window.ABT.selectedHandlerSidebar && li.style.display !== 'none'
  )) {
    if (first) selectHandlerSidebar(first, { skipHash: true });
  }
}

function initHandlersTab() {
  const handlers = (DATA.handlers || []).slice().sort((a, b) => a.class_name.localeCompare(b.class_name));
  const countEl = document.getElementById('handlers-tab-count');
  if (countEl) countEl.textContent = handlers.length + ' handler' + (handlers.length !== 1 ? 's' : '');

  const listEl = document.getElementById('handlers-sidebar-list');
  if (!listEl) return;

  listEl.innerHTML = handlers.map(h => {
    const meta = h.is_async_run ? 'async' : 'sync';
    const blob = [h.class_name, h.module_path || '', h.file_path || ''].join(' ').toLowerCase();
    return `<li class="sidebar-item" data-name="${escapeHtml(h.class_name)}" data-search="${escapeHtml(blob)}" role="option" tabindex="0">
      <button type="button" class="sidebar-item-btn">
        <span class="sidebar-item-name">${escapeHtml(h.class_name)}</span>
        <span class="sidebar-item-meta">${escapeHtml(meta)}</span>
      </button>
    </li>`;
  }).join('');

  initSidebarList(listEl, handlers, name => selectHandlerSidebar(name));

  if (handlers.length) {
    selectHandlerSidebar(handlers[0].class_name, { skipHash: true });
  } else {
    const body = document.getElementById('handlers-body');
    if (body) body.innerHTML = '<span class="empty">No handlers declared under paths.handlers.</span>';
  }
  filterHandlersSidebar();
}
initHandlersTab();
if (typeof window !== 'undefined') {
  window.filterHandlersSidebar = filterHandlersSidebar;
  window.selectHandlerSidebar = selectHandlerSidebar;
}

// ── MCPS TAB ────────────────────────────────────────────────────────────────
const PYTHON_TOOLS_KEY = '__python_tools__';

function renderPythonToolsCard(pyTools) {
  if (!pyTools || !pyTools.length) return '';
  const cls = cardAccentClass('python-tools');
  const rows = pyTools.map(t =>
    `<div class="mcp-tool-row">
      <div class="mcp-tool-name">${escapeHtml(t.name || '')}</div>
      <div class="mcp-tool-desc">${escapeHtml(t.description || 'No description provided')}</div>
    </div>`
  ).join('');
  return `<div class="sa-full-card ${cls}" style="max-width:720px">
    <div class="sa-full-header">
      <span class="sa-badge ${cls === 'default' ? 'default' : cls}">PY</span>
      <span class="sa-full-name mcp-source-title">Project tools</span>
      <span class="sa-full-model">tools/</span>
    </div>
    <div class="mcp-endpoint-url"><span class="mcp-endpoint-plain">LangChain <code>@tool</code> callables from your <code>tools/*.py</code> directory</span></div>
    <div class="sa-full-section" style="margin-top:12px">
      <details class="mcp-tools-dropdown">
        <summary>Python tools (${pyTools.length})</summary>
        <div class="mcp-tool-list">${rows}</div>
      </details>
    </div>
  </div>`;
}

function renderMcpDetailCard(m) {
  if (!m) return '<span class="empty">MCP source not found.</span>';
  const cls = cardAccentClass(m.name);
  const url = m.url || '';
  const safeUrl = escapeHtml(url);
  const isHttpUrl = /^https?:\/\//i.test(url);
  const urlBlock = url
    ? (isHttpUrl
      ? `<div class="mcp-endpoint-url"><a class="mcp-endpoint-link" href="${safeUrl}" target="_blank" rel="noopener">${safeUrl}</a></div>`
      : `<div class="mcp-endpoint-url"><span class="mcp-endpoint-plain">${safeUrl}</span></div>`)
    : '<div class="mcp-endpoint-url"><span class="empty">no URL configured</span></div>';
  const tools = m.tools || [];
  const toolsBlock = tools.length
    ? `<div class="sa-full-section" style="margin-top:12px">
         <details class="mcp-tools-dropdown">
           <summary>Available tools (${tools.length})</summary>
           <div class="mcp-tool-list">
             ${tools.map(t => `<div class="mcp-tool-row">
               <div class="mcp-tool-name">${escapeHtml(t.name || '')}</div>
               <div class="mcp-tool-desc">${escapeHtml(t.description || 'No description provided')}</div>
             </div>`).join('')}
           </div>
         </details>
       </div>`
    : '<div class="mcp-hint" style="margin-top:10px;color:var(--muted)">No tools discovered for this source</div>';
  return `<div class="sa-full-card ${cls}" style="max-width:720px">
    <div class="sa-full-header">
      <span class="sa-badge ${cls === 'default' ? 'default' : cls}">MCP</span>
      <span class="sa-full-name mcp-source-title">${escapeHtml(m.name || '')}</span>
      <span class="sa-full-model">${escapeHtml((m.transport || '').toUpperCase())}</span>
    </div>
    ${urlBlock}
    ${toolsBlock}
  </div>`;
}

function selectMcpSidebar(name, opts = {}) {
  window.ABT.selectedMcpSidebar = name;
  document.querySelectorAll('#mcps-sidebar-list .sidebar-item').forEach(li => {
    li.classList.toggle('active', li.dataset.name === name);
  });
  const body = document.getElementById('mcps-body');
  if (body) {
    if (name === PYTHON_TOOLS_KEY) {
      body.innerHTML = renderPythonToolsCard(DATA.python_tools || '');
    } else {
      const mcp = (DATA.mcps || []).find(m => m.name === name);
      body.innerHTML = mcp ? renderMcpDetailCard(mcp) : '<span class="empty">Select an MCP source from the list.</span>';
    }
  }
  if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
    window.location.hash = name ? `#/mcps/${encodeURIComponent(name)}` : '#/mcps';
  }
}

function filterMcpsSidebar() {
  const q = (document.getElementById('mcps-sidebar-search')?.value || '').toLowerCase().trim();
  const items = document.querySelectorAll('#mcps-sidebar-list .sidebar-item');
  let first = '';
  items.forEach(li => {
    const vis = !q || (li.dataset.search || '').includes(q);
    li.style.display = vis ? '' : 'none';
    if (vis && !first) first = li.dataset.name || '';
  });
  if (window.ABT.selectedMcpSidebar && !Array.from(items).some(
    li => li.dataset.name === window.ABT.selectedMcpSidebar && li.style.display !== 'none'
  )) {
    if (first) selectMcpSidebar(first, { skipHash: true });
  }
}

function initMcpsTab() {
  const mcps = DATA.mcps || [];
  const totalMcpTools = mcps.reduce((sum, m) => sum + ((m.tools || []).length), 0);
  const countEl = document.getElementById('mcps-count');
  if (countEl) countEl.textContent = mcps.length
    ? `${mcps.length} source${mcps.length !== 1 ? 's' : ''}, ${totalMcpTools} tool${totalMcpTools !== 1 ? 's' : ''}`
    : 'No MCP sources';

  const listEl = document.getElementById('mcps-sidebar-list');
  if (!listEl) return;

  listEl.innerHTML = mcps.map(m => {
    const toolNames = (m.tools || []).map(t => t.name || '').join(' ');
    const searchBlob = [m.name, m.transport || '', toolNames].join(' ').toLowerCase();
    const transport = escapeHtml((m.transport || '').toUpperCase());
    const toolCount = (m.tools || []).length;
    return `<li class="sidebar-item" data-name="${escapeHtml(m.name)}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
      <button type="button" class="sidebar-item-btn">
        <span class="sidebar-item-name">${escapeHtml(m.name)}</span>
        <span class="sidebar-item-meta">${transport}${toolCount ? ` · ${toolCount} tool${toolCount !== 1 ? 's' : ''}` : ''}</span>
      </button>
    </li>`;
  }).join('');

  initSidebarList(listEl, [], name => selectMcpSidebar(name));

  const firstItem = listEl.querySelector('.sidebar-item');
  if (firstItem?.dataset.name) {
    selectMcpSidebar(firstItem.dataset.name, { skipHash: true });
  } else {
    const body = document.getElementById('mcps-body');
    if (body) body.innerHTML = '<span class="empty">No MCP sources in this project.</span>';
  }
}
initMcpsTab();

// ── TOOLS TAB ────────────────────────────────────────────────────────────────
function renderToolDetailCard(t) {
  if (!t) return '<span class="empty">Tool not found.</span>';
  const cls = cardAccentClass('python-tools');
  let codeBlock = '';
  if (t.source_code) {
    let codeHtml;
    try {
      codeHtml = `<pre><code class="hljs language-python">${hljs.highlight(t.source_code, { language: 'python' }).value}</code></pre>`;
    } catch (_e) {
      codeHtml = `<pre><code class="hljs">${escapeHtml(t.source_code)}</code></pre>`;
    }
    const label = `Show code${t.source_file ? ` · ${escapeHtml(t.source_file)}` : ''}`;
    codeBlock = `<details class="prompt-details"><summary>${label}</summary><div class="prompt-block-md">${codeHtml}</div></details>`;
  }
  return `<div class="sa-full-card ${cls}" style="max-width:720px">
    <div class="sa-full-header">
      <span class="sa-badge ${cls === 'default' ? 'default' : cls}">PY</span>
      <span class="sa-full-name mcp-source-title">${escapeHtml(t.name || '')}</span>
    </div>
    ${t.description ? `<div class="mcp-vendor-note" style="margin-top:10px">${escapeHtml(t.description)}</div>` : ''}
    ${codeBlock ? `<div class="sa-full-section" style="margin-top:12px">${codeBlock}</div>` : ''}
  </div>`;
}

function selectToolSidebar(name, opts = {}) {
  window.ABT.selectedToolSidebar = name;
  document.querySelectorAll('#tools-sidebar-list .sidebar-item').forEach(li => {
    li.classList.toggle('active', li.dataset.name === name);
  });
  const body = document.getElementById('tools-body');
  if (body) {
    const tool = (DATA.python_tools || []).find(t => t.name === name);
    body.innerHTML = tool
      ? renderToolDetailCard(tool)
      : '<span class="empty">Select a tool from the list.</span>';
  }
  if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
    window.location.hash = name ? `#/tools/${encodeURIComponent(name)}` : '#/tools';
  }
}

function filterToolsSidebar() {
  const q = (document.getElementById('tools-sidebar-search')?.value || '').toLowerCase().trim();
  const items = document.querySelectorAll('#tools-sidebar-list .sidebar-item');
  let first = '';
  items.forEach(li => {
    const vis = !q || (li.dataset.search || '').includes(q);
    li.style.display = vis ? '' : 'none';
    if (vis && !first) first = li.dataset.name || '';
  });
  if (window.ABT.selectedToolSidebar && !Array.from(items).some(
    li => li.dataset.name === window.ABT.selectedToolSidebar && li.style.display !== 'none'
  )) {
    if (first) selectToolSidebar(first, { skipHash: true });
  }
}

function initToolsTab() {
  const pyTools = DATA.python_tools || [];
  const countEl = document.getElementById('tools-count');
  if (countEl) countEl.textContent = pyTools.length
    ? `${pyTools.length} tool${pyTools.length !== 1 ? 's' : ''}`
    : 'No tools';

  const listEl = document.getElementById('tools-sidebar-list');
  if (!listEl) return;

  listEl.innerHTML = pyTools.map(t => {
    const searchBlob = [t.name || '', t.description || ''].join(' ').toLowerCase();
    return `<li class="sidebar-item" data-name="${escapeHtml(t.name || '')}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
      <button type="button" class="sidebar-item-btn">
        <span class="sidebar-item-name">${escapeHtml(t.name || '')}</span>
      </button>
    </li>`;
  }).join('');

  initSidebarList(listEl, [], name => selectToolSidebar(name));

  if (pyTools.length) {
    selectToolSidebar(pyTools[0].name, { skipHash: true });
  } else {
    const body = document.getElementById('tools-body');
    if (body) body.innerHTML = '<span class="empty">No Python tools in this project.</span>';
  }
}
initToolsTab();

// ── MIDDLEWARE TAB ───────────────────────────────────────────────────────────
function renderMiddlewareDetailCard(m) {
  if (!m) return '<span class="empty">Middleware not found.</span>';
  const src = (m.source || 'builtin');
  const keys = m.config_keys || [];
  const ordering = m.ordering || {};
  const hasOrdering = Object.keys(ordering).length > 0;

  const configSection = keys.length
    ? `<div class="section"><div class="section-title">Configuration keys (${keys.length})</div>
        <div style="margin-top:8px;display:flex;flex-wrap:wrap;gap:6px">
          ${keys.map(k => `<span class="chip var">${escapeHtml(k)}</span>`).join('')}
        </div>
        <div class="mcp-vendor-note" style="margin-top:10px;font-size:0.82em">
          Define under <code>middleware:</code> in agent frontmatter, workflow YAML, or abt.yaml
        </div>
      </div>`
    : `<div class="section"><div class="section-title">Configuration</div>
        <div class="mcp-vendor-note">Standalone — no configuration keys. Enable with:<br>
        <code style="font-size:0.85em">- ${escapeHtml(m.name)}:<br>&nbsp;&nbsp;&nbsp;&nbsp;enabled: true</code></div>
      </div>`;

  const orderingSection = hasOrdering
    ? `<div class="section"><div class="section-title">Ordering constraints</div>
        <div class="workflow-ref-kv" style="margin-top:8px">
          ${ordering.must_precede ? `<div class="workflow-ref-kv"><span class="workflow-ref-k">Must precede</span><div class="workflow-ref-v">${chipGroup(ordering.must_precede.map(n => escapeHtml(n)), 'var')}</div></div>` : ''}
          ${ordering.must_follow ? `<div class="workflow-ref-kv"><span class="workflow-ref-k">Must follow</span><div class="workflow-ref-v">${chipGroup(ordering.must_follow.map(n => escapeHtml(n)), 'var')}</div></div>` : ''}
        </div>
      </div>`
    : '';

  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(m.name)}</h1>
      <div class="agent-meta">
        <div class="meta-row">source &nbsp;<em>${escapeHtml(src)}</em></div>
        <div class="meta-row">type &nbsp;<em>MIDDLEWARE</em></div>
      </div>
    </div>
    ${configSection}
    ${orderingSection}
  </div>`;
}

function selectMiddlewareSidebar(name, opts = {}) {
  window.ABT.selectedMiddlewareSidebar = name;
  document.querySelectorAll('#middleware-sidebar-list .sidebar-item').forEach(li => {
    li.classList.toggle('active', li.dataset.name === name);
  });
  const body = document.getElementById('middleware-body');
  if (body) {
    const mw = (DATA.middleware || []).find(m => m.name === name);
    body.innerHTML = mw ? renderMiddlewareDetailCard(mw) : '<span class="empty">Select a middleware from the list.</span>';
  }
  if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
    window.location.hash = name ? `#/middleware/${encodeURIComponent(name)}` : '#/middleware';
  }
}

function filterMiddlewareSidebar() {
  const q = (document.getElementById('middleware-sidebar-search')?.value || '').toLowerCase().trim();
  const items = document.querySelectorAll('#middleware-sidebar-list .sidebar-item');
  let first = '';
  items.forEach(li => {
    const n = li.dataset.name || '';
    const vis = !q || (li.dataset.search || '').includes(q);
    li.style.display = vis ? '' : 'none';
    if (vis && !first) first = n;
  });
  if (window.ABT.selectedMiddlewareSidebar && !Array.from(items).some(
    li => li.dataset.name === window.ABT.selectedMiddlewareSidebar && li.style.display !== 'none'
  )) {
    if (first) selectMiddlewareSidebar(first, { skipHash: true });
  }
}

function initMiddlewareTab() {
  const mws = (DATA.middleware || []).slice().sort((a, b) => a.name.localeCompare(b.name));
  const countEl = document.getElementById('middleware-tab-count');
  if (countEl) countEl.textContent = mws.length + ' middleware' + (mws.length !== 1 ? 's' : '');

  const listEl = document.getElementById('middleware-sidebar-list');
  if (!listEl) return;

  listEl.innerHTML = mws.map(m => {
    const src = (m.source || 'builtin').toUpperCase();
    const searchBlob = [m.name, m.source || ''].join(' ').toLowerCase();
    return `<li class="sidebar-item" data-name="${escapeHtml(m.name)}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
      <button type="button" class="sidebar-item-btn">
        <span class="sidebar-item-name">${escapeHtml(m.name)}</span>
        <span class="sidebar-item-meta">${escapeHtml(src)}</span>
      </button>
    </li>`;
  }).join('');

  initSidebarList(listEl, mws, name => selectMiddlewareSidebar(name));

  if (mws.length) {
    selectMiddlewareSidebar(mws[0].name, { skipHash: true });
  } else {
    const body = document.getElementById('middleware-body');
    if (body) body.innerHTML = '<span class="empty">No middleware registered.</span>';
  }
}
initMiddlewareTab();

  window.filterSkillsSidebar = filterSkillsSidebar;
  window.filterContextSidebar = filterContextSidebar;
  window.filterMcpsSidebar = filterMcpsSidebar;
  window.filterToolsSidebar = filterToolsSidebar;
  window.filterMiddlewareSidebar = filterMiddlewareSidebar;
  window.selectSkillSidebar = selectSkillSidebar;
  window.selectContextSidebar = selectContextSidebar;
  window.selectMcpSidebar = selectMcpSidebar;
  window.selectToolSidebar = selectToolSidebar;
  window.selectMiddlewareSidebar = selectMiddlewareSidebar;
})();
