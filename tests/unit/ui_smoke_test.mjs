import fs from 'node:fs';
import { JSDOM } from '../../src/abt/site/node_modules/jsdom/lib/api.js';

const htmlPath = process.argv[2] || '/tmp/abt-test.html';
const html = fs.readFileSync(htmlPath, 'utf8');

function makeCy() {
  const api = {
    on() {},
    resize() {},
    fit() {},
    zoom() { return 1; },
    width() { return 800; },
    height() { return 600; },
    minZoom() { return 0.1; },
    maxZoom() { return 3; },
    animate() {},
    batch(fn) { fn(); },
    destroy() {},
    nodes() { return { empty() { return true; }, forEach() {} }; },
    edges() { return { forEach() {} }; },
    elements() { return { removeClass() {}, addClass() {}, empty() { return true; }, layout() { return { run() {} }; } }; },
    getElementById() { return { length: 0 }; },
    style() { return api; },
    selector() { return api; },
    update() { return api; },
    $() { return { length: 0 }; },
  };
  return api;
}

function installFetchMock(win) {
  win.fetch = async (url) => {
    const u = String(url);
    if (u.includes('/api/health')) {
      return { ok: true, json: async () => ({ ok: true }) };
    }
    return { ok: false, status: 404, text: async () => 'not found' };
  };
}

const dom = new JSDOM(html, {
  runScripts: 'dangerously',
  resources: 'usable',
  url: 'http://127.0.0.1:8080/',
  beforeParse(window) {
    installFetchMock(window);
    window.cytoscape = () => makeCy();
    window.cytoscape.use = () => {};
    window.HTMLCanvasElement.prototype.getContext = function () {
      return {
        font: '',
        measureText(text) {
          return { width: String(text || '').length * 7 };
        },
      };
    };
  },
});

const { window } = dom;

let err = null;
window.addEventListener('error', (e) => { err = e.error || e.message; });

async function waitForBoot() {
  for (let i = 0; i < 120; i++) {
    if (window.ABT && window.toggleAssistantDrawer) return;
    await new Promise(r => setTimeout(r, 25));
  }
  throw new Error('docs UI boot timeout');
}

async function finish() {
  await waitForBoot();
  if (err) {
    console.error('JS ERROR:', err);
    process.exit(1);
  }

  const stats = window.document.getElementById('overview-stats');
  const handlersList = window.document.getElementById('handlers-sidebar-list');
  const toolsList = window.document.getElementById('tools-sidebar-list');
  const wfList = window.document.getElementById('workflows-sidebar-list');
  const fab = window.document.getElementById('assistant-fab');

  console.log('overview-stats innerHTML length:', stats?.innerHTML?.length || 0);
  console.log('stat-grid present:', stats?.innerHTML?.includes('stat-grid'));
  console.log('hooks sidebar items:', handlersList?.querySelectorAll('.sidebar-item').length);
  console.log('tools sidebar items:', toolsList?.querySelectorAll('.sidebar-item').length);
  console.log('workflows sidebar items:', wfList?.querySelectorAll('.sidebar-item').length);
  console.log('toggleAssistantDrawer:', typeof window.toggleAssistantDrawer);
  console.log('selectWorkflowSidebar:', typeof window.selectWorkflowSidebar);

  const firstWf = wfList?.querySelector('.sidebar-item-btn');
  if (firstWf) {
    firstWf.click();
    console.log('selected workflow:', window.ABT?.selectedWorkflowSidebar);
    console.log('workflows-body length:', window.document.getElementById('workflows-body')?.innerHTML?.length);
  }

  if (fab) {
    fab.click();
    const drawer = window.document.getElementById('assistant-drawer');
    console.log('drawer open class:', drawer?.classList.contains('open'));
  }

  process.exit(0);
}

finish().catch(e => { console.error(e); process.exit(1); });
