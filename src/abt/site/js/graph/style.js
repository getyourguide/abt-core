/* Cytoscape stylesheet of the Lineage graph for one theme; colours come from palette.js. */

import { measureLabel } from './layout.js';
import { EDGE_COLORS, NODE_COLORS, themeName } from './palette.js';

// Shape and border of the kinds that differ from a plain rounded rectangle.
const NODE_SHAPE = {
  external: { 'border-style': 'dashed' },
  // Stop-sign octagon: the flow pauses here for a human decision.
  approval_gate: { shape: 'octagon' },
  // The glyph spliced into a conditional-edge group (`from:` with `conditions:`/`default:`): a flowchart
  // branch marker with no text of its own; the branch edges out of it carry the "why" via `edgeLabel`.
  decision: { shape: 'diamond', width: 16, height: 16, label: '' },
};

function nodeRule(kind, colors) {
  const { bg, border, text } = colors;
  return {
    selector: `node[nodeKind = "${kind}"]`,
    style: {
      'shape': 'round-rectangle',
      'background-color': bg,
      'border-color': border,
      'border-width': 2,
      ...(text ? { color: text } : {}),
      ...NODE_SHAPE[kind],
    },
  };
}

function edgeRule(selector, color, extra = {}) {
  return { selector, style: { ...extra, 'line-color': color, 'target-arrow-color': color } };
}

// Edges whose line is not solid: optional paths, and links to things outside the workflow's own flow.
const DASHED_EDGE_KINDS = new Set(['agent_routes', 'tool_to_agent', 'agent_uses_skill', 'agent_to_approval_gate']);

export function graphStyle(isLight) {
  const theme = themeName(isLight);
  const edge = EDGE_COLORS[theme];
  const { default: fallback, ...kinds } = NODE_COLORS;
  return [
    {
      selector: 'node',
      style: {
        'label': 'data(label)',
        'shape': 'round-rectangle',
        'width': node => measureLabel(node.data('label')),
        'height': 36,
        'text-valign': 'center',
        'text-halign': 'center',
        'background-color': fallback[theme].bg,
        'border-color': fallback[theme].border,
        'border-width': 1.5,
        'color': fallback[theme].text,
        'font-family': '"JetBrains Mono", monospace',
        'font-size': 11,
        'font-weight': 700,
        'overlay-opacity': 0,
      },
    },
    ...Object.entries(kinds).map(([kind, colors]) => nodeRule(kind, colors[theme])),
    { selector: 'node.selected', style: { 'border-width': 2.5 } },
    { selector: 'node.faded', style: { opacity: 0.2 } },
    {
      selector: 'edge',
      style: {
        'curve-style': 'bezier',
        'line-color': edge.line,
        'target-arrow-color': edge.line,
        'target-arrow-shape': 'vee',
        'width': 1.8,
        'arrow-scale': 1,
        'font-size': 8,
        'font-family': '"JetBrains Mono", monospace',
        'color': edge.label,
        'text-background-color': edge.labelBg,
        'text-background-opacity': 0.92,
        'text-background-padding': 3,
        'label': 'data(edgeLabel)',
      },
    },
    edgeRule('edge.connected', edge.connected, { 'width': 2.5, 'z-index': 5 }),
    { selector: 'edge.faded', style: { opacity: 0.08 } },
    {
      // Subagents render above their owner (positionSubagentsAboveOwners) — the arrowhead
      // moves to the source (owner) end so it still reads top-to-bottom: subagent -> owner.
      selector: 'edge[edgeKind = "agent_delegates"]',
      style: { 'target-arrow-shape': 'none', 'source-arrow-shape': 'vee', 'source-arrow-color': edge.line },
    },
    {
      // The generic 'edge.connected' rule above only recolors 'target-arrow-color' — a
      // delegation edge's arrowhead lives at the source end, so without this override its
      // arrowhead never gets the selection highlight color.
      selector: 'edge.connected[edgeKind = "agent_delegates"]',
      style: { 'source-arrow-color': edge.connected },
    },
    // The matched-condition branch out of a decision node is a plain edge (the expected path), labelled with
    // the condition that picked it.
    edgeRule('edge[branch = "condition"]', edge.line),
    // The `default:` fallback is dashed and muted: it only applies when nothing else matched.
    edgeRule('edge[branch = "default"]', edge.branchDefault, { 'line-style': 'dashed' }),
    ...Object.entries(edge.kinds).map(([kind, color]) =>
      edgeRule(`edge[edgeKind = "${kind}"]`, color, DASHED_EDGE_KINDS.has(kind) ? { 'line-style': 'dashed' } : {}),
    ),
  ];
}
