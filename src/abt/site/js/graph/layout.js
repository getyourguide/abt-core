/* Dagre layout of the Lineage graph: label sizing, the layout options, and the passes that run after a filter. */

import { graphState } from './state.js';

// Tight dagre spacing so lineage chains stay readable without constant
// scrolling/zooming — rankSep is the dominant driver of edge length between
// dependency columns.
const AGENTS_GRAPH_LAYOUT = {
  name: 'dagre',
  rankDir: 'LR',
  nodeSep: 40,
  rankSep: 70,
  edgeSep: 15,
  animate: false,
  padding: 40,
  nodeDimensionsIncludeLabels: true,
};

// Measure text width using a canvas for precise node sizing (replaces deprecated 'width: label')
const LABEL_FONT = '700 11px "JetBrains Mono"';
const labelCanvas = document.createElement('canvas');
const labelCtx = labelCanvas.getContext('2d');
if (labelCtx) {
  labelCtx.font = `${LABEL_FONT}, monospace`;
}
// Every layout pass and style evaluation asks for the width of every visible label, and the
// same few dozen labels repeat, so measuring each one once is enough.
const labelWidths = new Map();
export function measureLabel(text) {
  if (!labelCtx) {
    return 120;
  }
  let width = labelWidths.get(text);
  if (width === undefined) {
    width = labelCtx.measureText(text).width + 32; // 16px padding each side
    labelWidths.set(text, width);
  }
  return width;
}

// Canvas text measurement never triggers a font download, so widths measured before the label
// font is loaded would use the fallback font and stay wrong in the cache above.
export function whenLabelFontReady(callback) {
  if (!document.fonts || !document.fonts.load) {
    callback();
    return;
  }
  document.fonts.load(LABEL_FONT).then(callback, callback);
}

/**
 * Dagre lays the whole graph out left-to-right (`AGENTS_GRAPH_LAYOUT.rankDir`), which reads
 * naturally as workflow order but is backwards for a `subagents:` delegation edge — tool
 * delegation isn't a step in a left-to-right chain. Dagre has no per-edge rank direction, so
 * after every layout pass we pull each owner's subagents into their own row directly above it.
 *
 * Two things this must get right that a naive "offset by a fixed pixel amount" gets wrong:
 * - Spacing has to match dagre's own convention (`AGENTS_GRAPH_LAYOUT.nodeSep` = the gap dagre
 *   leaves between two nodes sharing a rank), not an unrelated made-up constant — otherwise
 *   subagents visually read as a different, inconsistent layout system bolted onto the graph.
 * - Sibling width has to be measured, not assumed — two subagents next to each other need
 *   `GAP` between their actual (variable-length) label boxes, or long names overlap.
 * A row that still collides with something is pushed up as one unit (never node-by-node —
 * staggering siblings vertically reads as broken alignment, not "avoiding a collision").
 *
 * Node overlap isn't the only failure mode: dagre stacks every node sharing a rank on the
 * *same x* (that's what "same rank" means in a left-to-right layout). Pushing a blocked
 * subagent further up moves the subagent node clear, but the straight delegation edge from
 * the owner still travels through that shared x-column — so it visually cuts straight through
 * whichever same-rank sibling ended up sitting between the owner and the subagent's new resting
 * spot, even though no two *nodes* overlap. Detected below as `blocksColumn` and fixed by
 * shifting the whole row sideways off that column, not just further away vertically.
 */
