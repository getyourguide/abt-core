(function () {
// ── THEME ─────────────────────────────────────────────────────────────────
const ABT_THEME_KEY = 'abt-docs-theme';
function initTheme() {
  function syncHljsTheme(isLight) {
    const dark = document.getElementById('hljs-dark');
    const light = document.getElementById('hljs-light');
    if (dark) dark.disabled = isLight;
    if (light) light.disabled = !isLight;
  }

  function applyTheme(isLight) {
    if (isLight) document.body.classList.add('light-theme');
    else document.body.classList.remove('light-theme');
    syncHljsTheme(isLight);
    if (window.__abtUpdateCyTheme) window.__abtUpdateCyTheme(isLight);
    if (window.__abtUpdateCyWorkflowTheme) window.__abtUpdateCyWorkflowTheme(isLight);
  }

  let stored = null;
  try { stored = localStorage.getItem(ABT_THEME_KEY); } catch (_e) {}

  if (stored === 'light') {
    applyTheme(true);
  } else if (!stored && window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches) {
    applyTheme(true);
  }

  if (window.matchMedia) {
    window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', e => {
      let pref = null;
      try { pref = localStorage.getItem(ABT_THEME_KEY); } catch (_e) {}
      if (!pref) applyTheme(e.matches);
    });
  }

  document.getElementById('theme-toggle')?.addEventListener('click', () => {
    document.body.classList.toggle('light-theme');
    const isLight = document.body.classList.contains('light-theme');
    applyTheme(isLight);
    try {
      localStorage.setItem(ABT_THEME_KEY, isLight ? 'light' : 'dark');
    } catch (_e) { /* ignore */ }
  });
}
initTheme();

})();
