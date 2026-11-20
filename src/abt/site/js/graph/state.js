/**
 * State the Lineage graph modules share. `cy` is the one Cytoscape instance behind the tab:
 * `null` until the tab is first opened (see `__abtLineageActivate` in ../05-graph.js).
 */
export const graphState = { cy: null };