export function positionSubagentsAboveOwners() {
  const cy = graphState.cy;
  if (!cy) return;
  const NODE_H = 36;
  const GAP = AGENTS_GRAPH_LAYOUT.nodeSep; // same same-rank spacing dagre itself uses
  const ROW_STEP = NODE_H + GAP; // edge-to-edge gap between stacked rows, dagre-consistent

  const bySource = {};
  cy.edges('[edgeKind = "agent_delegates"]').forEach(edge => {
    const sourceId = edge.source().id();
    (bySource[sourceId] = bySource[sourceId] || []).push(edge.target());
  });
  const movingIds = new Set();
  Object.values(bySource).forEach(targets => targets.forEach(t => movingIds.add(t.id())));

  const boxOf = (node, pos) => {
    const p = pos || node.position();
    return { x: p.x, y: p.y, w: measureLabel(node.data('label')), h: NODE_H };
  };
  const overlaps = (a, b) =>
    Math.abs(a.x - b.x) < (a.w + b.w) / 2 + GAP / 2 && Math.abs(a.y - b.y) < (a.h + b.h) / 2 + GAP / 2;
  const blocksColumn = (box, colX, yFrom, yTo) => {
    const yMin = Math.min(yFrom, yTo);
    const yMax = Math.max(yFrom, yTo);
    return box.y > yMin && box.y < yMax && Math.abs(box.x - colX) < box.w / 2 + GAP / 2;
  };

  // Only nodes actually on screen are real obstacles — a hidden node's stale position (left
  // over from a previous layer/search filter's layout pass) isn't something a newly visible
  // subagent needs to dodge.
  const obstacles = [];
  cy.nodes(':visible').forEach(n => {
    if (!movingIds.has(n.id())) obstacles.push(boxOf(n));
  });

  const MAX_ATTEMPTS = 20;
  Object.entries(bySource).forEach(([sourceId, targets]) => {
    const source = cy.getElementById(sourceId);
    if (!source.length || source.hidden()) return;
    const visibleTargets = targets.filter(t => !t.hidden());
    if (!visibleTargets.length) return;
    const { x, y } = source.position();

    // Lay siblings out left-to-right by real measured width so any two neighbours are
    // exactly GAP apart, centred under the owner.
    const widths = visibleTargets.map(t => measureLabel(t.data('label')));
    const totalWidth = widths.reduce((sum, w) => sum + w, 0) + GAP * (widths.length - 1);

    let centerX = x;
    let rowY = y - ROW_STEP;
    const columnBlocker = obstacles.find(o => blocksColumn(o, centerX, y, rowY));
    if (columnBlocker) {
      const dir = Math.sign(centerX - columnBlocker.x) || 1;
      centerX = x + dir * (columnBlocker.w / 2 + totalWidth / 2 + GAP);
    }

    let cursor = centerX - totalWidth / 2;
    const xs = widths.map(w => {
      const cx = cursor + w / 2;
      cursor += w + GAP;
      return cx;
    });

    for (
      let attempt = 0;
      attempt < MAX_ATTEMPTS &&
      visibleTargets.some((_, i) => obstacles.some(o => overlaps(o, { x: xs[i], y: rowY, w: widths[i], h: NODE_H })));
      attempt += 1
    ) {
      rowY -= ROW_STEP;
    }

    visibleTargets.forEach((target, i) => {
      target.position({ x: xs[i], y: rowY });
      obstacles.push({ x: xs[i], y: rowY, w: widths[i], h: NODE_H });
    });
  });
}

// Ids of the elements the last dagre run covered; null until the first run and after a rebuild.
let laidOutKey = null;

/** Forget the last layout, so the next relayout runs even if the visible ids are the same. */
export function resetLayoutCache() {
  laidOutKey = null;
}

/**
 * Toggling layer visibility (or narrowing via search/tags) only hides/shows
 * elements — it never moves them. Positions were assigned by dagre while
 * accounting for every element, visible or not, so a hidden-by-default layer
 * (tools/mcps/contexts/etc., often the majority of nodes) leaves the
 * remaining visible nodes scattered across the space dagre reserved for it.
 * Re-run dagre scoped to just the elements still visible after any filter
 * change so positions reflect what's actually on screen.
 */
export function relayoutVisibleGraphElements() {
  const cy = graphState.cy;
  const visible = cy.elements(':visible');
  // Typing more of a name or re-ticking a layer often leaves the visible set unchanged, and
  // dagre would only reproduce the positions it already assigned to exactly these elements.
  const key = visible.map(el => el.id()).join('|');
  if (key === laidOutKey) return;
  laidOutKey = key;
  if (visible.empty()) return;
  // fit:false — cytoscape-dagre auto-fits/pans the viewport by default, which would
  // make the graph jump on every keystroke in the search box or layer-toggle click.
  // Only explicit user actions (the Fit button, tab activation) should move the viewport.
  visible.layout({ ...AGENTS_GRAPH_LAYOUT, fit: false }).run();
}
