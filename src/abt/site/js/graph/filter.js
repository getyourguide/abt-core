/* Which Lineage graph nodes are shown: the layer checkboxes plus the search box. */

import { relayoutVisibleGraphElements } from './layout.js';
import { isEmptyFilter, parseSearchQuery, tagPatternMatchesNodeTags } from './selector.js';
import { graphState } from './state.js';

export function updateSearchHint() {
  const cy = graphState.cy;
  if (!cy) return;
  const total = cy.nodes().length;
  const visible = cy.nodes(':visible').length;
  const hint = document.getElementById('graph-search-hint');
  if (hint) hint.textContent = visible === total ? `${total} resources` : `${visible} / ${total}`;
}

// An empty canvas needs a reason: either the query matches nothing, or its matches sit in layers
// that are switched off. Only the filter knows which, so the banner is driven from there.
function renderSearchStatus(message, { error = false } = {}) {
  const el = document.getElementById('graph-no-match');
  if (!el) return;
  el.hidden = !message;
  el.classList.toggle('is-error', error);
  // The element is a live region: rewriting identical text would make screen readers repeat it.
  if (message && el.textContent !== message) el.textContent = message;
}

// Workflows are not nodes, so typing one here matches nothing; the picker beside this box is what switches to it.
function workflowHint(query) {
  const typed = query.toLowerCase();
  const selected = window.ABT.selectedLineageWorkflow;
  const match = (window.ABT.DATA.workflows || []).find(p => p.name.toLowerCase() === typed && p.name !== selected);
  return match ? `. Pick the "${match.name}" workflow in the workflow dropdown to show its graph` : '';
}

function emptyResultMessage(query, matched, shown) {
  if (shown > 0) return null;
  if (matched === 0) return `No resources match "${query}"${workflowHint(query)}`;
  return `"${query}" matches ${matched} resource${matched === 1 ? '' : 's'}, all hidden by the unchecked layers`;
}

// One dagre run per typing pause instead of one per keystroke.
const SEARCH_DEBOUNCE_MS = 150;
let searchTimer = null;

export function applySearchSelector(raw) {
  const cy = graphState.cy;
  if (!cy) return;
  const clearBtn = document.getElementById('graph-search-clear');
  if (clearBtn) clearBtn.classList.toggle('visible', raw.trim().length > 0);
  clearTimeout(searchTimer);
  searchTimer = setTimeout(applyCombinedGraphFilter, SEARCH_DEBOUNCE_MS);
}

/** Node/edge `layer` data value → whether that layer's checkbox is on (`core` is always shown). */
function activeLayers() {
  const L = window.ABT.agentLineageLayers;
  return {
    core: true, context: L.context, mcp: L.mcp, tools: L.tools, skill: L.skills,
    sources: L.sources, exposures: L.exposures, triggers: L.triggers, approvals: L.approvals,
    subagents: L.subagents,
  };
}

// The seeds plus the nodes `levels` hops away in `direction` ('in' = what feeds them, 'out' = what they feed).
function reach(cy, seeds, direction, levels) {
  let visited = seeds;
  let frontier = seeds;
  for (let hop = 0; frontier.length && (levels === null || hop < levels); hop += 1) {
    let next = cy.collection();
    frontier.forEach(node => {
      const step = direction === 'in' ? node.incomers().nodes() : node.outgoers().nodes();
      next = next.union(step.difference(visited));
    });
    visited = visited.union(next);
    frontier = next;
  }
  return visited;
}

function matchTerm(cy, term) {
  if (term.type === 'tag') return cy.nodes().filter(n => tagPatternMatchesNodeTags(n.data('tags'), term.pattern));
  if (term.type === 'kind') return cy.nodes().filter(n => !term.kind || n.data('nodeKind') === term.kind);
  const needle = term.name.toLowerCase();
  const seeds = cy.nodes().filter(n => n.data('label').toLowerCase().includes(needle));
  let found = seeds;
  if (term.up) found = found.union(reach(cy, seeds, 'in', term.up.levels));
  if (term.down) found = found.union(reach(cy, seeds, 'out', term.down.levels));
  return found;
}

function matchQuery(cy, { include, exclude }) {
  let matched = include.length ? cy.collection() : cy.nodes();
  include.forEach(term => { matched = matched.union(matchTerm(cy, term)); });
  exclude.filter(term => !isEmptyFilter(term)).forEach(term => { matched = matched.difference(matchTerm(cy, term)); });
  return matched;
}

// The reason sits in the banner (a live region), and the box is flagged so it is not only a colour.
function setInvalid(message) {
  const input = document.getElementById('graph-search-input');
  if (input) input.setAttribute('aria-invalid', message ? 'true' : 'false');
  document.getElementById('graph-search-bar')?.classList.toggle('invalid', !!message);
  renderSearchStatus(message, { error: !!message });
}

// The last query that could be read. While the box holds one that cannot, it stays in force, so a layer toggle
// still redraws what the user was looking at.
let lastReadable = null;

export function applyCombinedGraphFilter() {
  const cy = graphState.cy;
  if (!cy) return;
  clearTimeout(searchTimer);
  const q = (document.getElementById('graph-search-input')?.value || '').trim();

  const clearBtn = document.getElementById('graph-search-clear');
  if (clearBtn) clearBtn.classList.toggle('visible', q.length > 0);

  const parsed = q ? parseSearchQuery(q) : null;
  if (!parsed) lastReadable = null;
  else if (!parsed.error) lastReadable = parsed;
  const error = parsed?.error || null;
  setInvalid(error);

  if (!lastReadable) {
    cy.batch(() => {
      const layerActive = activeLayers();
      cy.elements().forEach(el => {
        const layer = el.data('layer') || 'core';
        if (layerActive[layer]) el.show(); else el.hide();
      });
      cy.elements().removeClass('faded');
    });
    relayoutVisibleGraphElements();
    updateSearchHint();
    return;
  }

  const nameMatched = matchQuery(cy, lastReadable);
  const layerActive = activeLayers();
  const visibleNodes = nameMatched.filter(n => layerActive[n.data('layer') || 'core']);

  cy.batch(() => {
    cy.elements().hide();
    visibleNodes.show();
    cy.edges().filter(e => !e.source().hidden() && !e.target().hidden()).show();
  });
  relayoutVisibleGraphElements();
  updateSearchHint();
  // The reason an unreadable query gives stays in the banner.
  if (!error) renderSearchStatus(emptyResultMessage(q, nameMatched.length, visibleNodes.length));
}

export function clearGraphSearch() {
  const inp = document.getElementById('graph-search-input');
  if (inp) { inp.value = ''; inp.focus(); }
  applyCombinedGraphFilter();
}
