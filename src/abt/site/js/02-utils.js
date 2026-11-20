import DOMPurify from 'dompurify';
import { marked } from 'marked';
import { hljs } from './vendor.js';

(function () {
  window.ABT = window.ABT || {};
// ── helpers ────────────────────────────────────────────────────────────────
function shortModel(m) {
  return m.replace(/^eu\.anthropic\./, '').replace(/^anthropic\./, '');
}
function escapeHtml(s) {
  if (s == null || s === false) return '';
  let str = s;
  if (typeof str !== 'string') {
    if (typeof str === 'number' || typeof str === 'boolean') str = String(str);
    else {
      try { str = JSON.stringify(str); } catch (_e) { str = String(str); }
    }
  }
  if (!str) return '';
  return str
    .replace(/&/g,'&amp;')
    .replace(/</g,'&lt;')
    .replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;')
    .replace(/'/g,'&#39;');
}
function displayConfigPath(path) {
  const p = String(path || '');
  return p.startsWith('agents/') ? p.slice('agents/'.length) : p;
}
/** Display temperature in the docs UI; unset values show as ``none``. */
function formatTemperature(value) {
  return value != null ? String(value) : 'none';
}
function promptBlock(label, content, preClass = '') {
  if (!content) return '';
  const cls = preClass ? `prompt-block ${preClass}` : 'prompt-block';
  return `<details class="prompt-details">
    <summary>${escapeHtml(label)}</summary>
    <pre class="${cls}">${escapeHtml(content)}</pre>
  </details>`;
}

// Wire highlight.js into marked once at startup so fenced code blocks get syntax colours.
marked.use({
  renderer: {
    code({ text, lang }) {
      try {
        const language = hljs.getLanguage(lang || '') ? lang : 'plaintext';
        const highlighted = hljs.highlight(text, { language }).value;
        return `<pre><code class="hljs language-${language}">${highlighted}</code></pre>\n`;
      } catch (_e) {
        return `<pre><code>${escapeHtml(text)}</code></pre>\n`;
      }
    },
  },
});

/** Render markdown to sanitized HTML (system tasks, prompt bodies, skills). */
function markdownToSafeHtml(md) {
  const raw = String(md || '');
  if (!raw) return '';
  try {
    const html = marked.parse(raw, { gfm: true, breaks: false });
    return DOMPurify.sanitize(html, { USE_PROFILES: { html: true } });
  } catch (_e) {
    return `<pre class="prompt-block">${escapeHtml(raw)}</pre>`;
  }
}

/** Collapsible block with markdown-rendered body (like a .md preview in the docs UI). */
function promptMarkdownBlock(label, content) {
  if (!content) return '';
  return `<details class="prompt-details">
    <summary>${escapeHtml(label)}</summary>
    <div class="prompt-block-md">${markdownToSafeHtml(content)}</div>
  </details>`;
}
function testCasesSection(tests) {
  if (!tests || !tests.length) return '';
  const total = tests.length;
  const assertCount = tests.reduce((n, t) => n + (t.assertions || []).length, 0);
  return `<div class="section">
    <div class="section-title">Tests <span class="test-count-badge">${total} case${total !== 1 ? 's' : ''} · ${assertCount} check${assertCount !== 1 ? 's' : ''}</span></div>
    <div class="test-cases-list">
    ${tests.map(t => `
      <details class="test-case-details">
        <summary class="test-case-summary">
          <span class="test-case-name">${escapeHtml(t.name)}</span>
          <span class="test-case-badge">${(t.assertions || []).length} check${(t.assertions || []).length !== 1 ? 's' : ''}</span>
        </summary>
        <div class="test-case-body">
          <div class="test-field">
            <div class="test-field-label">Prompt</div>
            <div class="test-field-value">${escapeHtml(t.prompt)}</div>
          </div>
          <div class="test-field">
            <div class="test-field-label">Checks</div>
            ${(t.assertions || []).map(a => {
              const judged = a.judged === true;
              const kindLine = judged ? 'yes/no judge' : 'deterministic';
              const bodyText = a.summary != null && a.summary !== '' ? a.summary : (a.criteria || '');
              const tempLine = `<span>temp: ${escapeHtml(formatTemperature(a.temperature))}</span>`;
              const metaBlock = judged
                ? `<div class="test-assertion-meta">
                  <span>judge: ${escapeHtml(a.model_id || '(profile default)')}</span>
                  ${tempLine}
                </div>`
                : '';
              return `
              <div class="test-assertion-card">
                <div class="test-assertion-header">
                  <span class="chip tool">${escapeHtml(a.type)}</span>
                  <span class="test-assertion-threshold">${kindLine}</span>
                </div>
                <div class="test-assertion-criteria">${escapeHtml(bodyText)}</div>
                ${metaBlock}
              </div>
            `;
            }).join('')}
          </div>
        </div>
      </details>
    `).join('')}
    </div>
  </div>`;
}

function fewShotSection(fewShots) {
  const rows = (fewShots || []).filter(fs => fs && fs.content);
  return `<div class="section">
    <div class="section-title">Few-shot trajectories (${rows.length})</div>
    ${rows.length
      ? rows.map((fs, i) => promptMarkdownBlock(fs.label || `Trajectory ${i + 1}`, fs.content)).join('')
      : '<span class="empty">none</span>'}
  </div>`;
}
function toolEntryLabel(entry) {
  if (entry == null || entry === '') return '';
  if (typeof entry === 'string') return entry;
  if (typeof entry === 'object' && !Array.isArray(entry)) {
    const keys = Object.keys(entry);
    if (keys.length === 1) return keys[0];
    try { return JSON.stringify(entry); } catch (_e) { return String(entry); }
  }
  return String(entry);
}
function chipGroup(items, cls) {
  if (!items || items.length === 0) return '<span class="empty">none</span>';
  return '<div class="chip-group">' +
    items.map(t => `<span class="chip ${cls}">${escapeHtml(toolEntryLabel(t))}</span>`).join('') +
    '</div>';
}
/** Credentials namespace as a single tool-styled chip (Sources / Exposures). */
function credentialsChips(ns) {
  const v = String(ns || '').trim();
  if (!v) return '<span class="empty">none</span>';
  return `<div class="chip-group"><span class="chip tool">${escapeHtml(v)}</span></div>`;
}
/** One row per context provider (name + YAML options). */
function skillCards(skills) {
  if (!skills || skills.length === 0) return '<span class="empty">none</span>';
  return '<div class="skill-cards">' + skills.map(s => {
    return `<div class="skill-card">
      <div class="sk-header">
        <div class="sk-name">${escapeHtml(s.path)}</div>
      </div>
      <div class="sk-desc">${escapeHtml(s.description)}</div>
      <div class="sk-keywords">${(s.keywords||[]).map(k => `<span class="sk-kw">${escapeHtml(k)}</span>`).join('')}</div>
      ${s.content ? promptMarkdownBlock('Skill content', s.content) : ''}
    </div>`;
  }).join('') + '</div>';
}
/** Stable accent class from string key (agent name or MCP source name). No hardcoded vendor list. */
function cardAccentClass(key) {
  if (key == null || key === '') return 'default';
  const s = String(key);
  let h = 0;
  for (let i = 0; i < s.length; i++) {
    h = ((h << 5) - h) + s.charCodeAt(i);
    h |= 0;
  }
  return 'ac' + (Math.abs(h) % 6);
}

/** Workflow-relative framing: order lives exclusively in `workflows/*.yaml`, so an agent's position is expressed
 * relative to the workflow(s) it belongs to (`agent.workflow_memberships`, from `workflow_agent_names()`/
 * `workflow_agent_edges()` in collector.py), never via `activates`/`child_map`. */
function workflowMemberships(agent) {
  return agent.workflow_memberships || [];
}

function workflowPredecessorNames(agent) {
  const seen = new Set();
  workflowMemberships(agent).forEach(m => (m.predecessors || []).forEach(n => seen.add(n)));
  return [...seen];
}

function workflowSuccessorNames(agent) {
  const seen = new Set();
  workflowMemberships(agent).forEach(m => (m.successors || []).forEach(n => seen.add(n)));
  return [...seen];
}

function workflowMembershipCard(membership) {
  const cls = cardAccentClass(membership.workflow);
  const predecessors = membership.predecessors || [];
  const successors = membership.successors || [];
  const runsAfter = predecessors.length
    ? `<div class="sa-desc">runs after ${predecessors.map(n => `<code>${escapeHtml(n)}</code>`).join(', ')} in <code>${escapeHtml(membership.workflow)}</code></div>`
    : '';
  const nextLabel = successors.length > 1 ? 'branches to' : 'runs before';
  const runsBefore = successors.length
    ? `<div class="sa-desc">${nextLabel} ${successors.map(n => `<code>${escapeHtml(n)}</code>`).join(', ')} in <code>${escapeHtml(membership.workflow)}</code></div>`
    : '';
  return `<div class="sa-card ${cls}">
      <div class="sa-header">
        <span class="sa-badge">step ${escapeHtml(String(membership.step))}</span>
        <span class="sa-name">workflow <code>${escapeHtml(membership.workflow)}</code></span>
      </div>
      ${runsAfter}
      ${runsBefore}
    </div>`;
}

  Object.assign(window.ABT, {
    shortModel, escapeHtml, displayConfigPath, formatTemperature, promptBlock, markdownToSafeHtml, promptMarkdownBlock,
    testCasesSection, fewShotSection, chipGroup, credentialsChips,
    skillCards, cardAccentClass, workflowMemberships, workflowPredecessorNames, workflowSuccessorNames,
    workflowMembershipCard,
  });
})();
