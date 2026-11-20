(function () {
  window.ABT = window.ABT || {};
  const DATA = window.ABT.DATA;
  const { escapeHtml } = window.ABT;
// ── OVERVIEW ───────────────────────────────────────────────────────────────
function initOverview() {
  const t = document.getElementById('overview-project-name');
  if (t) t.textContent = DATA.project_name || 'abt project';
  const g = document.getElementById('overview-generated-at');
  if (g) g.textContent = DATA.generated_at || '—';

  const stats = document.getElementById('overview-stats');
  if (!stats) return;
  const agents = (DATA.agents || []).length;
  const workflows = (DATA.workflows || []).length;
  const skills = (DATA.skills || []).length;
  const ctx = (DATA.contexts || []).length;
  const handlers = (DATA.handlers || []).length;
  const tools = (DATA.mcps || []).length + (DATA.python_tools || []).length;
  const tst = DATA.test_case_total != null ? DATA.test_case_total : 0;
  const cell = (n, l) => `<div class="stat-card"><span class="stat-num">${n}</span><span class="stat-lbl">${escapeHtml(l)}</span></div>`;
  stats.innerHTML = `<div class="stat-grid">${cell(agents, 'Agents')}${cell(workflows, 'Workflows')}${cell(skills, 'Skills')}${cell(ctx, 'Context')}${cell(handlers, 'Handlers')}${cell(tools, 'Tools')}${cell(tst, 'Test definitions')}</div>`;

}
initOverview();

})();
