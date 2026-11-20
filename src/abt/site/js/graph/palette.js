/* Every colour of the Lineage graph, per theme: the Cytoscape stylesheet (style.js), the theme switch and the
 * legend swatches (theme.js) all read this table, so a kind has one colour wherever it appears. */

// Dark fills carry a light label; light fills a dark one, so each entry is {bg, border, text}.
export const NODE_COLORS = {
  default: {
    dark: { bg: '#252b3b', border: '#3d4b6b', text: '#8fa3c8' },
    light: { bg: '#e9edf5', border: '#8d9ab5', text: '#3f4a63' },
  },
  agent: {
    dark: { bg: '#002b3d', border: '#4dd0e1', text: '#4dd0e1' },
    light: { bg: '#d8f4f8', border: '#0097a7', text: '#005f6e' },
  },
  subagent: {
    dark: { bg: '#0f2238', border: '#267BD1', text: '#267BD1' },
    light: { bg: '#ddeeff', border: '#1a6bbf', text: '#1a6bbf' },
  },
  external: {
    dark: { bg: '#2d1a1a', border: '#e57373', text: '#ef9a9a' },
    light: { bg: '#fdeaea', border: '#c62828', text: '#b71c1c' },
  },
  context: {
    dark: { bg: '#1a1528', border: '#9b8dff', text: '#c4baff' },
    light: { bg: '#ede9ff', border: '#7c5cc7', text: '#5c4dc9' },
  },
  mcp: {
    dark: { bg: '#2a0028', border: '#e91e8f', text: '#e91e8f' },
    light: { bg: '#fce4f7', border: '#ad1257', text: '#880e4f' },
  },
  tool: {
    dark: { bg: '#2a0000', border: '#ef5350', text: '#ef9a9a' },
    light: { bg: '#ffebee', border: '#c62828', text: '#b71c1c' },
  },
  skill: {
    dark: { bg: '#1a2a0a', border: '#7ec87e', text: '#7ec87e' },
    light: { bg: '#e8f5e9', border: '#43a047', text: '#2e7d32' },
  },
  source: {
    dark: { bg: '#0a2e1a', border: '#2ea043', text: '#2ea043' },
    light: { bg: '#e3f6e8', border: '#1a7f37', text: '#1a7f37' },
  },
  exposure: {
    dark: { bg: '#2a1500', border: '#e67e22', text: '#e67e22' },
    light: { bg: '#fff0e0', border: '#c25e00', text: '#a04b00' },
  },
  prompt: {
    dark: { bg: '#2a0a2a', border: '#ab47bc', text: '#ce93d8' },
    light: { bg: '#f6e5fa', border: '#8e24aa', text: '#6a1b9a' },
  },
  trigger: {
    dark: { bg: '#1e1b3a', border: '#818cf8', text: '#818cf8' },
    light: { bg: '#e8e9ff', border: '#4f46e5', text: '#3730a3' },
  },
  approval_gate: {
    dark: { bg: '#2a0a0a', border: '#ef4444', text: '#ef4444' },
    light: { bg: '#ffe5e5', border: '#d32f2f', text: '#b71c1c' },
  },
  // A glyph without a label.
  decision: {
    dark: { bg: '#3a2f1a', border: '#d99a4e' },
    light: { bg: '#fff1d6', border: '#b9770e' },
  },
};

// `kinds` is keyed by the edge's `edgeKind` data; every line must stay visible (3:1) on its canvas, which is
// #0e1117 in dark mode and #e8ebf2 in light mode (styles.css).
export const EDGE_COLORS = {
  dark: {
    line: '#4b5f8f', connected: '#6b5fc7', label: '#8b92a8', labelBg: '#0e1117', branchDefault: '#7d8aa8',
    kinds: {
      agent_routes: '#d99a4e', context_to_agent: '#7e6bbd', mcp_to_agent: '#c2185b', tool_to_agent: '#ef5350',
      agent_uses_skill: '#5a8a5a', source_to_agent: '#2ea043', agent_to_exposure: '#e67e22',
      trigger_to_agent: '#818cf8', agent_to_approval_gate: '#ef4444',
    },
  },
  light: {
    line: '#3a5080', connected: '#4d3fbf', label: '#1a1d26', labelBg: '#e4eaf2', branchDefault: '#5b6a8c',
    kinds: {
      agent_routes: '#a8690b', context_to_agent: '#5040a0', mcp_to_agent: '#ad1257', tool_to_agent: '#c62828',
      agent_uses_skill: '#2e7d32', source_to_agent: '#1a7f37', agent_to_exposure: '#c25e00',
      trigger_to_agent: '#4f46e5', agent_to_approval_gate: '#d32f2f',
    },
  },
};

export const themeName = isLight => (isLight ? 'light' : 'dark');
