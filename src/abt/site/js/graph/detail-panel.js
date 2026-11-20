/* The Lineage graph's selection: the highlighted neighbourhood and the side panel describing the node. */

import { workflowNodeByName } from './elements.js';
import { graphState } from './state.js';

const { DATA, AGENT_BY_NAME, CONTEXT_BY_NAME, escapeHtml, promptMarkdownBlock, renderAgent } = window.ABT;

export function highlightConnected(node) {
  const cy = graphState.cy;
  if (!cy || !node) return;
  cy.elements().removeClass('selected connected faded');
  node.addClass('selected');
  node.connectedEdges().addClass('connected');
  cy.elements().not(node.closedNeighborhood()).addClass('faded');
}

/** Side panel body for a context resource (aligned with Context tab). */
function renderContextLineageDetail(c) {
  const prov = (c.provider || 'local').toUpperCase();
  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(c.name)}</h1>
      <div class="agent-meta">
        <div class="meta-row">resource &nbsp;<em>CONTEXT</em></div>
        <div class="meta-row">provider &nbsp;<em>${escapeHtml(prov)}</em></div>
      </div>
    </div>
    <div class="section"><div class="section-title">Source</div>
      <p class="catalogue-description-text">${escapeHtml(c.source || '—')}</p>
    </div>
    ${c.content_preview ? `<div class="section"><div class="section-title">Preview</div>${promptMarkdownBlock('Content preview', c.content_preview)}</div>` : ''}
  </div>`;
}

/** Detail panel body for a `pnode:<name>` graph node — a source/prompt/exposure workflow node
 * (see `workflowNodeByName` / `abt.docs.collector._workflow_node_detail`). Not a real agent, so
 * there's no delegation detail; each kind shows whatever metadata its own manifest resource
 * carries — a source/exposure's `type`/`credentials`, or a prompt's static-vs-templated content
 * preview (rendered as markdown, same as a context resource's own preview panel). */
function renderWorkflowNodeLineageDetail(node) {
  const name = node ? node.name : '';
  const kind = node ? node.kind : 'node';
  let body = '';
  if (node && (kind === 'source' || kind === 'exposure')) {
    body = `<div class="agent-meta">
      <div class="meta-row">type &nbsp;<em>${escapeHtml(node.type || '—')}</em></div>
      <div class="meta-row">credentials &nbsp;<em>${escapeHtml(node.credentials || '—')}</em></div>
    </div>`;
  } else if (node && kind === 'prompt') {
    const templateBadge = node.is_templated ? 'templated' : 'static';
    body = `<div class="agent-meta">
      <div class="meta-row">content &nbsp;<em>${escapeHtml(templateBadge)}</em></div>
    </div>
    ${node.content_preview ? `<div class="section">${promptMarkdownBlock('Prompt content', node.content_preview)}</div>` : ''}`;
  } else {
    body = '<div class="section"><p class="catalogue-description-text">Workflow dataflow node — no further detail available.</p></div>';
  }
  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(name)}</h1>
      <div class="agent-meta">
        <div class="meta-row">resource &nbsp;<em>${escapeHtml((kind || 'node').toUpperCase())}</em></div>
      </div>
    </div>
    ${body}
  </div>`;
}

function findTriggerRow(ref) {
  for (const workflow of (DATA.workflows || [])) {
    if (workflow.trigger && workflow.trigger.ref === ref) return workflow.trigger;
  }
  return null;
}

function findApprovalRow(agentName) {
  const agent = AGENT_BY_NAME[agentName];
  return agent && agent.approvals && agent.approvals.present ? agent.approvals : null;
}

