(function () {
  window.ABT = window.ABT || {};
  const DATA = window.ABT.DATA;
  const { escapeHtml } = window.ABT;
// ── COMMAND PALETTE ───────────────────────────────────────────────────────
function openPalette() {
  const p = document.getElementById('command-palette');
  if (!p) return;
  p.hidden = false;
  const inp = document.getElementById('palette-input');
  if (inp) {
    inp.value = '';
    refreshPaletteResults('');
    inp.focus();
  }
}
function closePalette() {
  const p = document.getElementById('command-palette');
  if (p) p.hidden = true;
}
function refreshPaletteResults(q) {
  const ul = document.getElementById('palette-results');
  if (!ul) return;
  const items = [];
  (DATA.agents || []).forEach(a => items.push({ label: `Agent · ${a.name}`, tab: 'catalog', kind: 'agent', id: a.name }));
  (DATA.workflows || []).forEach(p => items.push({ label: `Workflow · ${p.name}`, tab: 'catalog', kind: 'workflow', id: p.name }));
  (DATA.skills || []).forEach(s => items.push({ label: `Skill · ${s.name}`, tab: 'resources', subtab: 'skills', id: s.name }));
  (DATA.contexts || []).forEach(c => items.push({ label: `Context · ${c.name}`, tab: 'resources', subtab: 'contexts', id: c.name }));
  (DATA.handlers || []).forEach(h => items.push({ label: `Handler · ${h.class_name}`, tab: 'lifecycle', id: h.class_name }));
  (DATA.mcps || []).forEach(m => items.push({ label: `MCP · ${m.name}`, tab: 'integrations', subtab: 'mcps', id: m.name }));
  (DATA.python_tools || []).forEach(t => items.push({ label: `Tool · ${t.name || t.tool_name || ''}`, tab: 'integrations', subtab: 'tools', id: t.name || t.tool_name || '' }));
  (DATA.middleware || []).forEach(mw => items.push({ label: `Middleware · ${mw.class_name || mw.name || ''}`, tab: 'integrations', subtab: 'middleware', id: mw.class_name || mw.name || '' }));
  const qq = (q || '').toLowerCase().trim();
  const filtered = !qq ? items : items.filter(i => i.label.toLowerCase().includes(qq));
  ul.innerHTML = filtered.slice(0, 80).map(i =>
    `<li class="palette-item" role="option" tabindex="0" data-tab="${escapeHtml(i.tab)}" data-id="${escapeHtml(i.id)}"${i.kind ? ` data-kind="${escapeHtml(i.kind)}"` : ''}${i.subtab ? ` data-subtab="${escapeHtml(i.subtab)}"` : ''}>${escapeHtml(i.label)}</li>`,
  ).join('');
  ul.querySelectorAll('.palette-item').forEach(li => {
    li.addEventListener('click', () => runPalettePick(li.dataset.tab, li.dataset.id, li.dataset.kind, li.dataset.subtab));
    li.addEventListener('keydown', e => {
      if (e.key === 'Enter') runPalettePick(li.dataset.tab, li.dataset.id, li.dataset.kind, li.dataset.subtab);
    });
  });
}
function runPalettePick(tab, id, kind, subtab) {
  closePalette();
  window.ABT._suppressHashWrite = true;
  window.showTab(tab, document.querySelector(`.tab-btn[data-tab="${tab}"]`));
  if (subtab) {
    if (tab === 'resources' && window.switchResourcesSubtab) window.switchResourcesSubtab(subtab);
    if (tab === 'integrations' && window.switchIntegrationsSubtab) window.switchIntegrationsSubtab(subtab);
  }
  if (tab === 'catalog' && id && window.selectBuildResource) {
    window.selectBuildResource(kind || 'workflow', id, { skipHash: true });
  }
  if (subtab === 'skills' && id && window.selectSkillSidebar) window.selectSkillSidebar(id, { skipHash: true });
  if (subtab === 'contexts' && id && window.selectContextSidebar) window.selectContextSidebar(id, { skipHash: true });
  if (tab === 'lifecycle' && id && window.selectHandlerSidebar) window.selectHandlerSidebar(id, { skipHash: true });
  if (subtab === 'mcps' && id && window.selectMcpSidebar) window.selectMcpSidebar(id, { skipHash: true });
  if (subtab === 'tools' && id && window.selectToolSidebar) window.selectToolSidebar(id, { skipHash: true });
  if (subtab === 'middleware' && id && window.selectMiddlewareSidebar) window.selectMiddlewareSidebar(id, { skipHash: true });
  if (window.location.protocol !== 'file:') {
    if (tab === 'catalog' && id && window.ABT.buildCatalogHash) {
      window.location.hash = window.ABT.buildCatalogHash(kind || 'workflow', id);
    } else {
      window.location.hash = id ? `#/${tab}/${encodeURIComponent(id)}` : `#/${tab}`;
    }
  }
  window.ABT._suppressHashWrite = false;
}
function initPalette() {
  document.getElementById('palette-trigger')?.addEventListener('click', openPalette);
  document.getElementById('palette-input')?.addEventListener('input', e => refreshPaletteResults(e.target.value));
  document.addEventListener('keydown', e => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
      e.preventDefault();
      openPalette();
    }
    if (e.key === 'Escape') closePalette();
  });
}
initPalette();

  window.openPalette = openPalette;
  window.closePalette = closePalette;
})();
