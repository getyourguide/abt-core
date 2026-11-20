/* Recolours the Lineage graph and its legend for light and dark mode (called by the theme toggle, see 09-theme.js). */

import { NODE_COLORS, themeName } from './palette.js';
import { graphState } from './state.js';
import { graphStyle } from './style.js';

// Swatches are named `mode-<nodeKind>`; the colours come from the same table as the nodes they describe.
export function applyLegendColors(isLight) {
  document.querySelectorAll('.legend-swatch').forEach(swatch => {
    const mode = [...swatch.classList].find(c => c.startsWith('mode-'));
    const colors = mode && NODE_COLORS[mode.slice('mode-'.length)];
    if (!colors) return;
    const { bg, border } = colors[themeName(isLight)];
    swatch.style.backgroundColor = bg;
    swatch.style.borderColor = border;
  });
}

export function applyGraphTheme(isLight) {
  applyLegendColors(isLight);
  const cy = graphState.cy;
  // Replacing the stylesheet (instead of appending rules) keeps it the same size however often the theme flips.
  if (cy) cy.style(graphStyle(isLight));
}
