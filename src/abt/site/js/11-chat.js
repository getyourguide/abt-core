(function () {
  window.ABT = window.ABT || {};
  const DATA = window.ABT.DATA;
  const { escapeHtml, markdownToSafeHtml, workflowSuccessorNames } = window.ABT;
// ── ASSISTANT DRAWER ────────────────────────────────────────────────────────
let __abtChatApiOk = false;
let __abtChatActiveId = null;
// Per conversation: messages sent while a reply streams, which that reply answers.
const __abtSteered = {};
let __abtDrawerOpen = false;

/** Client-only chat persistence (localStorage). Server never stores threads. */
const CLIENT_CHAT_KEY = 'abt.docs.clientChat.v1';

function _loadClientChatStore() {
  try {
    const raw = localStorage.getItem(CLIENT_CHAT_KEY);
    if (!raw) return { conversations: [] };
    const j = JSON.parse(raw);
    return { conversations: Array.isArray(j.conversations) ? j.conversations : [] };
  } catch (_e) {
    return { conversations: [] };
  }
}

function _saveClientChatStore(store) {
  try {
    localStorage.setItem(CLIENT_CHAT_KEY, JSON.stringify(store));
  } catch (_e) { /* quota / private mode */ }
}

function _newLocalConversation(agentName, mode) {
  const id = (typeof crypto !== 'undefined' && crypto.randomUUID)
    ? crypto.randomUUID()
    : `c-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
  const an = agentName || '__docs__';
  const md = mode || 'docs';
  const title = (an && an !== '__docs__') ? an : 'Docs assistant';
  return {
    id,
    agent_name: an,
    mode: md,
    title,
    created_at: new Date().toISOString(),
    messages: [],
  };
}

function _findConversation(id) {
  const { conversations } = _loadClientChatStore();
  return conversations.find(c => c.id === id) || null;
}

function _upsertConversation(conv) {
  const store = _loadClientChatStore();
  const i = store.conversations.findIndex(c => c.id === conv.id);
  if (i >= 0) store.conversations[i] = conv;
  else store.conversations.unshift(conv);
  _saveClientChatStore(store);
}

function _deleteConversationById(id) {
  const store = _loadClientChatStore();
  store.conversations = store.conversations.filter(c => c.id !== id);
  _saveClientChatStore(store);
}

function _trimTitleFromUserText(text) {
  let t = String(text || '').trim().replace(/\n/g, ' ');
  if (t.length > 72) t = t.slice(0, 69) + '…';
  return t || 'Chat';
}

// ── Context-awareness: returns a string describing the current view ────────
function getCurrentViewContext() {
  // Check all sources in priority order — don't gate on active tab since
  // the chat drawer can be open alongside any tab.
  const kind = window.ABT.getResourceKind ? window.ABT.getResourceKind() : null;

  // 1. Agent selection (Catalog tab resource kind == agent)
  if (kind === 'agent') {
    const name = window.ABT.selectedBuildAgent || window.ABT.selectedAgentSidebar;
    if (name) {
      const agent = (window.ABT.AGENT_BY_NAME || {})[name];
      const desc = agent?.description ? `: ${agent.description}` : '';
      return `[Context: viewing agent "${name}"${desc}] `;
    }
  }

  // 2. Workflow selection (most common case)
  const wfName = window.ABT.selectedBuildWorkflow || window.ABT.selectedWorkflowSidebar;
  if (wfName) return `[Context: viewing workflow "${wfName}"] `;

  // 3. Other tabs
  const activeTab = document.querySelector('.tab-btn.active')?.dataset.tab;
  if (activeTab === 'skills') {
    const name = window.ABT.selectedSkillSidebar;
    if (name) {
      const skill = (DATA.skills || []).find(s => s.name === name);
      const desc = skill?.description ? `: ${skill.description}` : '';
      return `[Context: viewing skill "${name}"${desc}] `;
    }
  }
  if (activeTab === 'contexts') {
    const name = window.ABT.selectedContextSidebar;
    if (name) return `[Context: viewing context resource "${name}"] `;
  }
  if (activeTab === 'handlers') {
    const name = window.ABT.selectedHandlerSidebar;
    if (name) return `[Context: viewing handler "${name}"] `;
  }
  if (activeTab === 'mcps') {
    const name = window.ABT.selectedMcpSidebar;
    if (name) return `[Context: viewing MCP source "${name}"] `;
  }
  if (activeTab === 'agents') {
    const node = window.ABT.lineageSelectedNode;
    if (node) return `[Context: viewing "${node}" in the lineage graph] `;
  }
  return '';
}

function _updateModeBar(agentName) {
  const nameEl = document.getElementById('chat-mode-name');
  const btn = document.getElementById('chat-mode-change-btn');
  if (!nameEl) return;
  if (agentName && agentName !== '__docs__') {
    nameEl.textContent = agentName;
    if (btn) btn.textContent = 'Change agent';
  } else {
    nameEl.textContent = 'Docs assistant';
    if (btn) btn.textContent = 'Use an agent';
  }
}

function toggleAssistantDrawer(forceOpen) {
  const drawer = document.getElementById('assistant-drawer');
  const fab = document.getElementById('assistant-fab');
  if (!drawer) return;
  __abtDrawerOpen = forceOpen !== undefined ? !!forceOpen : !__abtDrawerOpen;
  drawer.classList.toggle('open', __abtDrawerOpen);
  if (fab) fab.classList.toggle('drawer-open', __abtDrawerOpen);
  if (__abtDrawerOpen) {
    loadChatConversations();
    document.getElementById('chat-input')?.focus();
  }
}

async function probeChatApi() {
  try {
    const r = await fetch('/api/health', { method: 'GET' });
    __abtChatApiOk = r.ok;
  } catch (_e) {
    __abtChatApiOk = false;
  }
  const banner = document.getElementById('chat-offline-banner');
  const fab = document.getElementById('assistant-fab');
  const hint = document.getElementById('chat-hint');
  if (banner) banner.hidden = __abtChatApiOk;
  if (fab) fab.classList.toggle('assistant-offline', !__abtChatApiOk);
  if (hint) {
    hint.textContent = __abtChatApiOk
      ? 'Conversations are stored in this browser only.'
      : 'Chat requires a running server. Run: abt docs serve (install abt-core[serve] if needed).';
  }
}

function closeChatAgentModal() {
  const m = document.getElementById('chat-agent-modal');
  if (m) m.hidden = true;
}

function loadChatConversations() {
  const ul = document.getElementById('chat-conv-list');
  if (!ul) return;
  const rows = _loadClientChatStore().conversations;
  ul.innerHTML = rows.map(c =>
    `<li class="chat-conv-item" data-id="${escapeHtml(c.id)}" data-agent="${escapeHtml(c.agent_name)}"><button type="button" class="chat-conv-btn">${escapeHtml(c.title || c.agent_name)}<span class="chat-conv-sub">${escapeHtml(c.agent_name === '__docs__' ? 'Docs assistant' : c.agent_name)}</span></button><button type="button" class="chat-conv-del" data-del="${escapeHtml(c.id)}" title="Delete">×</button></li>`,
  ).join('');
  ul.querySelectorAll('.chat-conv-btn').forEach(btn => {
    btn.addEventListener('click', () => openChatConversation(btn.closest('.chat-conv-item').dataset.id));
  });
  ul.querySelectorAll('.chat-conv-del').forEach(btn => {
    btn.addEventListener('click', ev => {
      ev.stopPropagation();
      deleteChatConversation(btn.getAttribute('data-del'));
    });
  });
}

function deleteChatConversation(id) {
  if (!id) return;
  _deleteConversationById(id);
  if (__abtChatActiveId === id) {
    __abtChatActiveId = null;
    renderChatMessages([]);
    _updateModeBar('');
  }
  loadChatConversations();
}

function openChatConversation(id) {
  if (!id) return;
  __abtChatActiveId = id;
  document.querySelectorAll('.chat-conv-item').forEach(li => li.classList.toggle('active', li.dataset.id === id));
  const activeItem = document.querySelector(`.chat-conv-item[data-id="${CSS.escape(id)}"]`);
  const agentName = activeItem?.dataset.agent || '';
  _updateModeBar(agentName);
  const w = document.getElementById('chat-input-wrap');
  if (w) w.hidden = false;
  const conv = _findConversation(id);
  renderChatMessages(conv?.messages || []);
}

// ── JSON-aware response renderer ──────────────────────────────────────────
const _MSG_KEYS = ['message', 'text', 'content', 'response', 'answer', 'output', 'result'];
const _SCORE_KEYS = new Set(['score', 'confidence', 'probability', 'certainty', 'relevance']);

function parseAssistantJsonPayload(raw) {
  if (!raw) return null;
  let s = String(raw).trim();
  s = s.replace(/^```(?:json)?\s*/i, '').replace(/\s*```\s*$/i, '').trim();
  if ((s.startsWith('{') && s.endsWith('}')) || (s.startsWith('[') && s.endsWith(']'))) {
    try { return JSON.parse(s); } catch (_) { /* continue */ }
  }
  const start = s.indexOf('{');
  if (start < 0) return null;
  let depth = 0;
  for (let i = start; i < s.length; i++) {
    const c = s[i];
    if (c === '{') depth++;
    else if (c === '}') {
      depth--;
      if (depth === 0) {
        try { return JSON.parse(s.slice(start, i + 1)); } catch (_) { return null; }
      }
    }
  }
  return null;
}

function _scoreChipLabel(key) {
  if (key === 'score') return 'Score';
  if (key === 'confidence') return 'Confidence';
  return key.replace(/_/g, ' ');
}

function renderStructuredResponse(obj) {
  if (typeof obj !== 'object' || obj === null || Array.isArray(obj)) {
    return `<pre class="prompt-block">${escapeHtml(JSON.stringify(obj, null, 2))}</pre>`;
  }
  let msgKey = null;
  for (const k of _MSG_KEYS) {
    if (k in obj && (typeof obj[k] === 'string' || typeof obj[k] === 'number')) { msgKey = k; break; }
  }
  if (!msgKey) {
    return `<pre class="prompt-block">${escapeHtml(JSON.stringify(obj, null, 2))}</pre>`;
  }
  let html = markdownToSafeHtml(String(obj[msgKey]));
  const extras = Object.entries(obj).filter(([k]) => k !== msgKey);
  if (extras.length) {
    html += '<div class="chat-response-footer">';
    for (const [k, v] of extras) {
      if (_SCORE_KEYS.has(k) && typeof v === 'number' && Number.isFinite(v)) {
        const label = _scoreChipLabel(k);
        const inner = v >= 0 && v <= 1
          ? `<strong>${Math.round(v * 100)}%</strong>`
          : `<strong>${v}</strong>`;
        html += `<span class="chat-footer-chip">${escapeHtml(label)}&nbsp;${inner}</span>`;
      } else {
        html += `<span class="chat-footer-chip">${escapeHtml(k)}: ${escapeHtml(String(v))}</span>`;
      }
    }
    html += '</div>';
  }
  return html;
}

function renderChatResponseText(text) {
  if (!text) return '';
  const parsed = parseAssistantJsonPayload(text);
  if (parsed !== null) return renderStructuredResponse(parsed);
  return markdownToSafeHtml(text);
}

function renderChatTokenFooter(tokensIn, tokensOut) {
  const tin = Number(tokensIn) || 0;
  const tout = Number(tokensOut) || 0;
  if (tin <= 0 && tout <= 0) return '';
  const chips = [];
  if (tin > 0) chips.push(`<span class="chat-footer-chip">tokens in <strong>${tin}</strong></span>`);
  if (tout > 0) chips.push(`<span class="chat-footer-chip">tokens out <strong>${tout}</strong></span>`);
  return `<div class="chat-response-footer chat-response-footer--tokens">${chips.join('')}</div>`;
}

function renderAssistantBubbleInner(m) {
  const body = renderChatResponseText(m.content || '');
  return body + renderChatTokenFooter(m.tokens_in, m.tokens_out);
}

function renderChatMessages(messages) {
  const box = document.getElementById('chat-messages');
  if (!box) return;
  box.innerHTML = (messages || []).map(m => {
    const role = m.role === 'user' ? 'user' : 'assistant';
    const inner = role === 'assistant'
      ? renderAssistantBubbleInner(m)
      : escapeHtml(m.content || '');
    return `<div class="chat-bubble chat-bubble--${role}"><div class="chat-bubble-inner">${inner}</div></div>`;
  }).join('');
  box.scrollTop = box.scrollHeight;
}

async function sendChatMessage() {
  const inp = document.getElementById('chat-input');
  if (!inp || !__abtChatApiOk) return;
  const text = inp.value.trim();
  if (!text) return;

  let conv = __abtChatActiveId ? _findConversation(__abtChatActiveId) : null;
  if (!conv) {
    conv = _newLocalConversation('', 'docs');
    _upsertConversation(conv);
    __abtChatActiveId = conv.id;
    loadChatConversations();
    document.querySelectorAll('.chat-conv-item').forEach(li => li.classList.toggle('active', li.dataset.id === conv.id));
    _updateModeBar('');
  }

  const history = (conv.messages || []).map(m => ({ role: m.role, content: m.content || '' }));
  const isDocs = conv.agent_name === '__docs__' || conv.mode === 'docs';
  const viewContext = getCurrentViewContext();
  const messageWithContext = viewContext ? viewContext + text : text;
  const payload = {
    message: messageWithContext,
    history,
    mode: isDocs ? 'docs' : 'agent',
    agent_name: isDocs ? '' : conv.agent_name,
    thread_id: conv.id,
  };

  inp.value = '';
  const box = document.getElementById('chat-messages');
  if (!box) return;
  box.insertAdjacentHTML(
    'beforeend',
    `<div class="chat-bubble chat-bubble--user"><div class="chat-bubble-inner">${escapeHtml(text)}</div></div>` +
    '<div class="chat-bubble chat-bubble--assistant"><div class="chat-bubble-inner chat-streaming"><span class="chat-stream-target"></span><span class="stream-cursor">▍</span></div></div>',
  );
  box.scrollTop = box.scrollHeight;
  // This request's own placeholder: an earlier reply may still be streaming into another one.
  const placeholder = box.lastElementChild;
  const target = placeholder && placeholder.querySelector('.chat-stream-target');
  let acc = '';

  try {
    const res = await fetch('/api/chat/message', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    if (res.status === 202) {
      // The reply is still streaming in the first request: this message was handed to that run, which
      // answers it there, so there is no stream of its own to show.
      if (placeholder) placeholder.remove();
      (__abtSteered[__abtChatActiveId] = __abtSteered[__abtChatActiveId] || []).push({ text, sent: messageWithContext });
      return;
    }
    if (!res.ok || !res.body) {
      const errMsg = `Error ${res.status}`;
      const wrap = target && target.closest('.chat-bubble-inner');
      if (wrap) { wrap.classList.remove('chat-streaming'); wrap.textContent = errMsg; }
      else if (target) target.textContent = errMsg;
      return;
    }
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let evName = 'message';
        const dataLines = [];
        for (const line of block.split('\n')) {
          if (line.startsWith('event:')) evName = line.slice(6).trim();
          else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
        }
        const dataStr = dataLines.join('');
        if (evName === 'token') {
          try {
            const o = JSON.parse(dataStr);
            acc += o.t || '';
            if (target) target.textContent = acc;
          } catch (_x) { /* ignore */ }
        } else if (evName === 'complete') {
          try {
            const o = JSON.parse(dataStr);
            const finalText = (o.text || acc || '').trim();
            const wrap = target && target.closest('.chat-bubble-inner');
            if (wrap) {
              wrap.classList.remove('chat-streaming');
              const body = renderChatResponseText(finalText || o.error || '(empty)');
              const tk = renderChatTokenFooter(o.input_tokens, o.output_tokens);
              wrap.innerHTML = body + tk;
            }
            const c = _findConversation(__abtChatActiveId);
            if (c) {
              const tsm = new Date().toISOString();
              const isFirstTurn = c.messages.length === 0;
              // Messages sent while this reply streamed were answered in it: they sit between question and answer.
              const steeredTurns = (__abtSteered[__abtChatActiveId] || []).map(m => ({ role: 'user', content: m.text, timestamp: tsm }));
              __abtSteered[__abtChatActiveId] = [];
              c.messages.push(
                { role: 'user', content: text, timestamp: tsm },
                ...steeredTurns,
                {
                  role: 'assistant',
                  content: finalText || o.error || '(empty)',
                  timestamp: tsm,
                  tokens_in: o.input_tokens,
                  tokens_out: o.output_tokens,
                },
              );
              if (isFirstTurn) {
                c.title = _trimTitleFromUserText(text);
              }
              _upsertConversation(c);
              loadChatConversations();
            }
          } catch (_x) {
            const wrap = target && target.closest('.chat-bubble-inner');
            if (wrap) {
              wrap.classList.remove('chat-streaming');
              wrap.innerHTML = renderChatResponseText(acc);
            }
          }
        } else if (evName === 'steer_undelivered') {
          try {
            const o = JSON.parse(dataStr);
            // Unread: the user sends it again, so it must not also be recorded as answered.
            __abtSteered[__abtChatActiveId] = (__abtSteered[__abtChatActiveId] || []).filter(m => m.sent !== o.t);
            box.insertAdjacentHTML(
              'beforeend',
              `<div class="chat-bubble chat-bubble--system"><div class="chat-bubble-inner">The agent finished before reading “${escapeHtml(o.t || '')}”. Send it again to run it as a new message.</div></div>`,
            );
          } catch (_x) { /* ignore */ }
        } else if (evName === 'confirmation_required') {
          try {
            const o = JSON.parse(dataStr);
            _renderConfirmationPrompt(box, conv, o);
          } catch (_x) { /* ignore */ }
        } else if (evName === 'confirmation_resolved') {
          try {
            const o = JSON.parse(dataStr);
            _resolveConfirmationPrompt(box, o.request_id, o.approved);
          } catch (_x) { /* ignore */ }
        } else if (evName === 'error') {
          // The reply the steered messages were handed to failed: they belong to no later reply.
          __abtSteered[__abtChatActiveId] = [];
          try {
            const o = JSON.parse(dataStr);
            if (target) target.textContent = o.message || 'Error';
          } catch (_x) {
            if (target) target.textContent = 'Error';
          }
        }
      }
      box.scrollTop = box.scrollHeight;
    }
  } catch (e) {
    __abtSteered[__abtChatActiveId] = [];
    const wrap = target && target.closest('.chat-bubble-inner');
    if (wrap) { wrap.classList.remove('chat-streaming'); wrap.textContent = String(e); }
    else if (target) target.textContent = String(e);
  }
}

function _renderConfirmationPrompt(box, conv, payload) {
  if (!box || !conv || !payload) return;
  const reqId = payload.request_id || '';
  const toolName = payload.tool_name || '(unknown tool)';
  const args = payload.tool_args || {};
  const argsStr = Object.keys(args).length
    ? Object.entries(args).map(([k, v]) => `${escapeHtml(k)}=${escapeHtml(JSON.stringify(v))}`).join(', ')
    : '';
  const callStr = argsStr ? `${escapeHtml(toolName)}(${argsStr})` : escapeHtml(toolName);
  const agentNote = payload.agent_name ? ` <span class="confirm-agent-name">(${escapeHtml(payload.agent_name)})</span>` : '';
  box.insertAdjacentHTML(
    'beforeend',
    `<div class="chat-bubble chat-bubble--system chat-confirmation" data-request-id="${escapeHtml(reqId)}">
      <div class="chat-bubble-inner chat-confirm-prompt">
        <span class="confirm-icon">🔐</span>
        <span class="confirm-label">Approve tool call:${agentNote}</span>
        <code class="confirm-tool-call">${callStr}</code>
        <div class="confirm-buttons">
          <button class="confirm-btn confirm-approve" data-conv-id="${escapeHtml(conv.id)}" data-request-id="${escapeHtml(reqId)}" data-approved="true">Approve</button>
          <button class="confirm-btn confirm-deny" data-conv-id="${escapeHtml(conv.id)}" data-request-id="${escapeHtml(reqId)}" data-approved="false">Deny</button>
        </div>
      </div>
    </div>`,
  );
  box.scrollTop = box.scrollHeight;
  // Attach click handlers to the just-inserted buttons.
  box.querySelectorAll(`.chat-confirmation[data-request-id="${CSS.escape(reqId)}"] .confirm-btn`).forEach(btn => {
    btn.addEventListener('click', async () => {
      const convId = btn.dataset.convId;
      const rId = btn.dataset.requestId;
      const approved = btn.dataset.approved === 'true';
      await _postConfirmDecision(convId, rId, approved);
    }, { once: true });
  });
}

async function _postConfirmDecision(convId, requestId, approved) {
  try {
    await fetch(`/api/conversations/${encodeURIComponent(convId)}/confirm`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ request_id: requestId, approved }),
    });
  } catch (_e) { /* server will deny on timeout */ }
}

function _resolveConfirmationPrompt(box, requestId, approved) {
  if (!box || !requestId) return;
  const el = box.querySelector(`.chat-confirmation[data-request-id="${CSS.escape(requestId)}"]`);
  if (!el) return;
  const inner = el.querySelector('.chat-confirm-prompt');
  if (inner) {
    const label = approved ? '✅ Approved' : '❌ Denied';
    const btnArea = inner.querySelector('.confirm-buttons');
    if (btnArea) btnArea.remove();
    inner.insertAdjacentHTML('beforeend', `<span class="confirm-resolved ${approved ? 'confirm-resolved--approved' : 'confirm-resolved--denied'}">${label}</span>`);
    el.classList.add('chat-confirmation--resolved');
  }
}

/** Walks workflow successors (agents that run next, within the same `workflows/*.yaml`
 * workflow) *depth* hops out from *agentName*, for the chat context builder. Order lives
 * exclusively in `workflows/*.yaml`, not in per-agent activation chains. */
function _collectAgentsWithDepth(agentName, depth) {
  const agentMap = {};
  (DATA.agents || []).forEach(a => { agentMap[a.name] = a; });
  if (!agentMap[agentName]) return [];
  const result = [agentName];
  const seen = new Set(result);
  let frontier = [agentName];
  for (let lvl = 0; lvl < depth; lvl++) {
    const next = [];
    for (const name of frontier) {
      const a = agentMap[name];
      if (!a) continue;
      for (const depName of workflowSuccessorNames(a)) {
        if (!seen.has(depName) && agentMap[depName]) {
          seen.add(depName);
          result.push(depName);
          next.push(depName);
        }
      }
    }
    frontier = next;
    if (!frontier.length) break;
  }
  return result;
}

function _updateDepthPreview() {
  const nameEl = document.getElementById('chat-agent-input');
  const depthEl = document.getElementById('chat-agent-depth');
  const previewEl = document.getElementById('chat-depth-preview');
  if (!previewEl) return;
  const name = (nameEl?.value || '').trim();
  const depth = parseInt(depthEl?.value || '0', 10);
  if (!name) { previewEl.textContent = ''; return; }
  const names = _collectAgentsWithDepth(name, depth);
  if (!names.length) {
    previewEl.textContent = 'Agent not found';
  } else if (names.length === 1) {
    previewEl.textContent = `1 conversation`;
  } else {
    previewEl.textContent = `${names.length} conversations (${names.join(', ')})`;
  }
}

function initChat() {
  // FAB toggle
  document.getElementById('assistant-fab')?.addEventListener('click', () => toggleAssistantDrawer());
  document.getElementById('assistant-drawer-close')?.addEventListener('click', () => toggleAssistantDrawer(false));

  // Close drawer on Escape
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && __abtDrawerOpen) toggleAssistantDrawer(false);
  });

  function _openAgentModal() {
    if (!__abtChatApiOk) return;
    const dl = document.getElementById('chat-agent-datalist');
    if (dl) {
      dl.innerHTML = (DATA.agents || []).map(a => `<option value="${escapeHtml(a.name)}">`).join('');
    }
    const nameEl = document.getElementById('chat-agent-input');
    const depthEl = document.getElementById('chat-agent-depth');
    if (nameEl) {
      nameEl.oninput = _updateDepthPreview;
      // Pre-fill from current view (user can clear/change)
      const activeTab = document.querySelector('.tab-btn.active')?.dataset.tab;
      let prefill = '';
      if (activeTab === 'catalog') {
        const kind = window.ABT.getResourceKind && window.ABT.getResourceKind();
        if (kind === 'agent' && (window.ABT.selectedBuildAgent || window.ABT.selectedAgentSidebar)) {
          prefill = window.ABT.selectedBuildAgent || window.ABT.selectedAgentSidebar;
        }
      } else if (activeTab === 'agents' && window.ABT.lineageSelectedNode) {
        const nodeId = window.ABT.lineageSelectedNode;
        const agentName = nodeId.startsWith('agent:') ? nodeId.slice(6) : nodeId;
        if ((window.ABT.AGENT_BY_NAME || {})[agentName]) prefill = agentName;
      }
      nameEl.value = prefill;
    }
    if (depthEl) { depthEl.value = '0'; depthEl.oninput = _updateDepthPreview; }
    _updateDepthPreview();
    const m = document.getElementById('chat-agent-modal');
    if (m) m.hidden = false;
    nameEl?.focus();
  }

  // "+ New chat" starts a blank docs-assistant session immediately (no modal needed)
  document.getElementById('chat-new-btn')?.addEventListener('click', () => {
    __abtChatActiveId = null;
    renderChatMessages([]);
    _updateModeBar('');
    document.querySelectorAll('.chat-conv-item').forEach(li => li.classList.remove('active'));
    document.getElementById('chat-input')?.focus();
  });
  // "Use an agent" / "Change agent" still opens the modal
  document.getElementById('chat-mode-change-btn')?.addEventListener('click', _openAgentModal);

  document.getElementById('chat-start-btn')?.addEventListener('click', () => {
    const name = (document.getElementById('chat-agent-input')?.value || '').trim();
    if (!name) return;
    const depth = parseInt(document.getElementById('chat-agent-depth')?.value || '0', 10);
    const names = _collectAgentsWithDepth(name, isNaN(depth) ? 0 : depth);
    if (!names.length) { console.warn('[abt chat] agent not found:', name); return; }
    closeChatAgentModal();
    let lastId = null;
    for (const agentName of names) {
      const conv = _newLocalConversation(agentName, 'agent');
      _upsertConversation(conv);
      lastId = conv.id;
    }
    loadChatConversations();
    if (lastId) openChatConversation(lastId);
  });

  document.getElementById('chat-send-btn')?.addEventListener('click', sendChatMessage);
  document.getElementById('chat-input')?.addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault();
      sendChatMessage();
    }
  });
  probeChatApi().then(() => loadChatConversations());
}
initChat();

  window.toggleAssistantDrawer = toggleAssistantDrawer;
  window.closeChatAgentModal = closeChatAgentModal;
})();
