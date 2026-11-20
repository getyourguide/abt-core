/* Lineage tab: builds the Cytoscape graph on the first visit and wires its controls.
 * The graph's pieces live in ./graph/: elements (data -> nodes/edges), palette (every colour), style and theme,
 * layout, filter and layers (what is shown), detail-panel (selection) and viewport (pan/zoom). */
import { cytoscape } from './vendor.js';
import { closeDetailPanel, highlightConnected, openDetailPanel } from './graph/detail-panel.js';
import { buildGraphElements } from './graph/elements.js';
import { applyCombinedGraphFilter, applySearchSelector, clearGraphSearch, updateSearchHint } from './graph/filter.js';
import { applyAgentLayers, bindLayerToggles, syncLayerCheckboxes } from './graph/layers.js';
import { positionSubagentsAboveOwners, resetLayoutCache, whenLabelFontReady } from './graph/layout.js';
import { graphState } from './graph/state.js';
import { graphStyle } from './graph/style.js';
import { applyGraphTheme, applyLegendColors } from './graph/theme.js';
import { cyFit, cyZoomIn, cyZoomOut } from './graph/viewport.js';
import { initWorkflowPicker } from './graph/workflow-picker.js';

const { DATA, AGENT_BY_NAME, CONTEXT_BY_NAME, escapeHtml } = window.ABT;

// The legend is in the page from the start, before the graph exists; the theme toggle recolours it from here on.
applyLegendColors(document.body.classList.contains('light-theme'));

// Which single workflow the Lineage graph currently renders — full multi-workflow lineage
// isn't useful to a viewer who only cares about their own workflow, so the graph always
// scopes to exactly one (see resolveLineageWorkflow for fallback when this is stale/unset).
window.ABT.selectedLineageWorkflow = window.ABT.recall('abt.lineage.workflow', null);

function resolveLineageWorkflow(names) {
  const selected = window.ABT.selectedLineageWorkflow;
  if (selected && names.includes(selected)) return selected;
  return names.length ? names.slice().sort()[0] : null;
}

function renderEmptyGraphState(msg) {
  const el = document.getElementById('graph-container');
  el.innerHTML = `<div style="display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-family:'JetBrains Mono',monospace;font-size:11px">${escapeHtml(msg)}</div>`;
}

function applyWorkflowFilterGraph() {
  const picker = document.getElementById('graph-workflow-filter');
  const name = (picker?.value || '').trim();
  // The picker is free text, so a partial or unknown name must not switch the graph: put back the
  // workflow that is shown.
  if (!(DATA.workflows || []).some(p => p.name === name)) {
    if (picker) picker.value = window.ABT.selectedLineageWorkflow || '';
    return;
  }
  const search = document.getElementById('graph-search-input');
  const searchIsName = !!search && search.value.trim().toLowerCase() === name.toLowerCase();
  if (name === window.ABT.selectedLineageWorkflow) {
    // Rebuilding would reset the view and close the detail panel, so only the search is touched.
    if (searchIsName) {
      search.value = '';
      applyCombinedGraphFilter();
    }
    return;
  }
  // The no-match hint tells users to pick a workflow named in the resource search. That name would still
  // hide every node of the new graph, so clear it; any other search is kept.
  if (searchIsName) search.value = '';
  window.ABT.selectedLineageWorkflow = name;
  window.ABT.persist('abt.lineage.workflow', name);
  closeDetailPanel();
  rebuildAgentsCy();
}

function rebuildAgentsCy() {
  const cy = graphState.cy;
  if (!cy) return;
  const els = buildGraphElements(window.ABT.selectedLineageWorkflow);
  cy.elements().remove();
  cy.add(els);
  // The new elements have no positions yet; applyAgentLayers lays out whatever ends up visible.
  resetLayoutCache();
  applyAgentLayers();
  cyFit();
}

