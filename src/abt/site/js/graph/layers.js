/* The Lineage graph's layer toggles: the checkboxes, the legend items they hide, and their persisted state. */

import { applyCombinedGraphFilter } from './filter.js';
import { graphState } from './state.js';

window.ABT.agentLineageLayers = window.ABT.recall('abt.lineage.agent-layers', {
  context: false, mcp: false, tools: false, skills: false,
  sources: false, exposures: false, triggers: false, approvals: false,
  // Subagents default ON (unlike the other opt-in layers above) — they're core delegation
  // relationships, not supplementary annotations; this toggle is for decluttering, not discovery.
  subagents: true,
});

/** `key` is the property of `window.ABT.agentLineageLayers`, the `ag-layer-<key>` checkbox id and the
 * `legend-item-<legend>` class of the legend entry that is hidden while the layer is off. */
const LAYER_CONTROLS = [
  { key: 'context', legend: 'context' },
  { key: 'mcp', legend: 'mcp' },
  { key: 'tools', legend: 'tool' },
  { key: 'skills', legend: 'skill' },
  { key: 'sources', legend: 'source' },
  { key: 'exposures', legend: 'exposure' },
  { key: 'triggers', legend: 'trigger' },
  { key: 'approvals', legend: 'approval' },
  { key: 'subagents', legend: 'subagent' },
];

/** Tick each checkbox to match the persisted layer state. */
export function syncLayerCheckboxes() {
  const L = window.ABT.agentLineageLayers;
  LAYER_CONTROLS.forEach(({ key }) => {
    const checkbox = document.getElementById(`ag-layer-${key}`);
    if (checkbox) checkbox.checked = L[key];
  });
}

export function applyAgentLayers() {
  if (!graphState.cy) return;
  const L = window.ABT.agentLineageLayers;
  applyCombinedGraphFilter();
  LAYER_CONTROLS.forEach(({ key, legend }) => {
    const item = document.querySelector(`.legend-item-${legend}`);
    if (item) item.hidden = !L[key];
  });
}

/** Each layer is independently selectable, not bundled behind one "I/O" checkbox. */
export function bindLayerToggles() {
  LAYER_CONTROLS.forEach(({ key }) => {
    document.getElementById(`ag-layer-${key}`)?.addEventListener('change', () => {
      window.ABT.agentLineageLayers = Object.fromEntries(
        LAYER_CONTROLS.map(({ key: k }) => [k, !!document.getElementById(`ag-layer-${k}`)?.checked]),
      );
      window.ABT.persist('abt.lineage.agent-layers', window.ABT.agentLineageLayers);
      applyAgentLayers();
    });
  });
}
