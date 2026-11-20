/* Lineage graph elements: turns the workflow topology in `window.ABT.DATA` into Cytoscape nodes and edges. */

const DATA = window.ABT.DATA;

/** Graph node colour: uniform for every local agent, except one that's a `subagents:` delegate
 * *within the workflow currently shown* — those keep a distinct colour. `isCore` is scoped to
 * the single selected workflow (see `buildGraphElements`), not `agent.is_subagent` (a project-
 * wide flag) — the same agent can be a top-level node in one workflow and a delegate in another,
 * and this graph only ever shows one workflow at a time, so its role here is what matters.
 * External/loom agents stay their own colour regardless. */
function getNodeKind(agent, isCore) {
  if (agent.origin && agent.origin !== 'local') return 'external';
  return isCore ? 'agent' : 'subagent';
}

/** agent name -> workflow names it belongs to, derived from `DATA.workflows` (the compiled
 * workflows/*.yaml topology — the `WorkflowResource`-derived payload, see
 * `abt.docs.collector._build_workflows_docs`). An agent absent from every workflow's member
 * list is dropped from the Lineage graph entirely rather than rendered as a floating node —
 * UNLESS it's a subagent: tool-delegation targets are never workflow members by construction
 * (they're called by another agent, not scheduled by workflow order). */
function workflowMembership() {
  const byAgent = {};
  (DATA.workflows || []).forEach(p => {
    (p.agents || []).forEach(name => {
      if (!byAgent[name]) byAgent[name] = [];
      byAgent[name].push(p.name);
    });
  });
  return byAgent;
}

/** name -> workflow-node kind ("agent"/"source"/...), aggregated across every workflow's
 * `nodes` list. Before this,
 * `p.agents` smuggled non-agent names (e.g. a `sources/*.yaml` node) in as if they were real
 * agents, so they got wired into edges (`agent:<name>`) with no matching `DATA.agents` record
 * and no node ever created for them — a dangling edge reference, not a rendered card. Now
 * `p.agents` stays agent-only and this map lets the graph give every non-agent node its own
 * distinctly-styled node instead of a missing one. */
function workflowNodeKinds() {
  const kinds = {};
  (DATA.workflows || []).forEach(p => {
    (p.nodes || []).forEach(n => { kinds[n.name] = n.kind; });
  });
  return kinds;
}

/** name -> full workflow-node record (`{name, kind, ...kind-specific detail}` — see
 * `abt.docs.collector._workflow_node_detail`) for the Lineage detail panel: a source/exposure
 * node's own `type`/`credentials`, or a prompt node's `content_preview`/`is_templated` (static
 * text vs. Jinja-templated). Separate from `workflowNodeKinds()` (a plain name->kind string map
 * used everywhere else in this file) so callers that only need the kind aren't forced through a
 * full-object lookup. */
export function workflowNodeByName(name) {
  for (const p of (DATA.workflows || [])) {
    const n = (p.nodes || []).find(x => x.name === name);
    if (n) return n;
  }
  return null;
}

/** Collects the elements in insertion order: dagre lays nodes out in that order, so it is part of the output. */
function createElementCollector() {
  const elements = [];
  const addNode = (id, label, nodeKind, tags, resourceType, layer, extra) => {
    elements.push({
      group: 'nodes',
      data: {
        id,
        label,
        nodeKind,
        tags: tags || [],
        resourceType,
        layer: layer || 'core',
        ...(extra || {}),
      },
    });
  };
  const addEdge = (source, target, edgeKind, layer, edgeId, branch, edgeLabel) => {
    elements.push({
      group: 'edges',
      data: {
        id: edgeId || `${source}=>${target}`, source, target, edgeKind,
        edgeLabel: edgeLabel || '', branch: branch || null, layer: layer || 'core',
      },
    });
  };
  return { elements, addNode, addEdge };
}

/** Which agents the graph draws for `workflow`.
 *
 * Core membership and subagent role are both scoped to *this* workflow: an agent listed on
 * `workflow.agents` is core here regardless of what it is elsewhere; an agent reached only by
 * walking `subagents:` from a core agent of this workflow is a subagent here, even if it's a
 * core member of some other workflow. */
