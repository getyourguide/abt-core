(function () {
  window.ABT = window.ABT || {};
const DATA = (typeof window !== 'undefined' && window.__ABT_DOCS_DATA__ != null)
  ? window.__ABT_DOCS_DATA__
  : {};

(function initGlobalGeneratedAt() {
  const el = document.getElementById('global-generated-at');
  if (el) el.textContent = DATA.generated_at || '—';
})();

(function initGlobalBuild() {
  const el = document.getElementById('global-build');
  if (!el) return;
  const meta = document.querySelector('meta[name="abt-docs-build"]');
  el.textContent = `abt ${DATA.abt_version || '?'} · ${(meta && meta.content) || '?'}`;
})();

  function persist(key, val) { try { localStorage.setItem(key, JSON.stringify(val)); } catch (_e) {} }
  function recall(key, fallback) { try { const v = localStorage.getItem(key); return v != null ? JSON.parse(v) : fallback; } catch (_e) { return fallback; } }

  window.ABT.DATA = DATA;
  window.ABT.persist = persist;
  window.ABT.recall = recall;
})();