function bindNodeEvents(cy) {
  // Re-pull subagents above their owner after every dagre pass — initial layout, filter-driven
  // relayout (relayoutVisibleGraphElements), and full rebuild (rebuildAgentsCy) all fire
  // 'layoutstop', so one listener here covers every future layout run on this instance.
  cy.on('layoutstop', () => positionSubagentsAboveOwners());

  // Navigator is initialized lazily on first lineage tab activation (see window.__abtLineageActivate).
  // This avoids a zero-dimension canvas when the tab is hidden at page load.

  const tipEl = document.getElementById('graph-tooltip');
  cy.on('mouseover', 'node', evt => {
    const n = evt.target;
    const id = n.id();
    let desc = '';
    if (id.startsWith('agent:')) {
      const ag = AGENT_BY_NAME[id.slice('agent:'.length)];
      desc = (ag && ag.description) ? String(ag.description).slice(0, 200) : '';
    } else if (id.startsWith('context:')) {
      const c = CONTEXT_BY_NAME[id.slice('context:'.length)];
      desc = c ? String(c.source || '') : '';
    }
    if (tipEl && desc) {
      tipEl.textContent = desc + (desc.length >= 200 ? '…' : '');
      tipEl.hidden = false;
      tipEl.style.left = `${evt.renderedPosition.x + 12}px`;
      tipEl.style.top = `${evt.renderedPosition.y + 12}px`;
    }
  });
  cy.on('mouseout', 'node', () => {
    if (tipEl) tipEl.hidden = true;
  });

  cy.on('tap', 'node', evt => {
    const node = evt.target;
    window.ABT.lineageSelectedNode = node.id();
    highlightConnected(node);
    openDetailPanel(node.id());
  });

  cy.on('tap', evt => {
    if (evt.target === cy) {
      closeDetailPanel();
    }
  });
}

function bindSearchInput() {
  const searchInput = document.getElementById('graph-search-input');
  if (!searchInput) return;
  searchInput.addEventListener('input', e => applySearchSelector(e.target.value));
  searchInput.addEventListener('keydown', e => { if (e.key === 'Escape') clearGraphSearch(); });
}

function initAgentsGraph() {
  const graphEl = document.getElementById('cy');
  if (!graphEl) return;
  syncLayerCheckboxes();

  const workflowNames = [...new Set((DATA.workflows || []).map(p => p.name))].sort();
  const selectedWorkflow = resolveLineageWorkflow(workflowNames);
  window.ABT.selectedLineageWorkflow = selectedWorkflow;
  initWorkflowPicker(workflowNames, applyWorkflowFilterGraph);

  const elements = buildGraphElements(selectedWorkflow);
  if (!elements.length) {
    renderEmptyGraphState('No agents belong to a workflow (workflows/*.yaml) yet.');
    return;
  }
  // A pre-set window.cytoscape lets the jsdom tests swap in a test double.
  const cy = (window.cytoscape || cytoscape)({
    container: graphEl,
    elements,
    minZoom: 0.15,
    maxZoom: 3,
    // No layout here: applyAgentLayers below lays out the visible elements once.
    style: graphStyle(document.body.classList.contains('light-theme')),
  });
  graphState.cy = cy;

  bindNodeEvents(cy);
  applyAgentLayers();
  updateSearchHint();
  bindSearchInput();
  bindLayerToggles();
}

// The graph is built on the first visit to Lineage: at page load #cy sits in a hidden pane with
// no size, so building then wastes a layout and needs a second fit once the pane is shown.
let lineageState = 'idle'; // idle → pending (waiting for the label font) → ready

function fitLineageWhenShown() {
  const cy = graphState.cy;
  if (!cy) return;
  requestAnimationFrame(() => {
    cy.resize();
    cyFit();
    if (document.body.classList.contains('light-theme')) applyGraphTheme(true);
  });
}

// Called by showTab when switching to the lineage tab.
window.__abtLineageActivate = function () {
  if (lineageState === 'pending') return;
  if (lineageState === 'ready') {
    fitLineageWhenShown();
    return;
  }
  lineageState = 'pending';
  whenLabelFontReady(() => {
    initAgentsGraph();
    lineageState = 'ready';
    // Keep Cytoscape in sync when the #cy container is resized (e.g. detail panel open/close).
    const cyEl = document.getElementById('cy');
    const cy = graphState.cy;
    if (typeof ResizeObserver !== 'undefined' && cyEl && cy) {
      new ResizeObserver(() => cy.resize()).observe(cyEl);
    }
    fitLineageWhenShown();
  });
};

// Entry points the page's inline handlers and the other tabs call (document.html, 04-router.js, 09-theme.js).
window.__abtUpdateCyTheme = applyGraphTheme;
window.clearGraphSearch = clearGraphSearch;
window.applyWorkflowFilterGraph = applyWorkflowFilterGraph;
window.applyCombinedGraphFilter = applyCombinedGraphFilter;
window.cyFit = cyFit;
window.cyZoomIn = cyZoomIn;
window.cyZoomOut = cyZoomOut;
window.closeDetailPanel = closeDetailPanel;