function resolveWorkflowScope(workflow, agentByName) {
  const workflowAgentNames = new Set(workflow ? (workflow.agents || []) : []);
  const subagentNames = new Set();
  let frontier = [...workflowAgentNames];
  while (frontier.length) {
    const next = [];
    frontier.forEach(name => {
      (agentByName[name]?.activates || []).forEach(target => {
        if (!workflowAgentNames.has(target) && !subagentNames.has(target)) {
          subagentNames.add(target);
          next.push(target);
        }
      });
    });
    frontier = next;
  }
  const agentInGraph = name => workflowAgentNames.has(name) || subagentNames.has(name);
  return { workflowAgentNames, agentInGraph };
}

/** Non-agent workflow nodes (sources, prompts, exposures) are added lazily, the first time an edge
 * actually wires one to an in-graph agent, so a workflow node belonging to a workflow with no in-graph
 * agents never renders as an orphan. */
function createWorkflowNodeRegistry({ nodeKinds, addNode }) {
  const workflowNodeGraphId = name => `pnode:${name}`;
  const addedWorkflowNodes = new Set();
  // Each kind sits behind the layer toggle of the same name; a prompt is part of the flow itself, so it
  // has no toggle and is always shown.
  const workflowNodeLayer = { source: 'sources', prompt: 'core', exposure: 'exposures' };
  const ensureWorkflowNode = name => {
    if (addedWorkflowNodes.has(name)) return;
    addedWorkflowNodes.add(name);
    const kind = nodeKinds[name] || 'source';
    addNode(workflowNodeGraphId(name), name, kind, [], kind, workflowNodeLayer[kind] || 'core');
  };
  return { workflowNodeGraphId, ensureWorkflowNode };
}

/** One node per in-graph agent. Core membership in *this* workflow stays on the 'core' layer (always
 * shown); an agent present only via this workflow's delegation chain is gated behind the Subagents
 * toggle — both scoped to `workflowAgentNames`, not the agent's role in any other workflow. */
function addAgentNodes({ agentsInGraph, workflowAgentNames, membership, addNode }) {
  agentsInGraph.forEach(agent => {
    const workflowNames = membership[agent.name] || [];
    const isCore = workflowAgentNames.has(agent.name);
    const layer = isCore ? 'core' : 'subagents';
    addNode(`agent:${agent.name}`, agent.name, getNodeKind(agent, isCore), agent.tags || [], 'agent', layer, {
      workflows: workflowNames,
    });
  });
}

/** Agent-to-agent edges come from the selected workflow's own edge topology (`WorkflowResource`,
 * surfaced as `DATA.workflows[].edges`), not from per-agent delegation: order lives entirely
 * in workflows/*.yaml, so per-agent delegation is not this graph's edge source.
 *
 * A `branch`-tagged edge (source's `from:` has `conditions:`/`default:`) gets a small diamond
 * decision node spliced between the source and its branch targets — otherwise it renders
 * identically to an unconditional fan-out and a viewer can't tell "exactly one of these runs"
 * from "both of these always run". Grouped by source since one source can carry several
 * condition branches plus its default; only `branch`-tagged edges route through the diamond —
 * a plain edge sharing that source (unusual, but not schema-forbidden) still draws directly. */
