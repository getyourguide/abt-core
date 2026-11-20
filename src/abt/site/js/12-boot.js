(function () {
  function switchGroupSubtab(attrKey, panelAttr, name, btn) {
    document.querySelectorAll(`[data-${panelAttr}]`).forEach(p => p.classList.remove('active'));
    document.querySelectorAll(`[data-${attrKey}]`).forEach(b => {
      b.classList.remove('active');
      b.setAttribute('aria-selected', 'false');
    });
    const panel = document.querySelector(`[data-${panelAttr}="${name}"]`);
    if (panel) panel.classList.add('active');
    const active = btn || document.querySelector(`[data-${attrKey}="${name}"]`);
    if (active) { active.classList.add('active'); active.setAttribute('aria-selected', 'true'); }
  }

  window.switchResourcesSubtab = function (name, btn) {
    switchGroupSubtab('resources-subtab', 'resources-subpanel', name, btn);
  };
  window.switchIntegrationsSubtab = function (name, btn) {
    switchGroupSubtab('integrations-subtab', 'integrations-subpanel', name, btn);
  };

  window.addEventListener('hashchange', window.applyHashRoute);
  // An empty or unknown hash lands on Overview; a shared link (e.g. #/catalog/agent/name) opens its view.
  window.applyHashRoute();
})();
