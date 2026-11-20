(function () {
  window.ABT = window.ABT || {};
  const WORKFLOW_BY_NAME = window.ABT.WORKFLOW_BY_NAME;

  const TAB_IDS = ['overview', 'agents', 'catalog', 'resources', 'integrations', 'lifecycle'];
  // Hash segments the sidebars write (e.g. #/skills/<name>) that map onto the current tabs
  const TAB_ALIASES = { workflows: 'catalog', skills: 'resources', contexts: 'resources', handlers: 'lifecycle', middleware: 'integrations', mcps: 'integrations', tools: 'integrations' };

  /** Catalog deep-link kind: `workflow` (a `workflows/*.yaml` workflow) or `agent` (any agent). */
  function parseCatalogRoute(id) {
    if (!id) return null;
    const parts = id.split('/').filter(Boolean);
    if (parts[0] !== 'workflow' && parts[0] !== 'agent') return null;
    const name = parts[1] ? decodeURIComponent(parts[1]) : '';
    return { kind: parts[0], name };
  }

  function buildCatalogHash(kind, name) {
    return `#/catalog/${kind}/${encodeURIComponent(name)}`;
  }

  function showTab(name, btn) {
    const pane = document.getElementById(name + '-pane');
    if (!pane) return;
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.remove('active'));
    document.querySelectorAll('.tab-btn').forEach(b => {
      b.classList.remove('active');
      b.setAttribute('aria-selected', 'false');
    });
    pane.classList.add('active');
    if (btn) {
      btn.classList.add('active');
      btn.setAttribute('aria-selected', 'true');
    } else {
      const b = document.querySelector(`.tab-btn[data-tab="${name}"]`);
      if (b) {
        b.classList.add('active');
        b.setAttribute('aria-selected', 'true');
      }
    }
    if (!window.ABT._suppressHashWrite && window.location.protocol !== 'file:') {
      window.location.hash = `#/${name}`;
    }
    if (name === 'agents' && window.__abtLineageActivate) window.__abtLineageActivate();
  }

  function getRouteSubpath() {
    const h = (window.location.hash || '').replace(/^#\/?/, '');
    const parts = h.split('/').filter(Boolean);
    if (parts.length >= 2) return decodeURIComponent(parts.slice(1).join('/'));
    return '';
  }

  function navigateHash(tab) {
    window.location.hash = `#/${tab}`;
    applyHashRoute();
  }

  // A truncated escape (`%`) makes decodeURIComponent throw further down; such a link is an unknown route.
  // The result must be used: the bundler drops a try block whose only statement is a discarded decode.
  function isWellFormedRoute(raw) {
    try { return decodeURIComponent(raw) !== null; } catch (_e) { return false; }
  }

  function applyHashRoute() {
    let raw = (window.location.hash || '').replace(/^#\/?/, '');
    if (!isWellFormedRoute(raw)) raw = '';
    const seg = raw.split('/').filter(Boolean);
    const tab = seg[0] || 'overview';
    const id = seg.length > 1 ? seg.slice(1).join('/') : '';
    let name = TAB_IDS.includes(tab) ? tab : (TAB_ALIASES[tab] || (tab === 'lineage' ? 'agents' : 'overview'));

    if (!TAB_IDS.includes(name)) name = 'overview';
    window.ABT._suppressHashWrite = true;
    try {
      showTab(name, document.querySelector(`.tab-btn[data-tab="${name}"]`));

      if (name === 'catalog' && id && window.selectBuildResource) {
        const route = parseCatalogRoute(id);
        if (route && route.name) {
          window.selectBuildResource(route.kind, route.name, { skipHash: true });
        }
      } else if (tab === 'contexts' && id && window.selectContextSidebar) {
        if (window.switchResourcesSubtab) window.switchResourcesSubtab('contexts');
        window.selectContextSidebar(decodeURIComponent(id.split('/')[0]), { skipHash: true });
      } else if ((name === 'resources' || tab === 'skills') && id && window.selectSkillSidebar) {
        if (window.switchResourcesSubtab) window.switchResourcesSubtab('skills');
        window.selectSkillSidebar(decodeURIComponent(id.split('/')[0]), { skipHash: true });
      } else if ((name === 'lifecycle' || tab === 'handlers') && id && window.selectHandlerSidebar) {
        window.selectHandlerSidebar(decodeURIComponent(id.split('/')[0]), { skipHash: true });
      } else if (tab === 'middleware' && id && window.selectMiddlewareSidebar) {
        if (window.switchIntegrationsSubtab) window.switchIntegrationsSubtab('middleware');
        window.selectMiddlewareSidebar(decodeURIComponent(id.split('/')[0]), { skipHash: true });
      } else if (tab === 'tools' && id && window.selectToolSidebar) {
        if (window.switchIntegrationsSubtab) window.switchIntegrationsSubtab('tools');
        window.selectToolSidebar(decodeURIComponent(id.split('/')[0]), { skipHash: true });
      } else if ((name === 'integrations' || tab === 'mcps') && id && window.selectMcpSidebar) {
        if (window.switchIntegrationsSubtab) window.switchIntegrationsSubtab('mcps');
        window.selectMcpSidebar(decodeURIComponent(id.split('/')[0]), { skipHash: true });
      }
    } finally {
      window.ABT._suppressHashWrite = false;
    }
  }

  window.showTab = showTab;
  window.navigateHash = navigateHash;
  window.applyHashRoute = applyHashRoute;
  window.getRouteSubpath = getRouteSubpath;
  window.ABT.buildCatalogHash = buildCatalogHash;
  window.ABT._suppressHashWrite = false;
})();