function addWorkflowEdges({ workflow, nodeKinds, nodeInGraph, graphNodeId, ensureWorkflowNode, addNode, addEdge }) {
  if (!workflow) return;
  const bySource = {};
  (workflow.edges || []).forEach(e => {
    (bySource[e.source] || (bySource[e.source] = [])).push(e);
  });
  Object.keys(bySource).forEach(source => {
    const group = bySource[source];
    const branchEdges = group.filter(e => e.branch);
    const plainEdges = group.filter(e => !e.branch);

    plainEdges.forEach((e, i) => {
      // Both endpoints merely need to be rendered nodes — e.g. a source -> prompt edge has
      // no agent on either end but is a real, drawable workflow edge. Requiring an agent
      // endpoint here used to drop it entirely.
      if (nodeInGraph(e.source) && nodeInGraph(e.target)) {
        if (nodeKinds[e.source] && nodeKinds[e.source] !== 'agent') ensureWorkflowNode(e.source);
        if (nodeKinds[e.target] && nodeKinds[e.target] !== 'agent') ensureWorkflowNode(e.target);
        addEdge(
          graphNodeId(e.source), graphNodeId(e.target), 'workflow_edge', 'core',
          `workflow:${workflow.name}:${i}:${e.source}=>${e.target}`
        );
      }
    });

    if (!branchEdges.length || !nodeInGraph(source)) return;
    const decisionId = `decision:${workflow.name}:${source}`;
    addNode(decisionId, '', 'decision', [], 'decision', 'core');
    if (nodeKinds[source] && nodeKinds[source] !== 'agent') ensureWorkflowNode(source);
    addEdge(graphNodeId(source), decisionId, 'workflow_edge', 'core', `${decisionId}:in`);
    branchEdges.forEach((e, i) => {
      if (!nodeInGraph(e.target)) return;
      if (nodeKinds[e.target] && nodeKinds[e.target] !== 'agent') ensureWorkflowNode(e.target);
      addEdge(
        decisionId, graphNodeId(e.target), 'workflow_edge', 'core',
        `${decisionId}:${i}:out`, e.branch, e.label
      );
    });
  });
}

/** Tool-delegation edges — `agent.activates` (the `subagents:` list), unrelated to workflow order.
 * Layer 'subagents' (not 'core') so the Subagents toggle can hide the delegation lines
 * even between two otherwise-core workflow agents. */
function addDelegationEdges({ agentsInGraph, agentInGraph, addEdge }) {
  agentsInGraph.forEach(agent => {
    (agent.activates || []).forEach(targetName => {
      if (agentInGraph(targetName)) {
        addEdge(`agent:${agent.name}`, `agent:${targetName}`, 'agent_delegates', 'subagents');
      }
    });
  });
}

/** Sources/prompts/exposures are workflow nodes, not agent-owned — their nodes and edges are already
 * added by the workflow edge walk (`ensureWorkflowNode`), gated behind the same `sources`/`exposures`
 * layer toggles.
 *
 * Triggers, unlike sources/exposures, are workflow-owned (`workflows/*.yaml`'s `trigger:`), so
 * it's read off the selected workflow's own `trigger` and wired to that workflow's entry agent
 * (`workflow.agents[0]`). */
function addTriggerNodes({ workflow, agentInGraph, addNode, addEdge }) {
  const triggerMap = {};
  if (workflow && workflow.trigger && workflow.trigger.ref && workflow.agents && workflow.agents[0] && agentInGraph(workflow.agents[0])) {
    triggerMap[workflow.trigger.ref] = { trigger: workflow.trigger, entryAgent: workflow.agents[0] };
  }
  Object.entries(triggerMap).forEach(([ref, { trigger }]) => addNode(`trigger:${ref}`, ref, 'trigger', trigger.tags || [], 'trigger', 'triggers'));
  Object.entries(triggerMap).forEach(([ref, { entryAgent }]) => {
    addEdge(`trigger:${ref}`, `agent:${entryAgent}`, 'trigger_to_agent', 'triggers');
  });
}

/** Approval gate — one node per agent wired to an ``approvals:`` block: the flow
 * stops here for a human decision before continuing. Agent-owned, not
 * deduped across agents like sources/exposures/triggers, since each agent's own gate has its
 * own bypass/allowed_approvers config even when two agents point at the same resource. */
function addApprovalGates({ agentsInGraph, addNode, addEdge }) {
  agentsInGraph.forEach(agent => {
    if (agent.approvals && agent.approvals.present) {
      addNode(`approval:${agent.name}`, agent.approvals.resource_name || 'approval gate', 'approval_gate', [], 'approval_gate', 'approvals');
      addEdge(`agent:${agent.name}`, `approval:${agent.name}`, 'agent_to_approval_gate', 'approvals');
    }
  });
}

/** Only wire in context/mcp nodes actually used by an in-scope agent — otherwise every
 * project-wide context/mcp would clutter a single workflow's view regardless of relevance. */
