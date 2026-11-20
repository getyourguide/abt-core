(function () {
  window.ABT = window.ABT || {};
  const DATA = window.ABT.DATA;
  const AGENT_BY_NAME = window.ABT.AGENT_BY_NAME;
  const WORKFLOW_BY_NAME = window.ABT.WORKFLOW_BY_NAME;
  const { escapeHtml } = window.ABT;
  const renderAgent = window.ABT.renderAgent;
  const renderEntrypoint = window.ABT.renderEntrypoint;
  const buildCatalogHash = window.ABT.buildCatalogHash;

  // Catalog defaults to workflows (`workflows/*.yaml`) — the toggle switches
  // to browsing every agent instead.
  let _resourceKind = 'workflow';

  function currentResourceKind() {
    return _resourceKind;
  }
  window.ABT.getResourceKind = currentResourceKind;

  function syncResourceToggleUI() {
    document.querySelectorAll('.resource-kind-btn').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.resourceKind === _resourceKind);
    });
  }

  function setResourceKind(kind) {
    _resourceKind = kind === 'agent' ? 'agent' : 'workflow';
    syncResourceToggleUI();
  }

  function renderBuildBody(name, kind) {
    renderBuildMain(name, kind || currentResourceKind());
  }

  function renderBuildMain(name, kind) {
    const body = document.getElementById('workflows-body');
    if (!body) return;
    const resourceKind = kind || currentResourceKind();
    if (resourceKind === 'agent') {
      const agent = AGENT_BY_NAME[name];
      body.innerHTML = agent ? renderAgent(agent) : '<span class="empty">No agents found.</span>';
      return;
    }
    const entry = WORKFLOW_BY_NAME[name];
    body.innerHTML = entry ? renderEntrypoint(entry) : '<span class="empty">No workflows found.</span>';
  }

  function refreshEntrypointSidebar(workflows) {
    const listEl = document.getElementById('workflows-sidebar-list');
    const countEl = document.getElementById('workflows-count');
    if (!listEl) return;
    const catalog = Object.values(WORKFLOW_BY_NAME || {});
    const rows = (workflows && workflows.length ? workflows : catalog).slice().sort((a, b) => a.name.localeCompare(b.name));
    if (countEl) countEl.textContent = rows.length + ' workflow' + (rows.length !== 1 ? 's' : '');
    listEl.innerHTML = rows.map(entry => {
      const searchBlob = [entry.name, entry.description || '', (entry.tags || []).join(' ')]
        .join(' ').toLowerCase();
      const tags = (entry.tags || []).slice(0, 3).map(t => `<span class="sidebar-item-tag">${escapeHtml(t)}</span>`).join('');
      return `<li class="sidebar-item" data-kind="workflow" data-name="${escapeHtml(entry.name)}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
        <button type="button" class="sidebar-item-btn">
          <span class="sidebar-item-name">${escapeHtml(entry.name)}</span>
          ${tags ? `<span class="sidebar-item-tags">${tags}</span>` : ''}
        </button>
      </li>`;
    }).join('');
    bindBuildSidebarClicks(listEl);
  }

  function refreshAgentSidebar(agents) {
    const listEl = document.getElementById('workflows-sidebar-list');
    const countEl = document.getElementById('workflows-count');
    if (!listEl) return;
    const rows = (agents || DATA.agents || []).slice().sort((a, b) => a.name.localeCompare(b.name));
    if (countEl) countEl.textContent = rows.length + ' agent' + (rows.length !== 1 ? 's' : '');
    listEl.innerHTML = rows.map(a => {
      const searchBlob = [a.name, a.description || '', (a.tags || []).join(' '), a.model || '']
        .join(' ').toLowerCase();
      const tags = (a.tags || []).slice(0, 3).map(t => `<span class="sidebar-item-tag">${escapeHtml(t)}</span>`).join('');
      return `<li class="sidebar-item" data-kind="agent" data-name="${escapeHtml(a.name)}" data-search="${escapeHtml(searchBlob)}" role="option" tabindex="0">
        <button type="button" class="sidebar-item-btn">
          <span class="sidebar-item-name">${escapeHtml(a.name)}</span>
          ${tags ? `<span class="sidebar-item-tags">${tags}</span>` : ''}
        </button>
      </li>`;
    }).join('');
    bindBuildSidebarClicks(listEl);
  }

  function bindBuildSidebarClicks(listEl) {
    listEl.querySelectorAll('.sidebar-item-btn').forEach(btn => {
      btn.addEventListener('click', () => {
        const li = btn.closest('.sidebar-item');
        selectBuildResource(li.dataset.kind || 'workflow', li.dataset.name);
      });
    });
    listEl.querySelectorAll('.sidebar-item').forEach(li => {
      li.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') {
          e.preventDefault();
          selectBuildResource(li.dataset.kind || 'workflow', li.dataset.name);
        }
      });
    });
  }

  function refreshBuildSidebar() {
    const kind = currentResourceKind();
    if (kind === 'agent') {
      refreshAgentSidebar();
      const selected = window.ABT.selectedBuildAgent || (DATA.agents || [])[0]?.name;
      if (selected) selectBuildResource('agent', selected, { skipHash: true });
      return;
    }
    refreshEntrypointSidebar();
    const workflows = Object.values(WORKFLOW_BY_NAME || {}).sort((a, b) => a.name.localeCompare(b.name));
    const selected = window.ABT.selectedBuildWorkflow || workflows[0]?.name;
    if (selected) selectBuildResource('workflow', selected, { skipHash: true });
  }

  function selectBuildResource(kind, name, opts = {}) {
    const resourceKind = kind === 'agent' ? 'agent' : 'workflow';
    _resourceKind = resourceKind;
    syncResourceToggleUI();
    if (resourceKind === 'agent') {
      window.ABT.selectedBuildAgent = name;
      window.ABT.selectedAgentSidebar = name;
    } else {
      window.ABT.selectedBuildWorkflow = name;
      window.ABT.selectedWorkflowSidebar = name;
    }
    document.querySelectorAll('#workflows-sidebar-list .sidebar-item').forEach(li => {
      li.classList.toggle('active', li.dataset.name === name && li.dataset.kind === resourceKind);
    });
    renderBuildBody(name, resourceKind);
    if (!opts.skipHash && !window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
      if (name) {
        window.location.hash = buildCatalogHash(resourceKind, name);
      } else {
        window.location.hash = '#/catalog';
      }
    }
  }

  function filterWorkflowSidebar() {
    const q = (document.getElementById('workflows-sidebar-search')?.value || '').toLowerCase().trim();
    const items = document.querySelectorAll('#workflows-sidebar-list .sidebar-item');
    const kind = currentResourceKind();
    const selected = kind === 'agent' ? window.ABT.selectedBuildAgent : window.ABT.selectedBuildWorkflow;
    let first = '';
    items.forEach(li => {
      const n = li.dataset.name || '';
      const kindOk = li.dataset.kind === kind;
      const vis = kindOk && (!q || (li.dataset.search || n.toLowerCase()).includes(q));
      li.style.display = vis ? '' : 'none';
      if (vis && !first) first = n;
    });
    if (selected && !Array.from(items).some(li => li.dataset.name === selected && li.dataset.kind === kind && li.style.display !== 'none')) {
      if (first) selectBuildResource(kind, first, { skipHash: true });
    }
  }

  function initResourceToggle() {
    document.querySelectorAll('.resource-kind-btn').forEach(btn => {
      if (btn.dataset.bound) return;
      btn.dataset.bound = '1';
      btn.addEventListener('click', () => {
        setResourceKind(btn.dataset.resourceKind);
        refreshBuildSidebar();
      });
    });
    syncResourceToggleUI();
  }

  function initBuildTab() {
    const listEl = document.getElementById('workflows-sidebar-list');
    const body = document.getElementById('workflows-body');
    if (!listEl || !body) return;
    initResourceToggle();
    refreshEntrypointSidebar();
    const workflows = Object.values(WORKFLOW_BY_NAME || {}).sort((a, b) => a.name.localeCompare(b.name));
    if (workflows.length) {
      selectBuildResource('workflow', workflows[0].name, { skipHash: true });
    } else {
      body.innerHTML = '<span class="empty">No workflows found. Add a <code style="font-size:11px">workflows/*.yaml</code> to the project.</span>';
    }
  }
  initBuildTab();

  window.filterWorkflowSidebar = filterWorkflowSidebar;
  window.selectBuildResource = selectBuildResource;

  window.ABT.buildSidebarCollapsed = window.ABT.recall('abt.sidebar.collapsed', false);

  function setBuildSidebarCollapsed(collapsed) {
    window.ABT.buildSidebarCollapsed = Boolean(collapsed);
    window.ABT.persist('abt.sidebar.collapsed', window.ABT.buildSidebarCollapsed);
    const pane = document.getElementById('catalog-pane');
    if (pane) pane.classList.toggle('build-sidebar-collapsed', window.ABT.buildSidebarCollapsed);
    const btn = document.getElementById('build-sidebar-toggle');
    if (btn) {
      btn.setAttribute('aria-expanded', window.ABT.buildSidebarCollapsed ? 'false' : 'true');
      btn.title = window.ABT.buildSidebarCollapsed ? 'Show resource list' : 'Hide resource list';
    }
  }
  window.ABT.setBuildSidebarCollapsed = setBuildSidebarCollapsed;

  function initBuildSidebarToggle() {
    const btn = document.getElementById('build-sidebar-toggle');
    if (!btn || btn.dataset.bound) return;
    btn.dataset.bound = '1';
    btn.addEventListener('click', () => {
      setBuildSidebarCollapsed(!window.ABT.buildSidebarCollapsed);
    });
    if (window.ABT.buildSidebarCollapsed) setBuildSidebarCollapsed(true);
  }
  initBuildSidebarToggle();
})();
