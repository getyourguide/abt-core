/* The workflow dropdown of the Lineage tab: closed it shows the workflow in the graph, opened it lists every
 * workflow, and typing narrows the list. Picking one calls `onPick`, which switches the graph. The input's own
 * `change` event is not used: browsers fire it on blur, which would switch to a half-typed name the user
 * abandoned. Follows the ARIA combobox pattern with a listbox popup. */

const OPTION_ID = index => `graph-workflow-opt-${index}`;

let names = [];
let shown = [];
let active = -1;
let onPick = () => {};

const input = () => document.getElementById('graph-workflow-filter');
const list = () => document.getElementById('graph-workflow-list');
const current = () => window.ABT.selectedLineageWorkflow || '';
const isOpen = () => !list().hidden;

// Matched text is wrapped through the DOM, never markup: workflow names come from the project.
function optionLabel(name, query) {
  const frag = document.createDocumentFragment();
  const at = query ? name.toLowerCase().indexOf(query.toLowerCase()) : -1;
  if (at < 0) {
    frag.append(name);
    return frag;
  }
  const mark = document.createElement('mark');
  mark.textContent = name.slice(at, at + query.length);
  frag.append(name.slice(0, at), mark, name.slice(at + query.length));
  return frag;
}

function setActive(index) {
  active = index;
  const options = list().querySelectorAll('[role="option"]');
  options.forEach((el, i) => el.classList.toggle('active', i === index));
  const el = options[index];
  if (el) {
    input().setAttribute('aria-activedescendant', el.id);
    // jsdom has no layout, so the call is optional there.
    el.scrollIntoView?.({ block: 'nearest' });
  } else {
    input().removeAttribute('aria-activedescendant');
  }
}

function render(query) {
  const q = query.trim().toLowerCase();
  shown = names.filter(n => n.toLowerCase().includes(q));
  const ul = list();
  ul.replaceChildren();
  shown.forEach((name, i) => {
    const li = document.createElement('li');
    li.id = OPTION_ID(i);
    li.setAttribute('role', 'option');
    li.setAttribute('aria-selected', name === current() ? 'true' : 'false');
    li.dataset.name = name;
    li.append(optionLabel(name, q));
    ul.append(li);
  });
  if (!shown.length) {
    const li = document.createElement('li');
    li.className = 'empty';
    li.setAttribute('role', 'presentation');
    li.textContent = `No workflow matches "${query.trim()}"`;
    ul.append(li);
  }
  // The selected workflow is where the user expects to land when the list opens unfiltered.
  setActive(q ? (shown.length ? 0 : -1) : Math.max(shown.indexOf(current()), 0));
}

// Opening by click or key selects the shown name so typing replaces it; opening because the user already typed
// must leave the text alone, or the next character would replace the one that opened the list.
function open({ select = true } = {}) {
  if (isOpen()) return;
  list().hidden = false;
  input().setAttribute('aria-expanded', 'true');
  render('');
  if (select) input().select();
}

// Closing puts the shown workflow's name back, so an abandoned search never leaves a half-typed name behind.
function close() {
  list().hidden = true;
  input().setAttribute('aria-expanded', 'false');
  input().removeAttribute('aria-activedescendant');
  input().value = current();
}

function pick(name) {
  close();
  if (name === current()) return;
  // onPick reads the name from the input and puts the shown workflow back if it rejects it.
  input().value = name;
  onPick();
  input().value = current();
}

function move(step) {
  if (!shown.length) return;
  setActive((active + step + shown.length) % shown.length);
}

function onKeydown(e) {
  // Tab keeps moving focus on; the list just closes behind it.
  if (e.key === 'Tab') {
    if (isOpen()) close();
    return;
  }
  if (!isOpen()) {
    if (['ArrowDown', 'ArrowUp', 'Enter'].includes(e.key)) {
      e.preventDefault();
      open();
    }
    return;
  }
  const actions = {
    ArrowDown: () => move(1),
    ArrowUp: () => move(-1),
    Home: () => setActive(shown.length ? 0 : -1),
    End: () => setActive(shown.length - 1),
    Enter: () => shown[active] !== undefined && pick(shown[active]),
    Escape: close,
  };
  const action = actions[e.key];
  if (action) {
    e.preventDefault();
    action();
  }
}

export function initWorkflowPicker(workflowNames, onPickWorkflow) {
  const field = input();
  const popup = list();
  if (!field || !popup) return;
  names = workflowNames;
  onPick = onPickWorkflow;
  field.value = current();
  field.addEventListener('click', () => open());
  field.addEventListener('keydown', onKeydown);
  field.addEventListener('input', () => {
    if (!isOpen()) open({ select: false });
    render(field.value);
  });
  field.addEventListener('focusout', e => {
    // A press on the list's scrollbar moves focus to the list; that is still inside the control.
    if (isOpen() && !popup.contains(e.relatedTarget)) close();
  });
  popup.addEventListener('focus', () => field.focus());
  // A press on an option must not pull focus out of the input (that would trigger the focusout above), but the
  // pick itself waits for the click, which is all that assistive technology sends. The scrollbar keeps its
  // native behaviour.
  popup.addEventListener('mousedown', e => {
    if (e.target.closest('[role="option"]')) e.preventDefault();
  });
  popup.addEventListener('click', e => {
    const option = e.target.closest('[role="option"]');
    if (option) pick(option.dataset.name);
  });
  field.parentElement.querySelector('.wf-combo-toggle')?.addEventListener('mousedown', e => {
    e.preventDefault();
    field.focus();
    if (isOpen()) close(); else open();
  });
}