function addContextNodes({ agentInGraph, addNode, addEdge }) {
  (DATA.contexts || []).forEach(ctx => {
    const consumers = (ctx.used_by || []).filter(consumer => {
      const cid = String(consumer || '');
      return cid.startsWith('agent:') && agentInGraph(cid.slice('agent:'.length));
    });
    if (!consumers.length) return;
    addNode(`context:${ctx.name}`, ctx.name, 'context', [], 'context', 'context');
    consumers.forEach(consumer => {
      const agentName = String(consumer).slice('agent:'.length);
      addEdge(`context:${ctx.name}`, `agent:${agentName}`, 'context_to_agent', 'context');
    });
  });
}

function addMcpNodes({ agentInGraph, addNode, addEdge }) {
  (DATA.mcps || []).forEach(m => {
    const consumers = (m.used_by || []).filter(agentName => agentInGraph(agentName));
    if (!consumers.length) return;
    addNode(`mcp:${m.name}`, m.name, 'mcp', [], 'mcp', 'mcp');
    consumers.forEach(agentName => {
      addEdge(`mcp:${m.name}`, `agent:${agentName}`, 'mcp_to_agent', 'mcp');
    });
  });
}

function addToolNodes({ agentsInGraph, addNode, addEdge }) {
  const toolMap = {};
  agentsInGraph.forEach(agent => {
    (agent.tools || []).forEach(toolName => {
      if (!toolMap[toolName]) toolMap[toolName] = true;
    });
  });
  Object.keys(toolMap).forEach(toolName => {
    addNode(`tool:${toolName}`, toolName, 'tool', [], 'tool', 'tools');
  });
  agentsInGraph.forEach(agent => {
    (agent.tools || []).forEach(toolName => {
      if (toolMap[toolName]) {
        addEdge(`tool:${toolName}`, `agent:${agent.name}`, 'tool_to_agent', 'tools');
      }
    });
  });
}

function addSkillNodes({ agentsInGraph, addNode, addEdge }) {
  const skillMap = {};
  agentsInGraph.forEach(agent => {
    (agent.skills || []).forEach(sk => {
      if (sk.name && !skillMap[sk.name]) skillMap[sk.name] = sk;
    });
  });
  Object.values(skillMap).forEach(sk => {
    addNode(`skill:${sk.name}`, sk.name, 'skill', [], 'skill', 'skill');
  });
  agentsInGraph.forEach(agent => {
    (agent.skills || []).forEach(sk => {
      if (sk.name && skillMap[sk.name]) {
        addEdge(`skill:${sk.name}`, `agent:${agent.name}`, 'agent_uses_skill', 'skill');
      }
    });
  });
}

/** Builds the Lineage graph for exactly one workflow (`workflowName`) — the graph never shows
 * more than one workflow's worth of dataflow at a time; see `resolveLineageWorkflow`. */
export function buildGraphElements(workflowName) {
  const { elements, addNode, addEdge } = createElementCollector();

  const workflow = (DATA.workflows || []).find(p => p.name === workflowName) || null;
  // membership is still project-wide — used only to show "also appears in" on the agent's
  // detail panel, never to decide what's drawn.
  const membership = workflowMembership();
  const agentByName = {};
  (DATA.agents || []).forEach(a => { agentByName[a.name] = a; });

  const { workflowAgentNames, agentInGraph } = resolveWorkflowScope(workflow, agentByName);
  const agentsInGraph = (DATA.agents || []).filter(agent => agentInGraph(agent.name));

  const nodeKinds = workflowNodeKinds();
  const { workflowNodeGraphId, ensureWorkflowNode } = createWorkflowNodeRegistry({ nodeKinds, addNode });
  const graphNodeId = name => (nodeKinds[name] && nodeKinds[name] !== 'agent')
    ? workflowNodeGraphId(name)
    : `agent:${name}`;
  const nodeInGraph = name => agentInGraph(name) || (nodeKinds[name] && nodeKinds[name] !== 'agent');

  const scope = {
    workflow, workflowAgentNames, membership, agentsInGraph, agentInGraph,
    nodeKinds, nodeInGraph, graphNodeId, ensureWorkflowNode, addNode, addEdge,
  };
  addAgentNodes(scope);
  addWorkflowEdges(scope);
  addDelegationEdges(scope);
  addTriggerNodes(scope);
  addApprovalGates(scope);
  addContextNodes(scope);
  addMcpNodes(scope);
  addToolNodes(scope);
  addSkillNodes(scope);

  return elements;
}
