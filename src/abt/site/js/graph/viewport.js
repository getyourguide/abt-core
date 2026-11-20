/* Pan and zoom of the Lineage graph, behind the toolbar's fit / + / - buttons. */

import { graphState } from './state.js';

export function cyFit() {
  const cy = graphState.cy;
  if (!cy) return;
  cy.resize();

  let eles = cy.nodes(':visible');
  if (eles.empty()) eles = cy.nodes();

  // Calculate bounding box in model coordinates
  const bb = eles.boundingBox();
  if (bb.w === undefined || bb.h === undefined) return;

  const w = cy.width();
  const h = cy.height();
  const padding = 60;

  // Prevent infinite zoom if bounding box is tiny (e.g. single node)
  const bbW = Math.max(bb.w, 100);
  const bbH = Math.max(bb.h, 100);

  // Calculate target zoom
  const zoomW = (w - padding * 2) / bbW;
  const zoomH = (h - padding * 2) / bbH;
  let targetZoom = Math.min(zoomW, zoomH);

  // Constrain to configured min/max zoom
  targetZoom = Math.max(cy.minZoom(), Math.min(cy.maxZoom(), targetZoom));

  // Calculate center of the bounding box
  const cx = bb.x1 + bb.w / 2;
  const cyCenter = bb.y1 + bb.h / 2;

  // Manually animate zoom and pan to guarantee perfect centering
  // This bypasses any internal cy.fit() bugs related to high-DPI displays or layout caching
  cy.animate({
    zoom: targetZoom,
    pan: {
      x: w / 2 - cx * targetZoom,
      y: h / 2 - cyCenter * targetZoom
    },
    duration: 300,
    easing: 'ease-out'
  });
}

export function cyZoomIn() {
  const cy = graphState.cy;
  if (!cy) return;
  const w = cy.width();
  const h = cy.height();
  cy.zoom({
    level: cy.zoom() * 1.25,
    renderedPosition: { x: w / 2, y: h / 2 },
  });
}

export function cyZoomOut() {
  const cy = graphState.cy;
  if (!cy) return;
  const w = cy.width();
  const h = cy.height();
  cy.zoom({
    level: cy.zoom() * 0.8,
    renderedPosition: { x: w / 2, y: h / 2 },
  });
}
