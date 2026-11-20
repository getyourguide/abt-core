(function () {
  window.ABT = window.ABT || {};
  const DATA = window.ABT.DATA;
  const {
    shortModel, escapeHtml, displayConfigPath, formatTemperature, promptBlock, markdownToSafeHtml, promptMarkdownBlock,
    testCasesSection, fewShotSection, chipGroup, credentialsChips,
    skillCards, cardAccentClass, workflowMemberships, workflowPredecessorNames, workflowSuccessorNames,
    workflowMembershipCard,
  } = window.ABT;

// ── AGENTS TAB ─────────────────────────────────────────────────────────────
function hookKwargsChips(kwargs) {
  const entries = kwargs && typeof kwargs === 'object' ? Object.entries(kwargs) : [];
  if (!entries.length) return '';
  const cfgHtml = entries.map(([k, v]) => {
    const val = typeof v === 'boolean' ? (v ? 'true' : 'false') : (v == null ? '—' : String(v));
    return `<span class="chip pt-cfg"><span class="pt-cfg-k">${escapeHtml(k)}</span><span class="pt-cfg-eq">=</span><span class="pt-cfg-v">${escapeHtml(val)}</span></span>`;
  }).join('');
  return `<div class="retriever-pt-row"><span class="pt-label">kwargs</span><div class="pt-inline">${cfgHtml}</div></div>`;
}

const HOOK_EVENT_META = {
  on_success:  { label: 'on success',  badge: 'ac3'     },
  on_failure:  { label: 'on failure',  badge: 'default' },
};

function renderHookRefCard(ref, event) {
  const src = (ref.source || '').trim();
  const meta = HOOK_EVENT_META[event] || { label: event, badge: 'default' };
  const srcBadge = src ? `<span class="sa-badge">${escapeHtml(src)}</span>` : '';
  const timeout = ref.timeout_seconds_override != null
    ? `<div class="mcp-vendor-note" style="margin-top:6px"><strong>timeout</strong> ${escapeHtml(String(ref.timeout_seconds_override))}s</div>`
    : '';
  return `<div class="workflow-ref-card">
    <div class="workflow-ref-header">
      <a class="workflow-ref-name" href="#/handlers/${encodeURIComponent(ref.class_name)}">${escapeHtml(ref.class_name)}</a>
      <span class="sa-badge ${meta.badge}">${escapeHtml(meta.label)}</span>
      ${srcBadge}
    </div>
    ${hookKwargsChips(ref.kwargs_rendered)}
    ${timeout}
  </div>`;
}

function renderHandlersSection(owner) {
  const sections = [
    { key: 'on_success', title: 'On success', refs: owner.on_success },
    { key: 'on_failure', title: 'On failure', refs: owner.on_failure },
  ];
  const rendered = sections
    .map(s => ({ ...s, refs: Array.isArray(s.refs) ? s.refs : [] }))
    .filter(s => s.refs.length > 0);
  if (!rendered.length) return '<span class="empty">No handlers attached to this resource.</span>';
  return rendered
    .map(s => `<div class="section"><div class="section-title">${escapeHtml(s.title)} (${s.refs.length})</div>
        <div class="workflow-ref-list">${s.refs.map(r => renderHookRefCard(r, s.key)).join('')}</div></div>`)
    .join('');
}

function handlerCount(owner) {
  return (
    (owner.on_success  || []).length +
    (owner.on_failure  || []).length
  );
}

function renderAgent(agent, opts = {}) {
  const showActivations = opts.showActivations !== false;
  const memberships = workflowMemberships(agent);
  const n = memberships.length;
  const depCards = memberships.map(workflowMembershipCard).join('');

  const isExternal = agent.origin && agent.origin !== 'local';
  const externalBadge = isExternal ? `<span class="sa-badge" style="background:#2d1a1a;color:#ef9a9a;border:1px solid #e57373;margin-left:8px">EXTERNAL</span>` : '';
  const subagentBadge = agent.is_subagent ? `<span class="sa-badge ac3" style="margin-left:8px">SUBAGENT</span>` : '';
  const originRow = isExternal ? `<div class="meta-row">origin &nbsp;<em>${escapeHtml(agent.origin)}</em></div>` : '';

  return `<div class="agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(agent.name)}${externalBadge}${subagentBadge}</h1>
      <div class="agent-meta">
        <div class="meta-row">model &nbsp;<em>${escapeHtml(shortModel(agent.model))}</em></div>
        <div class="meta-row">temp &nbsp;<em>${escapeHtml(formatTemperature(agent.temperature))}</em></div>
        <div class="meta-row">config file &nbsp;<em>${escapeHtml(displayConfigPath(agent.source_file))}</em></div>
        ${originRow}
      </div>
    </div>
    ${agent.description ? `<div class="section"><div class="section-title">Description</div><p class="catalogue-description-text">${escapeHtml(agent.description)}</p></div>` : ''}
    <div class="section"><div class="section-title">System role</div>${agent.system_prompt ? promptMarkdownBlock('Show system role', agent.system_prompt) : '<span class="empty">not found</span>'}</div>
    ${(agent.tags && agent.tags.length) ? `<div class="section"><div class="section-title">Tags</div>${chipGroup(agent.tags, 'tag')}</div>` : ''}
    ${(agent.used_context && agent.used_context.length) ? `<div class="section"><div class="section-title">Context (${agent.used_context.length})</div>${chipGroup(agent.used_context, 'skill')}</div>` : ''}
    <div class="section"><div class="section-title">Tools (${agent.tools.length})</div>${chipGroup(agent.tools, 'tool')}</div>
    <div class="section"><div class="section-title">Skills (${(agent.skills||[]).length})</div>${skillCards(agent.skills)}</div>
    ${fewShotSection(agent.few_shots)}
    ${testCasesSection(agent.tests)}
    ${renderAgentOwnIoSections(agent)}
    ${handlerCount(agent) ? renderHandlersSection(agent) : ''}
    ${showActivations
      ? `<div class="section"><div class="section-title">Workflows (${n})</div>${n ? `<div class="subagent-grid">${depCards}</div>` : '<span class="empty">not part of any workflow</span>'}</div>`
      : ''}
  </div>`;
}

/** Compact Sources/Exposures/Retrievers/Transformers/Trigger sections for the plain
 * agent view (Lineage detail panel + Catalog "Agent" resource kind) — every agent owns
 * these directly now (decision #5), not just entrypoints, so any non-empty list is shown. */
function renderAgentOwnIoSections(agent) {
  const sections = [];
  if ((agent.sources || []).length) {
    sections.push(`<div class="section"><div class="section-title">Sources (${agent.sources.length})</div>
      <div class="workflow-ref-list">${agent.sources.map(renderWorkflowIoCard).join('')}</div></div>`);
  }
  if ((agent.exposures || []).length) {
    sections.push(`<div class="section"><div class="section-title">Exposures (${agent.exposures.length})</div>
      <div class="workflow-ref-list">${agent.exposures.map(renderWorkflowIoCard).join('')}</div></div>`);
  }
  if ((agent.retrievers || []).length) {
    sections.push(`<div class="section"><div class="section-title">Retrievers (${agent.retrievers.length})</div>
      <div class="workflow-ref-list">${agent.retrievers.map(renderWorkflowRetrieverCard).join('')}</div></div>`);
  }
  if ((agent.transformers || []).length) {
    sections.push(`<div class="section"><div class="section-title">Transformers (${agent.transformers.length})</div>
      <div class="workflow-ref-list">${agent.transformers.map(renderWorkflowTransformerCard).join('')}</div></div>`);
  }
  if (agent.trigger) {
    sections.push(`<div class="section"><div class="section-title">Trigger</div>
      <div class="workflow-ref-list">${renderTriggerCard(agent.trigger)}</div></div>`);
  }
  return sections.join('');
}

const AGENT_BY_NAME = Object.fromEntries((DATA.agents || []).map(agent => [agent.name, agent]));
const CONTEXT_BY_NAME = Object.fromEntries((DATA.contexts || []).map(c => [c.name, c]));
// Workflows (`workflows/*.yaml`) are the Catalog's primary browsing unit — order and triggers
// live there now, not on individual agents. Each entry is a *composite*:
// the workflow's own name/description/tags/trigger layered over its entry agent's (first in
// `workflow.agents`) run-shaped fields (prompt/checkpoint/approvals/handlers) — that's the
// agent `abt dispatch -s <workflow>` actually invokes first — so the existing agent-detail
// rendering below keeps working unchanged for a workflow's Overview/Sources/Prompts/etc. tabs.
const WORKFLOW_BY_NAME = Object.fromEntries(
  (DATA.workflows || [])
    .map(p => {
      const entryAgent = AGENT_BY_NAME[(p.agents || [])[0]];
      if (!entryAgent) return null;
      return [p.name, { ...entryAgent, name: p.name, description: p.description, trigger: p.trigger, __workflow: p }];
    })
    .filter(Boolean),
);

window.ABT.selectedAgentSidebar = '';
window.ABT.selectedWorkflowSidebar = '';

/** Every agent in this workflow, in declared order (`workflow.agents`, from `workflow_agent_names()`
 * — see `abt.workflows`), for the Catalog workflow docs. Sources/exposures/retrievers/transformers
 * are agent-owned (decision #5), so any agent in the workflow may contribute its own I/O —
 * `entrypointClosureField` below unions across every row this function returns. */
function entrypointAgentsInvolved(workflowEntry) {
  const members = (workflowEntry.__workflow && workflowEntry.__workflow.agents) || [];
  const rows = [];
  const seen = new Set();
  members.forEach((name, i) => {
    if (seen.has(name)) return;
    const ag = AGENT_BY_NAME[name];
    if (!ag) return;
    seen.add(name);
    rows.push({ agent: ag, role: i === 0 ? 'entry' : 'member', step: i + 1 });
  });
  return rows;
}

/** Union of `field` (sources/exposures/retrievers/transformers) across every agent in this
 * entrypoint's closure, deduped by resource name — a router's leaves may each expose their
 * own outputs, so the workflow strip has to look past just the entry agent's own list. */
function entrypointClosureField(entry, field) {
  const seen = new Set();
  const rows = [];
  entrypointAgentsInvolved(entry).forEach(({ agent: ag }) => {
    (ag[field] || []).forEach(row => {
      if (row && row.name && !seen.has(row.name)) {
        seen.add(row.name);
        rows.push(row);
      }
    });
  });
  return rows;
}

/** Styled trigger → sources → retrievers → agents → transformers → exposures strip. */
function renderWorkflowFlowHtml(entry, opts = {}) {
  const compact = !!opts.compact;
  const inputs = entrypointClosureField(entry, 'sources');
  const retrievers = entrypointClosureField(entry, 'retrievers');
  const transformers = entrypointClosureField(entry, 'transformers');
  const outputs = entrypointClosureField(entry, 'exposures');

  const chip = list => list.length
    ? list.map(s => {
        const nm = escapeHtml(s.name || String(s));
        return `<span class="wf-workflow-chip"><span class="wf-chip-nm" title="${nm}">${nm}</span></span>`;
      }).join('')
    : '<span class="wf-workflow-empty">none</span>';

  const agentsInvolved = entrypointAgentsInvolved(entry);
  const agentChips = agentsInvolved.map(({ agent: ag, role, step }) => {
    const nm = escapeHtml(ag.name);
    const dashed = role !== 'entry' ? ' wf-workflow-chip--dashed' : '';
    const title = role === 'entry' ? `${nm} (runs first)` : `${nm} (step ${step})`;
    return `<span class="wf-workflow-chip${dashed}" title="${title}"><span class="wf-chip-nm">${nm}</span></span>`;
  }).join('');

  const triggerChip = entry.trigger
    ? `<span class="wf-workflow-chip wf-workflow-chip--trigger" title="abt watch trigger"><span class="wf-chip-nm">${escapeHtml(entry.trigger.type || 'trigger')}:${escapeHtml(entry.trigger.ref)}</span></span>`
    : '';

  const mod = compact ? ' wf-workflow--compact' : '';
  return `<div class="wf-workflow${mod}" aria-label="Workflow flow">
    ${triggerChip ? `<div class="wf-workflow-step wf-workflow-step--trigger">
      <span class="wf-workflow-label">Trigger</span>
      <div class="wf-workflow-body">${triggerChip}</div>
    </div>
    <span class="wf-workflow-chevron" aria-hidden="true"></span>` : ''}
    <div class="wf-workflow-step wf-workflow-step--inputs">
      <span class="wf-workflow-label">Sources</span>
      <div class="wf-workflow-body">${chip(inputs)}</div>
    </div>
    <span class="wf-workflow-chevron" aria-hidden="true"></span>
    <div class="wf-workflow-step wf-workflow-step--retrievers">
      <span class="wf-workflow-label">Retrievers</span>
      <div class="wf-workflow-body">${chip(retrievers)}</div>
    </div>
    <span class="wf-workflow-chevron" aria-hidden="true"></span>
    <div class="wf-workflow-step wf-workflow-step--agent">
      <span class="wf-workflow-label">Agents</span>
      <div class="wf-workflow-body">${agentChips}</div>
    </div>
    <span class="wf-workflow-chevron" aria-hidden="true"></span>
    <div class="wf-workflow-step wf-workflow-step--transformers">
      <span class="wf-workflow-label">Transformers</span>
      <div class="wf-workflow-body">${chip(transformers)}</div>
    </div>
    <span class="wf-workflow-chevron" aria-hidden="true"></span>
    <div class="wf-workflow-step wf-workflow-step--outputs">
      <span class="wf-workflow-label">Exposures</span>
      <div class="wf-workflow-body">${chip(outputs)}</div>
    </div>
  </div>`;
}

function renderWorkflowAgentRow(entry) {
  const { agent, role, step } = entry;
  const roleLabel = role === 'entry' ? 'ENTRY' : `STEP ${step}`;
  const badgeCls = role === 'entry' ? 'ac3' : 'default';
  const tools = agent.tools || [];
  const toolsHtml = tools.length
    ? `<div class="wf-agent-tools-row" style="margin-top:8px">${chipGroup(tools, 'tool')}</div>`
    : '';
  return `<div class="workflow-ref-card wf-agent-row">
    <div class="workflow-ref-header">
      <span class="workflow-ref-name">${escapeHtml(agent.name)}</span>
      <span class="sa-badge ${badgeCls}">${roleLabel}</span>
    </div>
    <div class="mcp-vendor-note" style="margin-top:6px">
      <strong>model</strong> ${escapeHtml(shortModel(agent.model))}
      &nbsp;·&nbsp; <strong>temp</strong> ${escapeHtml(formatTemperature(agent.temperature))}
    </div>
    ${toolsHtml}
    ${(agent.description || '').trim() ? `<div class="workflow-ref-desc">${escapeHtml(agent.description)}</div>` : ''}
    <div class="mcp-hint">${escapeHtml(displayConfigPath(agent.source_file))}</div>
    <p class="wf-agent-hint">System role, skills, few-shots, and tests live on the agent resource — open <strong>Catalog → Agent</strong> and select this name for the full view.</p>
  </div>`;
}

function renderWorkflowAgentsPane(entry) {
  const rows = entrypointAgentsInvolved(entry);
  if (!rows.length) return '<span class="empty">This workflow has no agents.</span>';
  return `<div class="workflow-ref-list">${rows.map(renderWorkflowAgentRow).join('')}</div>`;
}

/** Context manifest rows used by any agent in this entrypoint's closure (entry + its workflow predecessors/routes). */
function contextsForWorkflowAgents(entry) {
  const names = new Set(entrypointAgentsInvolved(entry).map(e => e.agent.name));
  return (DATA.contexts || []).filter(c =>
    (c.used_by || []).some(u => {
      const id = String(u);
      return id.startsWith('agent:') && names.has(id.slice('agent:'.length));
    }),
  );
}

/** Skills used by any agent in this entrypoint's closure (deduped by path). */
function skillsForWorkflowAgents(entry) {
  const seen = new Set();
  const result = [];
  entrypointAgentsInvolved(entry).forEach(({ agent }) => {
    (agent.skills || []).forEach(sk => {
      const key = sk.path || sk.name;
      if (!key || seen.has(key)) return;
      seen.add(key);
      result.push(sk);
    });
  });
  return result;
}

function renderWorkflowContextCards(ctxList) {
  if (!ctxList.length) {
    return '<span class="empty">No context resources reference these agents in the compiled manifest.</span>';
  }
  return ctxList
    .map(c => {
      const cls = cardAccentClass(c.provider || 'local');
      const prov = (c.provider || 'local').toUpperCase();
      return `<div class="sa-full-card ${cls}">
      <div class="sa-full-header">
        <span class="sa-badge ${cls === 'default' ? 'default' : cls}">${escapeHtml(prov)}</span>
        <span class="sa-full-name mcp-source-title">${escapeHtml(c.name)}</span>
      </div>
      <div class="mcp-vendor-note" style="margin-top:6px"><strong>source</strong> ${escapeHtml(c.source || '—')}</div>
      ${c.content_preview ? `<div class="sa-full-section" style="margin-top:10px">${promptMarkdownBlock('Content preview', c.content_preview)}</div>` : ''}
    </div>`;
    })
    .join('');
}

function showWorkflowDetailPane(pane, btn) {
  const root = btn && btn.closest('.workflow-view');
  if (!root) return;
  root.querySelectorAll('.wf-detail-tab').forEach(b => b.classList.toggle('active', b === btn));
  root.querySelectorAll('.wf-detail-pane').forEach(p => {
    p.classList.toggle('active', p.getAttribute('data-pane') === pane);
  });
  root.querySelectorAll('.wf-detail-tab').forEach(b => {
    b.setAttribute('aria-selected', b.classList.contains('active') ? 'true' : 'false');
  });
}

function renderWorkflowIoCard(row) {
  const cred = row.credentials || '';
  return `<div class="workflow-ref-card">
    <div class="workflow-ref-header">
      <span class="workflow-ref-name">${escapeHtml(row.name)}</span>
      <span class="sa-badge default">${escapeHtml(String(row.type || '').toUpperCase())}</span>
    </div>
    <div class="workflow-ref-kv" style="margin-top:8px">
      <span class="workflow-ref-k">Credentials</span>
      <div class="workflow-ref-v">${credentialsChips(cred)}</div>
    </div>
  </div>`;
}

/** `workflow.trigger` resolves a workflow's `trigger:` ref against the standalone `triggers/*.yaml`
 * catalog (docs/collector.py::_workflow_trigger_row) — only the key *names* of `config`/`filter` are
 * surfaced (never values), matching the redaction already applied to sources/exposures. */
function renderTriggerCard(trigger) {
  if (!trigger.found) {
    return `<div class="workflow-ref-card">
      <div class="workflow-ref-header">
        <span class="workflow-ref-name">${escapeHtml(trigger.ref)}</span>
        <span class="sa-badge">UNRESOLVED</span>
      </div>
      <p class="mcp-vendor-note" style="margin:6px 0 0 0">Ref <code>${escapeHtml(trigger.ref)}</code> does not resolve to a <code>triggers/*.yaml</code> resource in the manifest.</p>
    </div>`;
  }
  const stateBadge = trigger.enabled
    ? `<span class="sa-badge ac3">ARMED</span>`
    : `<span class="sa-badge">DISABLED</span>`;
  const varsEntries = Object.entries(trigger.vars || {});
  return `<div class="workflow-ref-card">
    <div class="workflow-ref-header">
      <span class="workflow-ref-name">${escapeHtml(trigger.ref)}</span>
      <span class="sa-badge default">${escapeHtml(String(trigger.type || '').toUpperCase())}</span>
      ${stateBadge}
    </div>
    ${(trigger.description || '').trim() ? `<div class="workflow-ref-desc">${escapeHtml(trigger.description)}</div>` : ''}
    <div class="workflow-ref-kv" style="margin-top:8px">
      <span class="workflow-ref-k">Credentials</span>
      <div class="workflow-ref-v">${credentialsChips(trigger.credentials)}</div>
    </div>
    <div class="workflow-ref-kv">
      <span class="workflow-ref-k">Config keys</span>
      <div class="workflow-ref-v">${chipGroup(trigger.config_keys || [], 'var')}</div>
    </div>
    ${(trigger.tags || []).length ? `<div class="workflow-ref-kv">
      <span class="workflow-ref-k">Tags</span>
      <div class="workflow-ref-v">${chipGroup(trigger.tags, 'tag')}</div>
    </div>` : ''}
    ${varsEntries.length ? `<div class="trigger-vars-section" style="margin-top:12px">
      <span class="workflow-ref-k" style="display:block;margin-bottom:6px">Vars binding</span>
      <table class="trigger-vars-table">
        <thead><tr><th>Variable</th><th></th><th>Event expression</th></tr></thead>
        <tbody>${varsEntries.map(([k, v]) => `<tr>
          <td><span class="chip var">${escapeHtml(k)}</span></td>
          <td class="trigger-vars-arrow">&larr;</td>
          <td><code class="trigger-vars-expr">${escapeHtml(v)}</code></td>
        </tr>`).join('')}</tbody>
      </table>
    </div>` : ''}
  </div>`;
}

/** Compact inline prompt-transform bar: step chips + config key=value pills in one row. */
function retrieverPromptTransformHtml(row) {
  if (!row) return '';
  const pt = row.prompt_transform;
  const steps = Array.isArray(pt) ? pt.map(x => String(x).trim()).filter(Boolean) : [];
  const cfg = row.prompt_transform_config;
  const cfgEntries = cfg && typeof cfg === 'object' ? Object.entries(cfg) : [];
  if (!steps.length && !cfgEntries.length) return '';

  const chainHtml = steps
    .map(s => `<span class="chip pt-step">${escapeHtml(s)}</span>`)
    .join('<span class="pt-arrow">→</span>');

  const cfgHtml = cfgEntries
    .map(([k, v]) => {
      const val = typeof v === 'boolean' ? (v ? 'true' : 'false') : String(v);
      return `<span class="chip pt-cfg"><span class="pt-cfg-k">${escapeHtml(k)}</span><span class="pt-cfg-eq">=</span><span class="pt-cfg-v">${escapeHtml(val)}</span></span>`;
    })
    .join('');

  const sep = chainHtml && cfgHtml ? '<span class="pt-sep">·</span>' : '';

  return `<div class="retriever-pt-row">
    <span class="pt-label">transform</span>
    <div class="pt-inline">${chainHtml}${sep}${cfgHtml}</div>
  </div>`;
}

/** Workflow transformer ``config:`` as key=value chips (parallel to retriever prompt-transform row). */
function transformerConfigHtml(row) {
  if (!row || !row.config || typeof row.config !== 'object') return '';
  const entries = Object.entries(row.config).filter(([k]) => String(k).trim().length);
  if (!entries.length) return '';
  const cfgHtml = entries
    .map(([k, v]) => {
      const val = typeof v === 'boolean' ? (v ? 'true' : 'false') : String(v);
      return `<span class="chip pt-cfg tf-cfg-chip"><span class="pt-cfg-k">${escapeHtml(k)}</span><span class="pt-cfg-eq">=</span><span class="pt-cfg-v">${escapeHtml(val)}</span></span>`;
    })
    .join('');
  return `<div class="transformer-cfg-row">
    <span class="tf-label">config</span>
    <div class="pt-inline">${cfgHtml}</div>
  </div>`;
}

function renderWorkflowRetrieverCard(row) {
  const pt = retrieverPromptTransformHtml(row);
  const q = row.query_override != null && row.query_override !== ''
    ? `<div class="mcp-vendor-note" style="margin-top:6px"><strong>query override</strong> <code>${escapeHtml(String(row.query_override))}</code></div>`
    : '';
  return `<div class="workflow-ref-card">
    <div class="workflow-ref-header">
      <span class="workflow-ref-name">${escapeHtml(row.name)}</span>
      <span class="sa-badge default">${escapeHtml(String(row.type || '').toUpperCase())}</span>
    </div>
    ${pt}
    ${q}
  </div>`;
}

function renderWorkflowTransformerCard(row) {
  const cfgBar = transformerConfigHtml(row);
  const metaBits = [];
  if (row.model_id) {
    metaBits.push(`<strong>model</strong> <code>${escapeHtml(String(row.model_id))}</code>`);
  }
  metaBits.push(`<strong>temp</strong> ${escapeHtml(formatTemperature(row.temperature))}`);
  const meta = metaBits.length
    ? `<div class="mcp-vendor-note tf-meta-row">${metaBits.join(' &nbsp;·&nbsp; ')}</div>`
    : '';
  const instr = row.prompt_template
    ? `<div class="section tf-instruction-section"><div class="section-title">Instruction</div>${promptBlock('Instruction', row.prompt_template, 'prompt-block--full-task')}</div>`
    : '';
  return `<div class="workflow-ref-card workflow-ref-card--transformer">
    <div class="workflow-ref-header">
      <span class="workflow-ref-name">${escapeHtml(row.name)}</span>
      <span class="sa-badge sa-badge--transformer">${escapeHtml(String(row.type || '').toUpperCase())}</span>
    </div>
    ${cfgBar}
    ${meta}
    ${instr}
  </div>`;
}

/** Renders the workflow "Approvals" sub-tab: the gate card.
 *  Mirrors the visual language of `renderWorkflowIoCard` (type badge + kv rows) so it reads like any
 *  other first-class workflow resource (Sources, Exposures, ...). Handlers are rendered inline underneath
 *  the gate to make the wiring explicit. */
function renderApprovalGateCard(wf) {
  const a = wf.approvals || {};
  if (!a.present) {
    return '<span class="empty">This agent does not declare an <code>approvals:</code> block.</span>';
  }
  const resName = escapeHtml(a.resource_name || '—');
  const resType = String(a.resource_type || '').toUpperCase();
  const typeBadge = resType
    ? `<span class="sa-badge default">${escapeHtml(resType)}</span>`
    : `<span class="sa-badge default">APPROVAL</span>`;
  const bypass = a.bypass ? escapeHtml(String(a.bypass)) : '';
  const bypassBadge = bypass
    ? `<span class="sa-badge ${a.bypass === 'approve' ? 'ac3' : 'default'}">bypass: ${bypass}</span>`
    : '';

  const optEntries = a.options && typeof a.options === 'object' ? Object.entries(a.options) : [];
  const optionsChips = optEntries.length
    ? optEntries.map(([k, v]) => {
        const val = typeof v === 'boolean'
          ? (v ? 'true' : 'false')
          : (v == null ? '—' : (typeof v === 'object' ? JSON.stringify(v) : String(v)));
        return `<span class="chip pt-cfg"><span class="pt-cfg-k">${escapeHtml(k)}</span><span class="pt-cfg-eq">=</span><span class="pt-cfg-v">${escapeHtml(val)}</span></span>`;
      }).join('')
    : '<span class="empty">none</span>';

  const acl = a.allowed_approvers || {};
  const users = Array.isArray(acl.users) ? acl.users : [];
  const groups = Array.isArray(acl.groups) ? acl.groups : [];
  const aclRow = users.length || groups.length
    ? `<div class="workflow-ref-kv">
         <span class="workflow-ref-k">Approvers</span>
         <div class="workflow-ref-v">${chipGroup(users, 'var')}${chipGroup(groups, 'tag')}</div>
       </div>`
    : `<div class="workflow-ref-kv">
         <span class="workflow-ref-k">Approvers</span>
         <div class="workflow-ref-v"><span class="empty">inherits resource ACL</span></div>
       </div>`;

  return `<div class="workflow-ref-card">
    <div class="workflow-ref-header">
      <span class="workflow-ref-name">${resName}</span>
      ${typeBadge}
      ${bypassBadge}
    </div>
    <div class="workflow-ref-kv" style="margin-top:8px">
      <span class="workflow-ref-k">Options</span>
      <div class="workflow-ref-v"><div class="pt-inline">${optionsChips}</div></div>
    </div>
    ${aclRow}
  </div>`;
}

function renderApprovalsTab(wf) {
  const a = wf.approvals || {};
  if (!a.present) {
    return `<div class="section"><div class="section-title">Approval gate</div>
      <p class="mcp-vendor-note" style="margin:0 0 14px 0;max-width:640px;line-height:1.55">
        This agent runs without an external approval gate. Add an
        <code>approvals:</code> block to the agent YAML to require human
        confirmation before tools execute — see the
        <a href="https://getyourguide.github.io/abt-core/build/approvals/" target="_blank" rel="noopener">Approvals guide</a>
        for configuration details.
      </p>
      <span class="empty">No approval gate configured.</span>
    </div>`;
  }
  return `
    <div class="section"><div class="section-title">Approval gate</div>
      <p class="mcp-vendor-note" style="margin:0 0 14px 0;max-width:640px;line-height:1.55">
        When this agent runs, tool calls are suspended and re-posted to the external
        provider below; the run only resumes once an authorised approver responds.
      </p>
      <div class="workflow-ref-list">${renderApprovalGateCard(wf)}</div>
    </div>
  `;
}

/** Renders a workflow (`workflows/*.yaml`, per `DATA.workflows`) for the Catalog tab. All I/O —
 * sources/exposures/retrievers/transformers — is agent-owned (decision #5); the "closure"
 * helpers above union it across every agent in the workflow so a later step's own outputs
 * still show up on the workflow's overview strip. */
function renderEntrypoint(entry) {
  const inputs = entrypointClosureField(entry, 'sources');
  const retrievers = entrypointClosureField(entry, 'retrievers');
  const transformers = entrypointClosureField(entry, 'transformers');
  const outputs = entrypointClosureField(entry, 'exposures');
  const approvals = entry.approvals || { present: false };
  const approvalsTabCount = approvals.present ? 1 : 0;
  const involvedAgents = entrypointAgentsInvolved(entry);
  const agentRowsN = involvedAgents.length;
  const workflowCtx = contextsForWorkflowAgents(entry);
  const ctxN = workflowCtx.length;
  const workflowSkills = skillsForWorkflowAgents(entry);
  const skillsN = workflowSkills.length;

  const inputsList = inputs.length
    ? `<div class="workflow-ref-list">${inputs.map(renderWorkflowIoCard).join('')}</div>`
    : '<span class="empty">none</span>';
  const retrieversList = retrievers.length
    ? `<div class="workflow-ref-list">${retrievers.map(renderWorkflowRetrieverCard).join('')}</div>`
    : '<span class="empty">none</span>';
  const transformersList = transformers.length
    ? `<div class="workflow-ref-list">${transformers.map(renderWorkflowTransformerCard).join('')}</div>`
    : '<span class="empty">none</span>';
  const outputsList = outputs.length
    ? `<div class="workflow-ref-list">${outputs.map(renderWorkflowIoCard).join('')}</div>`
    : '<span class="empty">none</span>';

  const checkpointSection = entry.checkpoint && typeof entry.checkpoint === 'object' && Object.keys(entry.checkpoint).length
    ? `<div class="section"><div class="section-title">Checkpoint</div><div class="kv-grid">${Object.entries(entry.checkpoint).map(([k,v]) => `<span class="kv-key">${escapeHtml(k)}</span><span class="kv-val">${escapeHtml(String(v))}</span>`).join('')}</div></div>`
    : '';

  const overviewInner = `
    ${(entry.description || '').trim() ? `<div class="section"><div class="section-title">Description</div><p class="catalogue-description-text">${escapeHtml(entry.description)}</p></div>` : ''}
    ${(entry.tags && entry.tags.length) ? `<div class="section"><div class="section-title">Tags</div>${chipGroup(entry.tags || [], 'tag')}</div>` : ''}
    <div class="section"><div class="section-title">Run</div><div class="prompt-cmd-row"><span class="prompt-cmd">abt dispatch -s ${escapeHtml(entry.name)}</span></div></div>
    ${checkpointSection}
    <div class="section"><div class="section-title">Workflow flow</div>
      ${renderWorkflowFlowHtml(entry)}
    </div>`;

  const inputsInner = `<div class="section"><div class="section-title">Sources (${inputs.length})</div>${inputsList}</div>`;
  const retrieversInner = `<div class="section"><div class="section-title">Retrievers (${retrievers.length})</div>${retrieversList}</div>`;
  const transformersInner = `<div class="section"><div class="section-title">Transformers (${transformers.length})</div>${transformersList}</div>`;
  const outputsInner = `<div class="section"><div class="section-title">Exposures (${outputs.length})</div>${outputsList}</div>`;

  const agentsInner = `
    <p class="mcp-vendor-note" style="margin:0 0 14px 0;max-width:640px;line-height:1.55">
      Every agent in this workflow, in declared order (<code>workflows/*.yaml</code>).
    </p>
    ${renderWorkflowAgentsPane(entry)}`;

  const contextInner = `<div class="wf-workflow-context-grid">${renderWorkflowContextCards(workflowCtx)}</div>`;

  const hooksN = handlerCount(entry);
  const hooksInner = renderHandlersSection(entry);

  const approvalsInner = renderApprovalsTab(entry);
  const approvalsTabBtn = approvals.present || approvalsTabCount > 0
    ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('approvals', this)">Approvals (${approvalsTabCount})</button>`
    : '';
  const approvalsPane = approvals.present || approvalsTabCount > 0
    ? `<div class="wf-detail-pane" data-pane="approvals" role="tabpanel">${approvalsInner}</div>`
    : '';

  return `<div class="workflow-view agent-view">
    <div class="agent-header">
      <h1>${escapeHtml(entry.name)}</h1>
      <div class="agent-meta">
        <div class="meta-row">entry agent &nbsp;<em>${escapeHtml(involvedAgents[0] ? involvedAgents[0].agent.name : '')}</em></div>
        <div class="meta-row">config file &nbsp;<em>${escapeHtml(displayConfigPath(entry.source_file))}</em></div>
      </div>
    </div>
    <div class="wf-detail-nav" role="tablist">
      <button type="button" class="wf-detail-tab active" role="tab" aria-selected="true"
        onclick="showWorkflowDetailPane('overview', this)">Overview</button>
      ${inputs.length ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('sources', this)">Sources (${inputs.length})</button>` : ''}
      ${retrievers.length ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('retrievers', this)">Retrievers (${retrievers.length})</button>` : ''}
      ${transformers.length ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('transformers', this)">Transformers (${transformers.length})</button>` : ''}
      ${outputs.length ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('exposures', this)">Exposures (${outputs.length})</button>` : ''}
      <button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('agents', this)">Agents (${agentRowsN})</button>
      ${ctxN ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('context', this)">Context (${ctxN})</button>` : ''}
      ${skillsN ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('skills', this)">Skills (${skillsN})</button>` : ''}
      ${approvalsTabBtn}
      ${hooksN ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('handlers', this)">Handlers (${hooksN})</button>` : ''}
      ${entry.trigger ? `<button type="button" class="wf-detail-tab" role="tab" aria-selected="false"
        onclick="showWorkflowDetailPane('trigger', this)">Trigger</button>` : ''}
    </div>
    <div class="wf-detail-pane active" data-pane="overview" role="tabpanel">${overviewInner}</div>
    <div class="wf-detail-pane" data-pane="sources" role="tabpanel">${inputsInner}</div>
    <div class="wf-detail-pane" data-pane="retrievers" role="tabpanel">${retrieversInner}</div>
    <div class="wf-detail-pane" data-pane="transformers" role="tabpanel">${transformersInner}</div>
    <div class="wf-detail-pane" data-pane="exposures" role="tabpanel">${outputsInner}</div>
    <div class="wf-detail-pane" data-pane="agents" role="tabpanel">${agentsInner}</div>
    <div class="wf-detail-pane" data-pane="context" role="tabpanel">${contextInner}</div>
    <div class="wf-detail-pane" data-pane="skills" role="tabpanel"><div class="section"><div class="section-title">Skills (${skillsN})</div>${skillsN ? skillCards(workflowSkills) : '<span class="empty">No skills used by agents in this workflow.</span>'}</div></div>
    ${approvalsPane}
    <div class="wf-detail-pane" data-pane="handlers" role="tabpanel">${hooksInner}</div>
    ${entry.trigger ? `<div class="wf-detail-pane" data-pane="trigger" role="tabpanel">
      <div class="section"><div class="section-title">Trigger</div>
        <p class="mcp-vendor-note" style="margin:0 0 14px 0;max-width:640px;line-height:1.55">
          This workflow is dispatched by <code>abt watch</code> when matching events arrive.
          The trigger binds event fields to run vars at dispatch time.
        </p>
        <div class="workflow-ref-list">${renderTriggerCard(entry.trigger)}</div>
      </div>
    </div>` : ''}
  </div>`;
}

  window.ABT.AGENT_BY_NAME = AGENT_BY_NAME;
  window.ABT.CONTEXT_BY_NAME = CONTEXT_BY_NAME;
  window.ABT.WORKFLOW_BY_NAME = WORKFLOW_BY_NAME;
  Object.assign(window.ABT, { renderAgent, renderWorkflowAgentsPane, renderEntrypoint });
  window.showWorkflowDetailPane = showWorkflowDetailPane;
})();