function renderTriggerLineageDetail(trig) {
  const enabled = trig.enabled ? 'armed' : 'disabled (enabled: false)';
  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(trig.ref)}</h1>
      <div class="agent-meta">
        <div class="meta-row">resource &nbsp;<em>TRIGGER</em></div>
        <div class="meta-row">type &nbsp;<em>${escapeHtml(trig.type || '—')}</em></div>
        <div class="meta-row">state &nbsp;<em>${escapeHtml(enabled)}</em></div>
      </div>
    </div>
    ${trig.description ? `<div class="section"><div class="section-title">Description</div><p class="catalogue-description-text">${escapeHtml(trig.description)}</p></div>` : ''}
  </div>`;
}

function renderApprovalLineageDetail(agentName, ap) {
  const approvers = Object.entries(ap.allowed_approvers || {})
    .map(([k, v]) => `${k}: ${(Array.isArray(v) ? v : [v]).join(', ')}`)
    .join(' · ') || '—';
  return `<div class="agent-view">
    <div class="agent-header">
      <h1>approval gate</h1>
      <div class="agent-meta">
        <div class="meta-row">resource &nbsp;<em>APPROVAL GATE</em></div>
        <div class="meta-row">agent &nbsp;<em>${escapeHtml(agentName)}</em></div>
        <div class="meta-row">approvals resource &nbsp;<em>${escapeHtml(ap.resource_name || '—')}</em></div>
        ${ap.bypass ? `<div class="meta-row">bypass &nbsp;<em>${escapeHtml(ap.bypass)}</em></div>` : ''}
      </div>
    </div>
    <div class="section"><div class="section-title">Allowed approvers</div>
      <p class="catalogue-description-text">${escapeHtml(approvers)}</p>
    </div>
  </div>`;
}

function renderMcpLineageDetail(m) {
  const provider = (m.provider || '—').toUpperCase();
  const usedBy = (m.used_by || []).join(', ') || '—';
  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(m.name)}</h1>
      <div class="agent-meta">
        <div class="meta-row">resource &nbsp;<em>MCP</em></div>
        <div class="meta-row">provider &nbsp;<em>${escapeHtml(provider)}</em></div>
      </div>
    </div>
    <div class="section"><div class="section-title">Source</div>
      <p class="catalogue-description-text">${escapeHtml(m.source || '—')}</p>
    </div>
    <div class="section"><div class="section-title">Used by</div>
      <p class="catalogue-description-text">${escapeHtml(usedBy)}</p>
    </div>
  </div>`;
}

/** One entry per graph node-id prefix. `resolve(name)` returns the panel's `{ title, html }`, or a falsy
 * value when the manifest has no such resource (the panel then says so, naming it as `notFound`). */
const DETAIL_VIEWS = [
  {
    prefix: 'agent:',
    notFound: 'Agent',
    resolve: name => {
      const agent = AGENT_BY_NAME[name];
      return agent && { title: agent.name, html: renderAgent(agent, { showActivations: false }) };
    },
  },
  {
    prefix: 'context:',
    notFound: 'Context',
    resolve: name => {
      const c = CONTEXT_BY_NAME[name];
      return c && { title: c.name, html: renderContextLineageDetail(c) };
    },
  },
  {
    prefix: 'mcp:',
    notFound: 'MCP',
    resolve: name => {
      const mcp = (DATA.mcps || []).find(m => m.name === name);
      return mcp && { title: mcp.name, html: renderMcpLineageDetail(mcp) };
    },
  },
  {
    prefix: 'trigger:',
    notFound: 'Trigger',
    resolve: ref => {
      const trig = findTriggerRow(ref);
      return trig && { title: ref, html: renderTriggerLineageDetail(trig) };
    },
  },
  {
    prefix: 'approval:',
    notFound: 'Approval gate',
    resolve: agentName => {
      const ap = findApprovalRow(agentName);
      return ap && { title: 'approval gate', html: renderApprovalLineageDetail(agentName, ap) };
    },
  },
  {
    // Always resolves: a workflow node missing from the manifest still gets a bare card with its name.
    prefix: 'pnode:',
    notFound: 'Workflow node',
    resolve: name => ({
      title: name,
      html: renderWorkflowNodeLineageDetail(workflowNodeByName(name) || { name }),
    }),
  },
];

export function openDetailPanel(nodeId) {
  const id = String(nodeId || '');
  const panel = document.getElementById('detail-panel');
  const titleEl = document.getElementById('detail-title');
  const contentEl = document.getElementById('detail-content');
  if (!panel || !titleEl || !contentEl) return;

  const view = DETAIL_VIEWS.find(v => id.startsWith(v.prefix));
  if (!view) return;
  const name = id.slice(view.prefix.length);
  const resolved = view.resolve(name);
  if (resolved) {
    titleEl.textContent = resolved.title;
    contentEl.innerHTML = resolved.html;
  } else {
    titleEl.textContent = name || 'Unknown';
    contentEl.innerHTML = `<div class="agent-view"><p class="mcp-vendor-note" style="margin:0;color:var(--accent3)">${escapeHtml(view.notFound)} <code>${escapeHtml(name)}</code> not found in manifest.</p></div>`;
  }
  panel.classList.add('open');
}

export function closeDetailPanel() {
  const panel = document.getElementById('detail-panel');
  panel.classList.remove('open');
  const cy = graphState.cy;
  if (cy) cy.elements().removeClass('selected connected faded');
  if (window._CY_WORKFLOWS) window._CY_WORKFLOWS.elements().removeClass('selected connected faded');
}
