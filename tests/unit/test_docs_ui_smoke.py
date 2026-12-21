"""Runtime smoke tests for generated docs UI (jsdom)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from abt.artifacts import compile_manifest
from abt.docs.collector import build_data_from_manifest
from abt.docs.renderer import render_html
from abt.site import load_bundled_docs_template

pytestmark = pytest.mark.usefixtures("mcp_registry_isolated")

_REPO = Path(__file__).resolve().parents[2]
_UI_SMOKE = _REPO / "tests" / "unit" / "ui_smoke_test.mjs"
_SITE_DIR = _REPO / "src" / "abt" / "site"
_JSDOM_DIR = _SITE_DIR / "node_modules" / "jsdom"


def _node_env() -> dict[str, str]:
    return os.environ.copy()


def _jsdom_import_line() -> str:
    jsdom_api = (_JSDOM_DIR / "lib" / "api.js").resolve().as_uri()
    return f"import {{ JSDOM }} from {json.dumps(jsdom_api)};"


def _prepare_node_script(script: str) -> str:
    jsdom_import = _jsdom_import_line()
    if "from 'jsdom'" in script or 'from "jsdom"' in script:
        lines = []
        replaced = False
        for line in script.splitlines():
            if not replaced and ("from 'jsdom'" in line or 'from "jsdom"' in line):
                lines.append(jsdom_import)
                replaced = True
                continue
            lines.append(line)
        return "\n".join(lines)
    return f"{jsdom_import}\n{script}"


def _require_jsdom() -> None:
    if shutil.which("node") is None:
        pytest.skip("node not installed — the docs UI smoke tests need Node.js")
    if not _JSDOM_DIR.is_dir():
        pytest.skip("jsdom not installed — run: cd src/abt/site && npm ci")


def _run_node(script: str) -> subprocess.CompletedProcess[str]:
    _require_jsdom()
    return subprocess.run(
        ["node", "--input-type=module", "-e", _prepare_node_script(script)],
        cwd=_SITE_DIR,
        env=_node_env(),
        capture_output=True,
        text=True,
        check=False,
    )


def _write_minimal_docs_project(tmp_path: Path) -> None:
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  prompts: prompts\n  sources: sources\n"
        "  exposures: exposures\n  hooks: hooks\n  tools: tools\n",
        encoding="utf-8",
    )
    (tmp_path / "agents").mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "sources").mkdir()
    (tmp_path / "exposures").mkdir()
    (tmp_path / "handlers").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "agents" / "a.md").write_text(
        "---\nname: a\ndescription: agent a\n---\n\nYou are a.\n",
        encoding="utf-8",
    )
    (tmp_path / "prompts" / "hello.md").write_text("Hello\n", encoding="utf-8")
    (tmp_path / "sources" / "data.yaml").write_text("name: data\ntype: test\n", encoding="utf-8")
    (tmp_path / "exposures" / "out.yaml").write_text(
        "name: out\ntype: local\nadhoc_only: true\nconfig:\n  path: out.md\n", encoding="utf-8"
    )
    (tmp_path / "handlers" / "demo_handler.py").write_text(
        "from abt.sdk import Handler\n\n"
        "class DemoHandler(Handler):\n"
        '    """Demo handler for docs UI smoke."""\n\n'
        "    def run(self, **context):\n"
        "        pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tools" / "demo_tool.py").write_text(
        'from langchain_core.tools import tool\n\n@tool\ndef demo_tool() -> str:\n    """Demo python tool."""\n    return "ok"\n',
        encoding="utf-8",
    )


def _render_docs_html(project_root: Path) -> str:
    manifest = compile_manifest(project_root)
    data = build_data_from_manifest(manifest, project_root=project_root)
    tpl = load_bundled_docs_template()
    return render_html(tpl, data)


def _write_scatter_docs_project(tmp_path: Path, *, num_siblings: int, sources_per_sibling: int) -> None:
    """A supervisor + N sibling leaf agents, each with its own sources.

    Mirrors the issue's shape: many hidden-by-default "sources" nodes (rank 0)
    vs. a handful of agent nodes (rank 1, all structural siblings under the
    same supervisor) — the scenario where dagre laying out everything once,
    then only hiding/showing per layer, scatters the visible agents across the
    space the hidden layer needed.
    """
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  prompts: prompts\n  sources: sources\n"
        "  exposures: exposures\n  hooks: hooks\n  tools: tools\n",
        encoding="utf-8",
    )
    (tmp_path / "agents").mkdir()
    (tmp_path / "prompts").mkdir()
    (tmp_path / "sources").mkdir()
    (tmp_path / "exposures").mkdir()
    (tmp_path / "handlers").mkdir()
    (tmp_path / "tools").mkdir()
    (tmp_path / "prompts" / "hello.md").write_text("Hello\n", encoding="utf-8")

    sibling_names = [f"sib{i}" for i in range(num_siblings)]
    needs_block = "\n".join(f"  - {n}" for n in sibling_names)
    (tmp_path / "agents" / "manager.md").write_text(
        f"---\nname: manager\ndescription: supervisor\nsubagents:\n{needs_block}\n---\n\nDelegate to siblings.\n",
        encoding="utf-8",
    )
    # The Lineage tab only renders agents that belong to at least one
    # workflows/ workflow — wire manager + every sibling into one fan-out workflow so
    # this dagre-relayout repro still has agent nodes to lay out and toggle layers on.
    # Sources are workflow nodes (not agent frontmatter) — each sibling's own sources
    # become its own predecessor edges (fan-in alongside the manager->sibling delegation
    # edge) so they still render as rank-0 "hidden by default" nodes for this repro.
    workflow_edges = ["  - [START, manager]"]
    for i, name in enumerate(sibling_names):
        source_names = [f"src{i}_{j}" for j in range(sources_per_sibling)]
        for sname in source_names:
            (tmp_path / "sources" / f"{sname}.yaml").write_text(f"name: {sname}\ntype: test\n", encoding="utf-8")
        (tmp_path / "agents" / f"{name}.md").write_text(
            f"---\nname: {name}\ndescription: leaf subagent\n---\n\nYou are {name}.\n",
            encoding="utf-8",
        )
        workflow_edges += [f"  - [START, {s}]" for s in source_names]
        workflow_edges += [f"  - [{s}, {name}]" for s in source_names]
        workflow_edges.append(f"  - [manager, {name}]")
        workflow_edges.append(f"  - [{name}, END]")

    (tmp_path / "workflows").mkdir(exist_ok=True)
    (tmp_path / "workflows" / "scatter_test.yaml").write_text(
        "edges:\n" + "\n".join(workflow_edges) + "\n",
        encoding="utf-8",
    )


def _run_ui_smoke(html_path: Path) -> dict[str, str]:
    if not _UI_SMOKE.is_file():
        pytest.skip("tests/unit/ui_smoke_test.mjs missing")
    _require_jsdom()
    proc = subprocess.run(
        ["node", str(_UI_SMOKE.resolve()), str(html_path.resolve())],
        cwd=_REPO,
        env=_node_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"UI smoke failed (exit {proc.returncode})\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            out[k.strip()] = v.strip()
    return out


def test_docs_ui_overview_catalog_chat_and_workflows(tmp_path: Path) -> None:
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    result = _run_ui_smoke(html_path)

    assert result.get("stat-grid present") == "true"
    assert int(result.get("hooks sidebar items", "0")) >= 1
    assert int(result.get("tools sidebar items", "0")) >= 1
    assert result.get("toggleAssistantDrawer") == "function"
    assert result.get("drawer open class") == "true"


def test_docs_ui_build_tab_agent_routing(tmp_path: Path) -> None:
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async (url) => {{
    if (String(url).includes('/api/health')) {{
      return {{ ok: true, json: async () => ({{ ok: true }}) }};
    }}
    return {{ ok: false }};
  }};
  win.HTMLCanvasElement.prototype.getContext = () => ({{
    font: '',
    measureText(text) {{ return {{ width: String(text || '').length * 7 }}; }},
  }});
  win.cytoscape = () => ({{
    on() {{}}, resize() {{}}, fit() {{}}, zoom() {{ return 1; }},
    width() {{ return 800; }}, height() {{ return 600; }},
    minZoom() {{ return 0.1; }}, maxZoom() {{ return 3; }},
    animate() {{}}, batch(fn) {{ fn(); }}, destroy() {{}},
    nodes() {{ return {{ empty() {{ return true; }}, forEach() {{}} }}; }},
    edges() {{ return {{ forEach() {{}}, style() {{ return this; }} }}; }},
    elements() {{ return {{ removeClass() {{}}, addClass() {{}}, show() {{}}, hide() {{}}, forEach() {{}}, remove() {{}}, empty() {{ return true; }}, layout() {{ return {{ run() {{}} }}; }} }}; }},
    edges() {{ return {{ forEach() {{}}, style() {{ return this; }}, filter() {{ return {{ show() {{}} }}; }} }}; }},
    getElementById() {{ return {{ length: 0 }}; }},
    style() {{ return this; }}, selector() {{ return this; }}, update() {{ return this; }},
    layout() {{ return {{ run() {{}} }}; }}, add() {{}},
  }});
  win.cytoscape.use = () => {{}};
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  for (let i = 0; i < 40; i++) {{
    if (window.selectBuildResource) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(() => {{
  window.selectBuildResource('agent', 'a', {{ skipHash: false }});
  const hash = window.location.hash;
  const ok = hash === '#/catalog/agent/a';
  console.log('hash', hash);
  console.log('agent selected', window.ABT.selectedBuildAgent);
  process.exit(ok && window.ABT.selectedBuildAgent === 'a' ? 0 : 1);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_docs_ui_page_load_opens_the_view_named_by_the_url_hash(tmp_path: Path) -> None:
    """A reloaded or shared link such as #/catalog/agent/a opens that view; a bare or unknown
    hash lands on Overview."""
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
async function load(hash) {{
  const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/' + hash, beforeParse(win) {{
    win.fetch = async () => ({{ ok: false }});
    win.HTMLCanvasElement.prototype.getContext = () => ({{ font: '', measureText: t => ({{ width: String(t).length * 7 }}) }});
  }} }});
  const {{ window }} = dom;
  for (let i = 0; i < 40 && !window.selectBuildResource; i++) await new Promise(r => setTimeout(r, 25));
  const active = window.document.querySelector('.tab-btn.active').dataset.tab;
  const selected = window.ABT.selectedBuildAgent || '-';
  console.log(JSON.stringify(hash) + ' -> ' + active + ' ' + selected + ' ' + window.location.hash);
  window.close();
}}
await load('');
await load('#/nope');
await load('#/catalog');
await load('#/catalog/agent/a');
await load('#/lifecycle');
process.exit(0);
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert '"" -> overview - ' in out, out
    assert '"#/nope" -> overview - #/nope' in out, out
    assert '"#/catalog" -> catalog - #/catalog' in out, out
    assert '"#/catalog/agent/a" -> catalog a #/catalog/agent/a' in out, out
    assert '"#/lifecycle" -> lifecycle - #/lifecycle' in out, out


def test_docs_ui_page_load_treats_malformed_percent_encoding_as_unknown_route(tmp_path: Path) -> None:
    """A shared link with a truncated escape (#/catalog/agent/%) lands on Overview, and tab clicks
    keep updating the URL afterwards."""
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
async function load(hash) {{
  const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/' + hash, beforeParse(win) {{
    win.fetch = async () => ({{ ok: false }});
    win.HTMLCanvasElement.prototype.getContext = () => ({{ font: '', measureText: t => ({{ width: String(t).length * 7 }}) }});
  }} }});
  const {{ window }} = dom;
  for (let i = 0; i < 40 && !window.selectBuildResource; i++) await new Promise(r => setTimeout(r, 25));
  const active = window.document.querySelector('.tab-btn.active').dataset.tab;
  const suppressed = window.ABT._suppressHashWrite;
  window.document.querySelector('.tab-btn[data-tab="lifecycle"]').click();
  console.log(JSON.stringify(hash) + ' -> ' + active + ' suppressed=' + suppressed + ' after click ' + window.location.hash);
  window.close();
}}
await load('#/catalog/agent/%');
await load('#/skills/%E0%A4%A');
await load('#/catalog/agent/a');
process.exit(0);
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert '"#/catalog/agent/%" -> overview suppressed=false after click #/lifecycle' in out, out
    assert '"#/skills/%E0%A4%A" -> overview suppressed=false after click #/lifecycle' in out, out
    assert '"#/catalog/agent/a" -> catalog suppressed=false after click #/lifecycle' in out, out


def test_docs_ui_build_sidebar_toggle_reopens(tmp_path: Path) -> None:
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async (url) => {{
    return {{ ok: false }};
  }};
  win.cytoscape = () => ({{ on() {{}}, destroy() {{}}, fit() {{}}, batch(fn) {{ fn(); }}, nodes() {{ return {{ forEach() {{}}, not() {{ return {{ length: 0 }}; }}, filter() {{ return {{ length: 0 }}; }} }}; }}, edges() {{ return {{ filter() {{ return {{ show() {{}} }}; }} }}; }}, elements() {{ return {{ show() {{}}, hide() {{}}, forEach() {{}}, removeClass() {{}}, remove() {{}}, empty() {{ return true; }}, layout() {{ return {{ run() {{}} }}; }} }}; }}, getElementById() {{ return {{ empty() {{ return true; }}, renderedPosition() {{ return {{ x:0,y:0 }}; }} }}; }}, style() {{ return this; }}, layout() {{ return {{ run() {{}} }}; }}, add() {{}} }});
  win.cytoscape.use = () => {{}};
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  for (let i = 0; i < 40; i++) {{
    if (window.ABT?.setBuildSidebarCollapsed) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(() => {{
  const pane = window.document.getElementById('catalog-pane');
  const btn = window.document.getElementById('build-sidebar-toggle');
  window.ABT.setBuildSidebarCollapsed(true);
  const collapsed = pane.classList.contains('build-sidebar-collapsed');
  btn.click();
  const expanded = !pane.classList.contains('build-sidebar-collapsed');
  console.log('collapsed', collapsed, 'expanded', expanded);
  process.exit(collapsed && expanded ? 0 : 1);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_docs_ui_chat_drawer_opens(tmp_path: Path) -> None:
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")
    result = _run_ui_smoke(html_path)
    assert result.get("drawer open class") == "true"
    assert result.get("toggleAssistantDrawer") == "function"


def test_docs_ui_message_sent_while_a_reply_streams_does_not_replace_it(tmp_path: Path) -> None:
    """A second message answered with 202 (handed to the running reply) must leave the streaming bubble alone."""
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
let calls = 0;
let stream;
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.TextDecoder = TextDecoder;
  win.fetch = async (url) => {{
    if (url === '/api/health') return {{ ok: true, status: 200 }};
    if (url !== '/api/chat/message') return {{ ok: false, status: 404 }};
    calls += 1;
    if (calls === 1) {{
      const body = new ReadableStream({{ start(c) {{ stream = c; }} }});
      return {{ ok: true, status: 200, body }};
    }}
    return {{ ok: true, status: 202, body: null }};
  }};
}} }});
const {{ window }} = dom;
const doc = window.document;
const sleep = ms => new Promise(r => setTimeout(r, ms));

async function send(text) {{
  doc.getElementById('chat-input').value = text;
  doc.getElementById('chat-send-btn').click();
  await sleep(150);
}}

(async () => {{
  await sleep(300);
  await send('first question');
  stream.enqueue(new TextEncoder().encode('event: token\\ndata: {{"t":"partial answer"}}\\n\\n'));
  await sleep(100);
  await send('second message');
  stream.enqueue(new TextEncoder().encode('event: token\\ndata: {{"t":" continues"}}\\n\\n'));
  stream.close();
  await sleep(150);
  const bubbles = doc.querySelectorAll('#chat-messages .chat-bubble--assistant');
  console.log(JSON.stringify({{
    calls,
    assistantBubbles: bubbles.length,
    firstBubbleText: bubbles[0] ? bubbles[0].textContent : null,
    userBubbles: doc.querySelectorAll('#chat-messages .chat-bubble--user').length,
  }}));
  process.exit(0);
}})();
""")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["calls"] == 2
    assert out["assistantBubbles"] == 1
    assert "partial answer continues" in out["firstBubbleText"]
    assert out["userBubbles"] == 2


def test_docs_ui_unread_steered_message_with_view_context_is_not_stored_as_answered(tmp_path: Path) -> None:
    """The server reports an unread message with the viewing context the client prefixed; it must match."""
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
let calls = 0;
let stream;
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.TextDecoder = TextDecoder;
  win.fetch = async (url) => {{
    if (url === '/api/health') return {{ ok: true, status: 200 }};
    if (url !== '/api/chat/message') return {{ ok: false, status: 404 }};
    calls += 1;
    if (calls === 1) {{
      const body = new ReadableStream({{ start(c) {{ stream = c; }} }});
      return {{ ok: true, status: 200, body }};
    }}
    return {{ ok: true, status: 202, body: null }};
  }};
}} }});
const {{ window }} = dom;
const doc = window.document;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const sse = (event, data) => new TextEncoder().encode('event: ' + event + '\\ndata: ' + JSON.stringify(data) + '\\n\\n');

async function send(text) {{
  doc.getElementById('chat-input').value = text;
  doc.getElementById('chat-send-btn').click();
  await sleep(150);
}}

(async () => {{
  await sleep(300);
  await send('first question');
  window.ABT.selectedBuildWorkflow = 'wf1';
  await send('unread follow-up');
  stream.enqueue(sse('steer_undelivered', {{ t: '[Context: viewing workflow "wf1"] unread follow-up' }}));
  stream.enqueue(sse('complete', {{ ok: true, error: '', text: 'done', input_tokens: 1, output_tokens: 1 }}));
  stream.close();
  await sleep(200);
  const stored = JSON.parse(window.localStorage.getItem('abt.docs.clientChat.v1'));
  const contents = stored.conversations.flatMap(c => c.messages.map(m => m.content));
  console.log(JSON.stringify({{ calls, contents }}));
  process.exit(0);
}})();
""")
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["calls"] == 2
    assert out["contents"] == ["first question", "done"]


def test_docs_ui_steered_messages_are_dropped_when_the_reply_they_joined_fails(tmp_path: Path) -> None:
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
let calls = 0;
let stream;
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.TextDecoder = TextDecoder;
  win.fetch = async (url) => {{
    if (url === '/api/health') return {{ ok: true, status: 200 }};
    if (url !== '/api/chat/message') return {{ ok: false, status: 404 }};
    calls += 1;
    if (calls === 1 || calls === 3) {{
      const body = new ReadableStream({{ start(c) {{ stream = c; }} }});
      return {{ ok: true, status: 200, body }};
    }}
    return {{ ok: true, status: 202, body: null }};
  }};
}} }});
const {{ window }} = dom;
const doc = window.document;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const sse = (event, data) => new TextEncoder().encode('event: ' + event + '\\ndata: ' + JSON.stringify(data) + '\\n\\n');

async function send(text) {{
  doc.getElementById('chat-input').value = text;
  doc.getElementById('chat-send-btn').click();
  await sleep(150);
}}

(async () => {{
  await sleep(300);
  await send('first question');
  await send('steered into a reply that fails');
  stream.enqueue(sse('error', {{ message: 'boom' }}));
  stream.close();
  await sleep(200);
  await send('second question');
  stream.enqueue(sse('complete', {{ ok: true, error: '', text: 'done', input_tokens: 1, output_tokens: 1 }}));
  stream.close();
  await sleep(200);
  const stored = JSON.parse(window.localStorage.getItem('abt.docs.clientChat.v1'));
  console.log(JSON.stringify(stored.conversations.flatMap(c => c.messages.map(m => m.content))));
  process.exit(0);
}})();
""")
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == ["second question", "done"]


def test_docs_ui_cytoscape_no_invalid_style_props() -> None:
    """Cytoscape styles must not use invalid cursor or custom wheelSensitivity."""
    js_dir = _REPO / "src/abt/site/js"
    graph_sources = [js_dir / "05-graph.js", *sorted((js_dir / "graph").glob("*.js"))]
    assert len(graph_sources) > 1, "the Lineage graph's style lives under js/graph/"
    for path in graph_sources:
        src = path.read_text(encoding="utf-8")
        assert "wheelSensitivity" not in src
        assert "cursor: 'pointer'" not in src
        assert "cursor: `pointer`" not in src


def test_docs_ui_agents_graph_relayouts_default_hidden_layers(tmp_path: Path) -> None:
    """Regression test: structurally-adjacent agents must not scatter.

    Uses the *real* cytoscape + cytoscape-dagre + dagre packages (not the
    hand-rolled no-op mocks the other tests use) so this actually exercises
    dagre's layout math — the bug (initial layout accounts for every node,
    including layers hidden by default; toggling visibility never re-lays-out)
    only reproduces with a real layout engine, not a stub.
    """
    site_node_modules = _SITE_DIR / "node_modules"
    if not (site_node_modules / "cytoscape").is_dir() or not (site_node_modules / "cytoscape-dagre").is_dir():
        pytest.skip("cytoscape/cytoscape-dagre not installed — run: cd src/abt/site && npm install")

    _write_scatter_docs_project(tmp_path, num_siblings=10, sources_per_sibling=3)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');

const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async () => ({{ ok: false }});

  const cytoscape = require('cytoscape');
  cytoscape.use(require('cytoscape-dagre'));

  // The options object the app builds lives in this jsdom Window's realm, so its
  // object literals have *that* realm's Object as `.constructor` — cytoscape's
  // internal plainObject() check (`obj.constructor === Object`) is realm-specific
  // and silently rejects it, returning undefined instead of a Core instance.
  // Rebuild every plain object/array (skipping DOM nodes and functions) using
  // this (real Node) realm's constructors before handing it to cytoscape.
  function reReify(x, depth) {{
    if (x === null || typeof x !== 'object') return x;
    if (depth > 8 || typeof x.nodeType === 'number') return x;
    if (Array.isArray(x)) return x.map(v => reReify(v, depth + 1));
    const out = {{}};
    for (const k of Object.keys(x)) out[k] = reReify(x[k], depth + 1);
    return out;
  }}
  win.cytoscape = function (opts) {{
    // The bundled cytoscape-dagre registers itself on window.cytoscape at load; dagre is already registered above.
    if (typeof opts === 'string') return undefined;
    const instance = cytoscape(reReify(opts, 0));
    win.__TEST_CY__ = instance;
    return instance;
  }};
  win.cytoscape.use = () => {{}};
  // Lineage builds on its first visit and activating it uses requestAnimationFrame.
  win.requestAnimationFrame = cb => setTimeout(cb, 0);

  // jsdom has no native canvas backend. cytoscape's non-headless renderer only
  // needs *a* 2D-context-shaped object to initialize — the pixels are irrelevant
  // here (only node positions after layout are read), so hand it an
  // auto-mocking Proxy that answers any method/property with a no-op.
  function makeNoopCanvasContext() {{
    const handler = {{
      get(_t, prop) {{
        if (prop === 'measureText') return () => ({{ width: 80 }});
        if (prop === 'canvas' || typeof prop === 'symbol') return undefined;
        return () => undefined;
      }},
      set() {{ return true; }},
    }};
    return new Proxy({{}}, handler);
  }}
  win.HTMLCanvasElement.prototype.getContext = () => makeNoopCanvasContext();
  win.HTMLElement.prototype.getBoundingClientRect = () => (
    {{ width: 1200, height: 800, top: 0, left: 0, right: 1200, bottom: 800, x: 0, y: 0 }}
  );
  // No requestAnimationFrame shim: cytoscape's render loop would otherwise
  // reschedule itself forever via setTimeout, keeping the event loop alive
  // and this test hanging past its timeout.
}} }});

const {{ window }} = dom;

async function waitBoot() {{
  window.showTab('agents');
  for (let i = 0; i < 80; i++) {{
    if (window.__TEST_CY__) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}

waitBoot().then(() => {{
  const cy = window.__TEST_CY__;
  const bb = cy.nodes(':visible').boundingBox();
  const positions = {{}};
  cy.nodes(':visible').forEach(n => {{
    if (n.id().startsWith('agent:')) positions[n.id()] = n.position();
  }});
  const a = positions['agent:sib0'];
  const b = positions['agent:sib1'];
  console.log('visible_bbox_height:', bb.h);
  console.log('sibling_distance:', a && b ? Math.hypot(a.x - b.x, a.y - b.y) : 'missing');
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = {}
    for line in proc.stdout.splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            out[k.strip()] = v.strip()

    bbox_height = float(out["visible_bbox_height"])
    sibling_distance = float(out["sibling_distance"])

    # Two structural siblings under the same supervisor must render close together —
    # not scattered across the vertical space dagre reserved for the ~30 hidden
    # source nodes. Both thresholds are generous relative to the ~10 visible agent
    # nodes' own layout (nodeSep=40, height=36): a regression re-lays-out only the
    # full graph (or not at all) and produces values many times larger.
    assert bbox_height < 800, f"visible agents spread across {bbox_height}px — layer toggle isn't re-laying-out"
    assert sibling_distance < 200, f"sibling agents {sibling_distance}px apart — not re-laid-out after filtering"


def _write_workflow_filter_layers_project(tmp_path: Path) -> None:
    """A workflow member with its own source/exposure workflow nodes, delegating to a
    subagent — the shape this test reproduces: a resource node hanging off the workflow member,
    only reachable once a specific workflow is picked in the Lineage filter dropdown
    (not "All Workflows"). Sources/exposures are workflow nodes only, so a delegation-only subagent
    (`helper`/`helper2`, never a workflow edge) owns none of its own — the delegate-closure + layer-toggle
    coverage this test is
    actually about stays exercised through `member`'s own source and exposure."""
    (tmp_path / "abt.yaml").write_text(
        "paths:\n  agents: agents\n  prompts: prompts\n  sources: sources\n"
        "  exposures: exposures\n  workflows: workflows\n",
        encoding="utf-8",
    )
    (tmp_path / "agents").mkdir()
    (tmp_path / "sources").mkdir()
    (tmp_path / "exposures").mkdir()
    (tmp_path / "workflows").mkdir()
    (tmp_path / "sources" / "member_src.yaml").write_text("name: member_src\ntype: test\n", encoding="utf-8")
    (tmp_path / "exposures" / "member_out.yaml").write_text(
        "name: member_out\ntype: local\nconfig:\n  path: out.md\n", encoding="utf-8"
    )
    (tmp_path / "agents" / "member.md").write_text(
        "---\nname: member\ndescription: workflow member\nsubagents: [helper]\n---\n\nYou are member.\n",
        encoding="utf-8",
    )
    (tmp_path / "agents" / "helper.md").write_text(
        "---\nname: helper\ndescription: subagent owned by member\nsubagents: [helper2]\n---\n\nYou are helper.\n",
        encoding="utf-8",
    )
    # A grandchild subagent (member -> helper -> helper2): the delegate closure must be transitive.
    # Edge order matters: DATA.agents is sorted alphabetically, so the member->helper edge is appended
    # *after* helper->helper2, and a one-pass forEach would miss helper2.
    (tmp_path / "agents" / "helper2.md").write_text(
        "---\nname: helper2\ndescription: subagent owned by helper (grandchild of member)\n---\n\nYou are helper2.\n",
        encoding="utf-8",
    )
    # A workflow-orphaned delegator: not a member of `main` (or any workflow), but it calls
    # `member` as its own subagent — reachable in the Lineage graph purely via that edge
    # (`subagentGraphNames()`). Picking `main` must not reverse-pull it in just because one of
    # its `agent_delegates` edges happens to target an in-scope agent.
    (tmp_path / "agents" / "external.md").write_text(
        "---\nname: external\ndescription: workflow-orphaned delegator, calls member\n"
        "subagents: [member]\n---\n\nYou are external.\n",
        encoding="utf-8",
    )
    (tmp_path / "workflows" / "main.yaml").write_text(
        "edges:\n  - [START, member_src]\n  - [member_src, member]\n  - [member, member_out]\n  - [member_out, END]\n",
        encoding="utf-8",
    )


def test_docs_ui_lineage_layer_toggle_works_with_workflow_picked(tmp_path: Path) -> None:
    """Regression test: once a specific workflow is picked in the Lineage tab's
    filter dropdown, the layer toggles (Sources/Exposures/Subagents/...) must still control
    node visibility, and the transitive subagent delegate closure (member -> helper ->
    helper2) must still resolve correctly.
    """
    site_node_modules = _SITE_DIR / "node_modules"
    if not (site_node_modules / "cytoscape").is_dir() or not (site_node_modules / "cytoscape-dagre").is_dir():
        pytest.skip("cytoscape/cytoscape-dagre not installed — run: cd src/abt/site && npm install")

    _write_workflow_filter_layers_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');

const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async () => ({{ ok: false }});

  const cytoscape = require('cytoscape');
  cytoscape.use(require('cytoscape-dagre'));

  function reReify(x, depth) {{
    if (x === null || typeof x !== 'object') return x;
    if (depth > 8 || typeof x.nodeType === 'number') return x;
    if (Array.isArray(x)) return x.map(v => reReify(v, depth + 1));
    const out = {{}};
    for (const k of Object.keys(x)) out[k] = reReify(x[k], depth + 1);
    return out;
  }}
  win.cytoscape = function (opts) {{
    // The bundled cytoscape-dagre registers itself on window.cytoscape at load; dagre is already registered above.
    if (typeof opts === 'string') return undefined;
    const instance = cytoscape(reReify(opts, 0));
    win.__TEST_CY__ = instance;
    return instance;
  }};
  win.cytoscape.use = () => {{}};
  // Lineage builds on its first visit and activating it uses requestAnimationFrame.
  win.requestAnimationFrame = cb => setTimeout(cb, 0);

  function makeNoopCanvasContext() {{
    const handler = {{
      get(_t, prop) {{
        if (prop === 'measureText') return () => ({{ width: 80 }});
        if (prop === 'canvas' || typeof prop === 'symbol') return undefined;
        return () => undefined;
      }},
      set() {{ return true; }},
    }};
    return new Proxy({{}}, handler);
  }}
  win.HTMLCanvasElement.prototype.getContext = () => makeNoopCanvasContext();
  win.HTMLElement.prototype.getBoundingClientRect = () => (
    {{ width: 1200, height: 800, top: 0, left: 0, right: 1200, bottom: 800, x: 0, y: 0 }}
  );
}} }});

const {{ window }} = dom;

async function waitBoot() {{
  window.showTab('agents');
  for (let i = 0; i < 80; i++) {{
    if (window.__TEST_CY__) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}

function visible(id) {{
  const n = window.__TEST_CY__.getElementById(id);
  return n.length > 0 && n.visible();
}}

waitBoot().then(() => {{
  const pf = window.document.getElementById('graph-workflow-filter');
  pf.value = 'main';

  // Sources ON, Exposures ON, Subagents ON: the workflow member's own source and exposure
  // workflow nodes, and its full transitive delegate closure, must all be visible once a
  // workflow is picked.
  window.ABT.agentLineageLayers.sources = true;
  window.ABT.agentLineageLayers.exposures = true;
  window.ABT.agentLineageLayers.subagents = true;
  window.applyCombinedGraphFilter();
  console.log('sources_on member_src:', visible('pnode:member_src'));
  console.log('exposures_on member_out:', visible('pnode:member_out'));
  console.log('sources_on helper_agent:', visible('agent:helper'));
  console.log('sources_on helper2_agent:', visible('agent:helper2'));
  // `external` is a workflow-orphaned delegator (calls `member` as its own subagent, not a
  // member of `main` itself) — picking `main` must not reverse-pull it in just because its
  // agent_delegates edge happens to target an in-scope agent.
  console.log('external_agent:', visible('agent:external'));

  // Sources OFF: this reproduces the bug — with a workflow picked, toggling the
  // checkbox must still take effect (pre-fix, it silently did nothing).
  window.ABT.agentLineageLayers.sources = false;
  window.applyCombinedGraphFilter();
  console.log('sources_off member_src:', visible('pnode:member_src'));

  // Exposures OFF: same repro, for an exposure sink node.
  window.ABT.agentLineageLayers.sources = true;
  window.ABT.agentLineageLayers.exposures = false;
  window.applyCombinedGraphFilter();
  console.log('exposures_off member_out:', visible('pnode:member_out'));

  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            out[k.strip()] = v.strip()

    assert out["sources_on member_src"] == "true", out
    assert out["exposures_on member_out"] == "true", out
    assert out["sources_on helper_agent"] == "true", out
    assert out["sources_on helper2_agent"] == "true", (
        "grandchild subagent (member -> helper -> helper2) must be reachable via the full "
        "transitive delegate closure, not a single edge-order-dependent pass"
    )
    assert out["external_agent"] == "false", (
        "external delegates INTO an in-scope agent — must not be reverse-pulled in as a resource"
    )
    assert out["sources_off member_src"] == "false", "toggling Sources off must still hide it with a workflow picked"
    assert out["exposures_off member_out"] == "false", out


_HOSTILE = "x<img src=x id=pwn-{tag} onerror=window.__pwned=1>"

# beforeParse body shared by the tests that need the real cytoscape + dagre engine under jsdom
# (jsdom has no canvas, so cytoscape gets a no-op 2D context).
_REAL_CYTOSCAPE_PRELUDE = """
  // jsdom 31.1+ answers matchMedia, and reports a light colour scheme, which boots the page in the light theme
  // when no theme is stored. These tests start from the dark default and toggle from there.
  win.matchMedia = () => ({ matches: false, addEventListener() {} });
  win.__STATS__ = { instances: 0, layouts: 0, measures: 0 };
  win.fetch = async () => ({ ok: false });
  const cytoscape = require('cytoscape');
  cytoscape.use(require('cytoscape-dagre'));
  function reReify(x, depth) {
    if (x === null || typeof x !== 'object') return x;
    if (depth > 8 || typeof x.nodeType === 'number') return x;
    if (Array.isArray(x)) return x.map(v => reReify(v, depth + 1));
    const out = {};
    for (const k of Object.keys(x)) out[k] = reReify(x[k], depth + 1);
    return out;
  }
  win.cytoscape = function (opts) {
    // The bundled cytoscape-dagre registers itself on window.cytoscape at load; dagre is already registered above.
    if (typeof opts === 'string') return undefined;
    const instance = cytoscape(reReify(opts, 0));
    // Switching workflows re-adds elements built in the page's realm: cytoscape runs in Node, so
    // those objects must be reified here too, or `add` silently adds nothing.
    const addElements = instance.add.bind(instance);
    instance.add = els => addElements(reReify(els, 0));
    win.__STATS__.instances += 1;
    if (opts.layout) win.__STATS__.layouts += 1;
    instance.on('layoutstart', () => { win.__STATS__.layouts += 1; });
    win.__TEST_CY__ = instance;
    return instance;
  };
  win.cytoscape.use = () => {};
  // Lineage builds on its first visit and activating it uses requestAnimationFrame.
  win.requestAnimationFrame = cb => setTimeout(cb, 0);
  const noop = new Proxy({}, {
    get(_t, prop) {
      if (prop === 'measureText') return () => { win.__STATS__.measures += 1; return { width: 80 }; };
      if (prop === 'canvas' || typeof prop === 'symbol') return undefined;
      return () => undefined;
    },
    set() { return true; },
  });
  win.HTMLCanvasElement.prototype.getContext = () => noop;
  win.HTMLElement.prototype.getBoundingClientRect = () => (
    { width: 1200, height: 800, top: 0, left: 0, right: 1200, bottom: 800, x: 0, y: 0 }
  );
"""


def _require_cytoscape() -> None:
    node_modules = _SITE_DIR / "node_modules"
    if not (node_modules / "cytoscape").is_dir() or not (node_modules / "cytoscape-dagre").is_dir():
        pytest.skip("cytoscape/cytoscape-dagre not installed — run: cd src/abt/site && npm install")


def test_docs_ui_escapes_project_strings_in_agent_card_and_mcp_sidebar(tmp_path: Path) -> None:
    """Project-controlled strings (an agent's ``model_id``, an MCP transport) are embedded in the
    page and must render as text, never as markup — ``abt docs serve`` shares an origin with the
    chat API, so injected script could drive it."""
    _write_minimal_docs_project(tmp_path)
    manifest = compile_manifest(tmp_path)
    data = build_data_from_manifest(manifest, project_root=tmp_path)
    data["agents"][0]["model"] = _HOSTILE.format(tag="model")
    data["mcps"] = [
        {"name": "m", "transport": _HOSTILE.format(tag="transport"), "url": "", "tools": [], "used_by": []},
    ]
    html_path = tmp_path / "index.html"
    html_path.write_text(render_html(load_bundled_docs_template(), data), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async () => ({{ ok: false }});
  win.HTMLCanvasElement.prototype.getContext = () => ({{ font: '', measureText: t => ({{ width: String(t).length * 7 }}) }});
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  for (let i = 0; i < 40; i++) {{
    if (window.selectBuildResource) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(() => {{
  window.selectBuildResource('agent', 'a', {{ skipHash: true }});
  const injected = [...window.document.querySelectorAll('[id^="pwn-"]')].map(e => e.id);
  const sidebar = window.document.getElementById('mcps-sidebar-list').textContent;
  console.log('injected: ' + JSON.stringify(injected));
  console.log('sidebar shows text: ' + sidebar.includes('<IMG SRC=X ID=PWN-TRANSPORT'));
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "injected: []" in proc.stdout, proc.stdout
    assert "sidebar shows text: true" in proc.stdout, proc.stdout


def test_docs_ui_lineage_graph_builds_lazily_and_lays_out_only_when_needed(tmp_path: Path) -> None:
    """The graph is built on the first Lineage visit with a single dagre run, a burst of search
    keystrokes costs one run, label widths are measured once, and a filter that leaves the visible
    set unchanged does not lay out again. Results must match what an eager relayout would show."""
    _require_cytoscape()
    _write_scatter_docs_project(tmp_path, num_siblings=12, sources_per_sibling=3)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
{_REAL_CYTOSCAPE_PRELUDE}
}} }});
const {{ window }} = dom;
const stats = window.__STATS__;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const take = () => ({{ ...stats }});
const since = a => ({{ layouts: stats.layouts - a.layouts, measures: stats.measures - a.measures }});
const type = q => {{
  const inp = window.document.getElementById('graph-search-input');
  inp.value = q;
  inp.dispatchEvent(new window.Event('input', {{ bubbles: true }}));
}};
const visibleAgents = () => window.__TEST_CY__.nodes(':visible').filter(n => n.id().startsWith('agent:')).length;

await sleep(300);
console.log('instances at boot: ' + stats.instances + ', layouts: ' + stats.layouts);

window.showTab('agents');
for (let i = 0; i < 80 && !window.__TEST_CY__; i++) await sleep(25);
console.log('first visit: ' + JSON.stringify(take()));

let s = take();
for (const q of ['s', 'si', 'sib', 'sib1']) type(q);
console.log('clear button shown at once: ' + window.document.getElementById('graph-search-clear').classList.contains('visible'));
console.log('layouts before the debounce fires: ' + since(s).layouts);
await sleep(400);
console.log('after 4 keystrokes: ' + JSON.stringify(since(s)));
console.log('agents matching sib1: ' + visibleAgents());

s = take();
type('sib1 ');
await sleep(400);
console.log('same visible set: ' + JSON.stringify(since(s)));

s = take();
window.clearGraphSearch();
console.log('clear is immediate: ' + JSON.stringify(since(s)));
console.log('agents after clear: ' + visibleAgents());
process.exit(0);
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "instances at boot: 0, layouts: 0" in out, out
    first_visit = json.loads(out.split("first visit: ")[1].splitlines()[0])
    assert first_visit["instances"] == 1 and first_visit["layouts"] == 1, first_visit
    assert "clear button shown at once: true" in out, out
    assert "layouts before the debounce fires: 0" in out, out
    burst = json.loads(out.split("after 4 keystrokes: ")[1].splitlines()[0])
    assert burst == {"layouts": 1, "measures": 0}, burst
    assert "agents matching sib1: 3" in out, out  # sib1, sib10 and sib11; the manager does not match
    same_set = json.loads(out.split("same visible set: ")[1].splitlines()[0])
    assert same_set == {"layouts": 0, "measures": 0}, same_set
    assert "agents after clear: 13" in out, out


def test_docs_ui_lineage_restores_mcp_layer_checkbox_from_saved_state(tmp_path: Path) -> None:
    """A reload with the MCPs layer saved as on must show the checkbox checked; otherwise the next
    toggle of any other layer reads it as unchecked and silently turns MCPs off."""
    _require_cytoscape()
    _write_workflow_filter_layers_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.localStorage.setItem('abt.lineage.agent-layers', JSON.stringify({{
    context: false, mcp: true, tools: false, skills: false,
    sources: false, exposures: false, triggers: false, approvals: false, subagents: true,
  }}));
{_REAL_CYTOSCAPE_PRELUDE}
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  window.showTab('agents');
  for (let i = 0; i < 80; i++) {{
    if (window.__TEST_CY__) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(() => {{
  const doc = window.document;
  console.log('mcp checkbox checked: ' + doc.getElementById('ag-layer-mcp').checked);
  const sources = doc.getElementById('ag-layer-sources');
  sources.checked = true;
  sources.dispatchEvent(new window.Event('change'));
  console.log('mcp layer after toggling sources: ' + window.ABT.agentLineageLayers.mcp);
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "mcp checkbox checked: true" in proc.stdout, proc.stdout
    assert "mcp layer after toggling sources: true" in proc.stdout, proc.stdout


def test_docs_ui_lineage_first_visit_leaves_the_graph_unselected(tmp_path: Path) -> None:
    """Opening Lineage must show the whole graph: no node preselected, no side panel open (it covers
    a phone screen) and nothing dimmed. A panel opens only when the user taps a node."""
    _require_cytoscape()
    _write_workflow_filter_layers_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
{_REAL_CYTOSCAPE_PRELUDE}
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  window.showTab('agents');
  for (let i = 0; i < 80; i++) {{
    if (window.__TEST_CY__) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(async () => {{
  await new Promise(r => setTimeout(r, 300));
  const cy = window.__TEST_CY__;
  const doc = window.document;
  console.log('panel open: ' + doc.getElementById('detail-panel').classList.contains('open'));
  console.log('selected node: ' + window.ABT.lineageSelectedNode);
  console.log('dimmed elements: ' + cy.elements('.faded').length);
  cy.getElementById('agent:member').emit('tap');
  console.log('panel open after tap: ' + doc.getElementById('detail-panel').classList.contains('open'));
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "panel open: false" in proc.stdout, proc.stdout
    assert "selected node: undefined" in proc.stdout, proc.stdout
    assert "dimmed elements: 0" in proc.stdout, proc.stdout
    assert "panel open after tap: true" in proc.stdout, proc.stdout


def _run_lineage_search_script(
    tmp_path: Path, body: str, *, extra_workflow: str | tuple[str, ...] | None = None
) -> subprocess.CompletedProcess[str]:
    """Boot the Lineage tab in jsdom on the workflow fixture, then run ``body`` with ``type(q)``,
    ``until(cond, what)``, ``cy``, ``visible()``, ``noMatch`` and ``hint`` in scope. ``until`` polls for up
    to five seconds, so no test depends on how long the debounce and layout take. ``extra_workflow`` adds a
    second workflow next to ``main``, for tests that switch between workflows."""
    _require_cytoscape()
    _write_workflow_filter_layers_project(tmp_path)
    extras = (extra_workflow,) if isinstance(extra_workflow, str) else (extra_workflow or ())
    for name in extras:
        (tmp_path / "workflows" / f"{name}.yaml").write_text(
            "edges:\n  - [START, member]\n  - [member, END]\n",
            encoding="utf-8",
        )
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")
    return _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
{_REAL_CYTOSCAPE_PRELUDE}
}} }});
const {{ window }} = dom;
const doc = window.document;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const until = async (cond, what) => {{
  for (let i = 0; i < 200 && !cond(); i++) await sleep(25);
  if (!cond()) throw new Error('timed out waiting for ' + what);
}};
const type = q => {{
  const inp = doc.getElementById('graph-search-input');
  inp.value = q;
  inp.dispatchEvent(new window.Event('input', {{ bubbles: true }}));
}};
window.showTab('agents');
await until(() => window.__TEST_CY__, 'the graph to boot');
const cy = window.__TEST_CY__;
const visible = () => cy.nodes(':visible').length;
await until(() => visible() > 0, 'the first layout');
const noMatch = doc.getElementById('graph-no-match');
const hint = doc.getElementById('graph-search-hint');
{body}
process.exit(0);
""")


def test_docs_ui_lineage_search_states_its_syntax_and_reports_no_match(tmp_path: Path) -> None:
    """The search box says what it accepts, and a query that matches nothing says so instead of
    leaving an unexplained empty canvas; clearing the query removes the message."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const input = doc.getElementById('graph-search-input');
console.log('placeholder: ' + input.placeholder);
console.log('title: ' + input.title);
console.log('banner hidden at first: ' + noMatch.hidden);
type('zzz');
await until(() => !noMatch.hidden, 'the no-match banner');
console.log('banner: ' + noMatch.textContent);
type('member');
await until(() => noMatch.hidden && visible() > 0, 'the match to show');
console.log('banner hidden on match: ' + noMatch.hidden);
type('zzz');
await until(() => !noMatch.hidden, 'the no-match banner again');
window.clearGraphSearch();
await until(() => noMatch.hidden, 'the banner to clear');
console.log('banner hidden after clear: ' + noMatch.hidden);
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "placeholder: name, +name+, tag:x, kind:tool" in out, out
    assert "title: Match resources by name" in out, out
    assert "banner hidden at first: true" in out, out
    assert 'banner: No resources match "zzz"' in out, out
    assert "banner hidden on match: true" in out, out
    assert "banner hidden after clear: true" in out, out


def test_docs_ui_lineage_search_graph_operators_reach_neighbours(tmp_path: Path) -> None:
    """``name+`` adds what the node feeds, ``+name`` what feeds it, a number limits the levels. In the fixture
    ``member`` delegates to ``helper``, which delegates to ``helper2``; ``member_src`` feeds ``member`` but sits in
    the Sources layer, which is off."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const shown = () => cy.nodes(':visible').map(n => n.data('label')).sort().join(',');
for (const q of ['member', 'member+', 'member+1', '2+helper2', '+helper2+', '+member']) {
  type(q);
  await sleep(300);
  console.log('Q ' + q + ' => ' + shown());
}
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "Q member => member\n" in out, out
    assert "Q member+ => helper,helper2,member\n" in out, out
    assert "Q member+1 => helper,member\n" in out, out
    assert "Q 2+helper2 => helper,helper2,member\n" in out, out
    assert "Q +helper2+ => helper,helper2,member\n" in out, out
    assert "Q +member => member\n" in out, out


def test_docs_ui_lineage_search_combines_terms_with_or_and_exclusion(tmp_path: Path) -> None:
    """Space-separated terms add up; a ``-`` term takes its matches out again, and ``kind:`` selects by node kind."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const shown = () => cy.nodes(':visible').map(n => n.data('label')).sort().join(',');
for (const q of ['helper2 member', 'member+ -helper2', '-helper', 'kind:agent', 'kind:subagent', 'tag:zzz member', 'member -kind:', 'helper2 -tag:']) {
  type(q);
  await sleep(300);
  console.log('Q ' + q + ' => ' + shown());
}
type('kind:source');
await until(() => !noMatch.hidden, 'the hidden-layer banner');
console.log('BANNER ' + noMatch.textContent);
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "Q helper2 member => helper2,member\n" in out, out
    assert "Q member+ -helper2 => helper,member\n" in out, out
    assert "Q -helper => member\n" in out, out
    assert "Q kind:agent => member\n" in out, out
    assert "Q kind:subagent => helper,helper2\n" in out, out
    assert "Q tag:zzz member => member\n" in out, out
    assert "Q member -kind: => member\n" in out, out
    assert "Q helper2 -tag: => helper2\n" in out, out
    assert 'BANNER "kind:source" matches 1 resource, all hidden by the unchecked layers' in out, out


def test_docs_ui_lineage_search_explains_invalid_queries_and_keeps_the_graph(tmp_path: Path) -> None:
    """A query the box cannot read is flagged on the box with the reason, instead of silently showing everything
    or nothing; the graph stays as it was, and the next valid query clears the flag."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const input = doc.getElementById('graph-search-input');
type('member');
await until(() => visible() === 1, 'the member match');
const before = visible();
const hintBefore = hint.textContent;
let last = '';
for (const q of ['+', 'kind:zzz', 'name:member', '-', 'a+b']) {
  type(q);
  await until(() => input.getAttribute('aria-invalid') === 'true' && noMatch.textContent !== last, 'the reason for ' + q);
  last = noMatch.textContent;
  console.log('Q ' + q + ' => ' + noMatch.textContent + ' | visible=' + (visible() === before) + ' hint=' + (hint.textContent === hintBefore));
}
type('+');
await until(() => noMatch.textContent === 'Add a name next to "+"', 'the + reason');
const sources = doc.getElementById('ag-layer-sources');
sources.checked = true;
sources.dispatchEvent(new window.Event('change'));
await until(() => visible() === 2, 'the Sources layer to apply under the unreadable query');
console.log('LAYER while invalid: visible=' + visible() + ' still invalid=' + (input.getAttribute('aria-invalid') === 'true'));
type('member');
await until(() => input.getAttribute('aria-invalid') !== 'true' && noMatch.hidden, 'the flag to clear');
console.log('CLEARED visible=' + visible());
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert 'Q + => Add a name next to "+" | visible=true hint=true' in out, out
    assert 'Q kind:zzz => Unknown kind "zzz". Kinds: ' in out, out
    assert 'Q name:member => Unknown filter "name:". Use a name, tag:, or kind: | visible=true hint=true' in out, out
    assert 'Q - => Add a name after "-" | visible=true hint=true' in out, out
    assert 'Q a+b => Put + only at the start or end of "a+b" | visible=true hint=true' in out, out
    assert "LAYER while invalid: visible=2 still invalid=true" in out, out
    assert "CLEARED visible=2" in out, out


def test_docs_ui_lineage_search_grammar_parses_terms_and_names_the_unreadable_one() -> None:
    """The grammar is pure string logic, so it is checked directly: operators and depths on a name, tag/kind terms,
    `-` exclusion, space-separated terms, and the message for each term it cannot read."""
    selector = _SITE_DIR / "js" / "graph" / "selector.js"
    proc = _run_node(f"""
import {{ parseSearchQuery }} from {json.dumps(selector.as_uri())};
const shape = q => {{
  const r = parseSearchQuery(q);
  if (r.error) return 'ERROR ' + r.error;
  const t = x => x.type === 'name'
    ? x.name + '[' + (x.up ? 'up=' + x.up.levels : '') + (x.down ? 'down=' + x.down.levels : '') + ']'
    : x.type + ':' + (x.pattern ?? x.kind);
  return 'in(' + r.include.map(t).join(' ') + ') out(' + r.exclude.map(t).join(' ') + ')';
}};
for (const q of ['member', '+member', 'member+', '+member+', '2+member+1', '+3member', 'member+2',
                 '  a   b ', '-x tag:y kind:Tool', 'tag:', 'kind:', '+', '++', 'a+b', '-', 'name:x', 'kind:nope', '2+', '+2', '104', 'plan104+']) {{
  console.log('Q ' + JSON.stringify(q) + ' => ' + shape(q));
}}
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    expected = {
        '"member"': "in(member[]) out()",
        '"+member"': "in(member[up=null]) out()",
        '"member+"': "in(member[down=null]) out()",
        '"+member+"': "in(member[up=nulldown=null]) out()",
        '"2+member+1"': "in(member[up=2down=1]) out()",
        '"+3member"': "in(3member[up=null]) out()",
        '"member+2"': "in(member[down=2]) out()",
        '"  a   b "': "in(a[] b[]) out()",
        '"-x tag:y kind:Tool"': "in(tag:y kind:tool) out(x[])",
        '"tag:"': "in(tag:) out()",
        '"kind:"': "in(kind:) out()",
        '"+"': 'ERROR Add a name next to "+"',
        '"++"': 'ERROR Add a name next to "++"',
        '"a+b"': 'ERROR Put + only at the start or end of "a+b"',
        '"-"': 'ERROR Add a name after "-"',
        '"name:x"': 'ERROR Unknown filter "name:". Use a name, tag:, or kind:',
        '"2+"': 'ERROR Add a name next to "2+"',
        '"+2"': 'ERROR Add a name next to "+2"',
        '"104"': "in(104[]) out()",
        '"plan104+"': "in(plan104[down=null]) out()",
    }
    for query, shape in expected.items():
        assert f"Q {query} => {shape}\n" in out, out
    assert 'Q "kind:nope" => ERROR Unknown kind "nope". Kinds: agent, subagent, external' in out, out


def test_docs_ui_lineage_controls_have_light_theme_colours(tmp_path: Path) -> None:
    """The search bar, the workflow dropdown and the unreadable-query state each need an explicit light override
    (their dark colours are hard-coded); without one they stay dark on the light page."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const css = (sel, prop) => window.getComputedStyle(doc.querySelector(sel))[prop];
doc.getElementById('theme-toggle').click();
type('+');
await until(() => !noMatch.hidden && noMatch.classList.contains('is-error'), 'the unreadable-query state');
for (const [name, sel, prop] of [
  ['search bar', '#graph-search-bar', 'backgroundColor'],
  ['dropdown input', '#graph-workflow-filter', 'backgroundColor'],
  ['dropdown list', '#graph-workflow-list', 'backgroundColor'],
  ['error banner', '#graph-no-match', 'color'],
  ['error border', '#graph-search-bar', 'borderTopColor'],
]) console.log('COLOUR ' + name + ' = ' + css(sel, prop));
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    colours = {m[0]: m[1] for m in re.findall(r"COLOUR ([a-z ]+) = (.+)", proc.stdout)}
    for name in ("search bar", "dropdown input", "dropdown list"):
        assert _luminance(colours[name]) > 0.8, f"{name} stays dark in light mode: {colours[name]}"
    assert _rgb(colours["error banner"]) == _rgb("#c62828"), colours
    assert _rgb(colours["error border"]) == _rgb("#c62828"), colours


def test_docs_ui_lineage_workflow_dropdown_lists_every_workflow_and_narrows_as_you_type(tmp_path: Path) -> None:
    """The workflow picker behaves as a dropdown: closed it shows the workflow in the graph; opened it lists every
    workflow even though one is selected; typing narrows the list; Enter, a click, Esc and leaving the control do
    what a dropdown does."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const picker = doc.getElementById('graph-workflow-filter');
const list = doc.getElementById('graph-workflow-list');
const names = () => [...list.querySelectorAll('[role=option]')].map(o => o.textContent);
const key = k => picker.dispatchEvent(new window.KeyboardEvent('keydown', { key: k, bubbles: true, cancelable: true }));
const typeIn = v => { picker.value = v; picker.dispatchEvent(new window.Event('input', { bubbles: true })); };
const state = tag => console.log(tag + ': expanded=' + picker.getAttribute('aria-expanded') + ' hidden=' + list.hidden
  + ' value=' + picker.value + ' shown=' + window.ABT.selectedLineageWorkflow);
state('closed');
picker.focus();
picker.click();
state('opened');
console.log('options: ' + names().join(','));
console.log('selected option: ' + [...list.querySelectorAll('[aria-selected=true]')].map(o => o.textContent).join(','));
typeIn('ou');
console.log('typed ou: ' + names().join(','));
typeIn('o');
console.log('typed o: ' + names().join(','));
key('ArrowDown');
key('Enter');
state('picked with keys');
picker.click();
typeIn('zz');
console.log('typed zz: ' + list.textContent.trim());
key('Escape');
state('escaped');
typeIn('o');
console.log('typed while closed: open=' + !list.hidden + ' selected chars=' + (picker.selectionEnd - picker.selectionStart)
  + ' options=' + names().join(','));
key('Escape');
picker.click();
const first = list.querySelectorAll('[role=option]')[0];
const down = new window.MouseEvent('mousedown', { bubbles: true, cancelable: true });
first.dispatchEvent(down);
console.log('mousedown alone: still open=' + !list.hidden + ' focus kept=' + down.defaultPrevented);
first.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
state('picked by click');
picker.click();
typeIn('o');
picker.dispatchEvent(new window.FocusEvent('focusout', { bubbles: true }));
state('left the control');
picker.click();
typeIn('other');
picker.dispatchEvent(new window.Event('change', { bubbles: true }));
picker.dispatchEvent(new window.FocusEvent('focusout', { bubbles: true }));
state('abandoned an exact name');
picker.click();
list.querySelectorAll('[role=option]')[1].dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
state('picked by a click alone');
""",
        extra_workflow=("other", "outbox"),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "closed: expanded=false hidden=true value=main shown=main" in out, out
    assert "opened: expanded=true hidden=false value=main shown=main" in out, out
    assert "options: main,other,outbox" in out, out
    assert "selected option: main" in out, out
    assert "typed ou: outbox" in out, out
    assert "typed o: other,outbox" in out, out
    assert "picked with keys: expanded=false hidden=true value=outbox shown=outbox" in out, out
    assert "typed zz: No workflow matches" in out, out
    assert "escaped: expanded=false hidden=true value=outbox shown=outbox" in out, out
    assert "typed while closed: open=true selected chars=0 options=other,outbox" in out, out
    assert "mousedown alone: still open=true focus kept=true" in out, out
    assert "picked by click: expanded=false hidden=true value=main shown=main" in out, out
    assert "left the control: expanded=false hidden=true value=main shown=main" in out, out
    assert "abandoned an exact name: expanded=false hidden=true value=main shown=main" in out, out
    assert "picked by a click alone: expanded=false hidden=true value=other shown=other" in out, out


def test_docs_ui_lineage_workflow_picker_switches_only_to_known_names(tmp_path: Path) -> None:
    """Choosing a known name switches the graph; a partial or unknown name leaves the shown workflow in place."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const picker = doc.getElementById('graph-workflow-filter');
console.log('shown before: ' + window.ABT.selectedLineageWorkflow);
picker.value = 'other';
window.applyWorkflowFilterGraph();
console.log('shown after other: ' + window.ABT.selectedLineageWorkflow + ' picker=' + picker.value);
picker.value = 'oth';
window.applyWorkflowFilterGraph();
console.log('shown after oth: ' + window.ABT.selectedLineageWorkflow + ' picker=' + picker.value);
""",
        extra_workflow="other",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "shown before: main" in out, out
    assert "shown after other: other picker=other" in out, out
    assert "shown after oth: other picker=other" in out, out


def test_docs_ui_lineage_search_points_at_the_picker_for_a_workflow_name(tmp_path: Path) -> None:
    """A workflow name typed in the resource search matches no node, so the banner says which picker
    switches to it. The workflow already shown gets no such hint."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
type('other');
await until(() => !noMatch.hidden && noMatch.textContent.includes('"other"'), 'the banner for other');
console.log('banner other: ' + noMatch.textContent);
type('main');
await until(() => !noMatch.hidden && noMatch.textContent.includes('"main"'), 'the banner for main');
console.log('banner main: ' + noMatch.textContent);
""",
        extra_workflow="other",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert (
        'banner other: No resources match "other". Pick the "other" workflow in the workflow dropdown to show its graph'
    ) in out, out
    assert 'banner main: No resources match "main"\n' in out, out


def test_docs_ui_lineage_picking_the_workflow_named_in_the_search_clears_that_search(tmp_path: Path) -> None:
    """Following the picker hint must show the workflow's graph: the workflow name typed into the resource
    search is cleared, while a search for anything else is kept."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const search = doc.getElementById('graph-search-input');
const picker = doc.getElementById('graph-workflow-filter');
type('other');
await until(() => !noMatch.hidden && noMatch.textContent.includes('"other"'), 'the banner for other');
picker.value = 'other';
window.applyWorkflowFilterGraph();
console.log('after pick other: search=[' + search.value + '] visible=' + visible() + ' banner hidden=' + noMatch.hidden);
""",
        extra_workflow="other",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert "after pick other: search=[] visible=" in out, out
    assert "banner hidden=true" in out, out
    assert "visible=0 " not in out, out


def test_docs_ui_lineage_repicking_the_shown_workflow_does_not_rebuild_the_graph(tmp_path: Path) -> None:
    """Re-picking the workflow already shown, even with stray whitespace, must not rebuild the graph:
    a rebuild resets the view and closes the detail panel."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const picker = doc.getElementById('graph-workflow-filter');
const before = cy.getElementById('agent:member')[0];
picker.value = 'main ';
window.applyWorkflowFilterGraph();
console.log('same node: ' + (cy.getElementById('agent:member')[0] === before) + ' shown=' + window.ABT.selectedLineageWorkflow);
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "same node: true shown=main" in proc.stdout, proc.stdout


def test_docs_ui_lineage_picking_a_workflow_keeps_an_unrelated_search(tmp_path: Path) -> None:
    proc = _run_lineage_search_script(
        tmp_path,
        """
const search = doc.getElementById('graph-search-input');
const picker = doc.getElementById('graph-workflow-filter');
type('member');
await until(() => visible() === 1, 'the member match');
picker.value = 'other';
window.applyWorkflowFilterGraph();
console.log('kept: search=[' + search.value + ']');
""",
        extra_workflow="other",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "kept: search=[member]" in proc.stdout, proc.stdout


def test_docs_ui_lineage_names_the_unchecked_layers_when_they_empty_the_canvas(tmp_path: Path) -> None:
    """A query that matches nodes whose layer is switched off must not claim nothing matches."""
    proc = _run_lineage_search_script(
        tmp_path,
        """
const source = () => cy.getElementById('pnode:member_src').visible();
window.ABT.agentLineageLayers.sources = true;
type('member_src');
await until(() => source() && visible() === 1, 'the source to show');
window.ABT.agentLineageLayers.sources = false;
window.applyCombinedGraphFilter();
await until(() => !noMatch.hidden, 'the layer banner');
console.log('layers off: ' + noMatch.textContent);
window.ABT.agentLineageLayers.sources = true;
window.applyCombinedGraphFilter();
await until(() => noMatch.hidden && source(), 'the source to return');
console.log('layers on: banner hidden=' + noMatch.hidden);
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert 'layers off: "member_src" matches 1 resource, all hidden by the unchecked layers' in out, out
    assert "layers on: banner hidden=true" in out, out


def test_docs_ui_lineage_tag_queries_report_no_match_and_an_empty_tag_matches_every_node(tmp_path: Path) -> None:
    proc = _run_lineage_search_script(
        tmp_path,
        """
const baseline = visible();
type('tag:nonexistent');
await until(() => !noMatch.hidden, 'the tag no-match banner');
console.log('tag nonexistent: ' + noMatch.textContent);
type('tag:');
await until(() => noMatch.hidden && visible() === baseline, 'an empty tag to match every node');
console.log('empty tag: banner hidden=' + noMatch.hidden + ' same as unfiltered=' + (visible() === baseline));
""",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    out = proc.stdout
    assert 'tag nonexistent: No resources match "tag:nonexistent"' in out, out
    assert "empty tag: banner hidden=true same as unfiltered=true" in out, out


def test_docs_ui_lineage_light_theme_restyles_every_node_kind(tmp_path: Path) -> None:
    """Switching theme must recolor every node kind, not only the older ones, and switching back
    must restore the dark palette."""
    _require_cytoscape()
    _write_workflow_filter_layers_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
{_REAL_CYTOSCAPE_PRELUDE}
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  window.showTab('agents');
  for (let i = 0; i < 80; i++) {{
    if (window.__TEST_CY__ && window.__abtUpdateCyTheme) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(() => {{
  const cy = window.__TEST_CY__;
  const kinds = ['agent', 'subagent', 'external', 'context', 'mcp', 'tool', 'skill',
                 'source', 'exposure', 'prompt', 'trigger', 'approval_gate', 'decision'];
  cy.add(kinds.map(k => ({{ group: 'nodes', data: {{ id: 'probe:' + k, label: k, nodeKind: k }} }})));
  const bg = () => Object.fromEntries(kinds.map(k => [k, cy.getElementById('probe:' + k).style('background-color')]));
  const dark = bg();
  window.__abtUpdateCyTheme(true);
  const light = bg();
  window.__abtUpdateCyTheme(false);
  const back = bg();
  console.log('unchanged in light: ' + JSON.stringify(kinds.filter(k => light[k] === dark[k])));
  console.log('dark restored: ' + JSON.stringify(kinds.every(k => back[k] === dark[k])));
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "unchanged in light: []" in proc.stdout, proc.stdout
    assert "dark restored: true" in proc.stdout, proc.stdout


_NODE_KINDS = (
    "agent", "subagent", "external", "context", "mcp", "tool", "skill",
    "source", "exposure", "prompt", "trigger", "approval_gate", "decision",
)  # fmt: skip
_EDGE_PROBES = (
    {},
    {"edgeKind": "agent_delegates"},
    {"edgeKind": "agent_routes"},
    {"edgeKind": "context_to_agent"},
    {"edgeKind": "mcp_to_agent"},
    {"edgeKind": "tool_to_agent"},
    {"edgeKind": "agent_uses_skill"},
    {"edgeKind": "source_to_agent"},
    {"edgeKind": "agent_to_exposure"},
    {"edgeKind": "trigger_to_agent"},
    {"edgeKind": "agent_to_approval_gate"},
    {"branch": "condition"},
    {"branch": "default"},
)  # fmt: skip
# The light-mode #cy background (styles.css, `body.light-theme #cy`).
_LIGHT_CANVAS = "#e8ebf2"


def _rgb(color: str) -> tuple[float, float, float]:
    color = color.strip()
    if color.startswith("#"):
        return tuple(int(color[i : i + 2], 16) / 255 for i in (1, 3, 5))  # type: ignore[return-value]
    r, g, b = (int(v) for v in re.findall(r"\d+", color)[:3])
    return r / 255, g / 255, b / 255


def _luminance(color: str) -> float:
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (lin(c) for c in _rgb(color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_docs_ui_lineage_colours_are_consistent_in_both_themes(tmp_path: Path) -> None:
    """Each theme must colour every node kind (plain and selected), every edge kind and the legend from the
    same palette: light mode keeps no dark fills, edges stay visible on the light canvas, and a legend swatch
    shows the colours of the node it describes."""
    _require_cytoscape()
    _write_workflow_filter_layers_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
import {{ createRequire }} from 'node:module';
const require = createRequire(import.meta.url);
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
{_REAL_CYTOSCAPE_PRELUDE}
}} }});
const {{ window }} = dom;
async function waitBoot() {{
  window.showTab('agents');
  for (let i = 0; i < 80; i++) {{
    if (window.__TEST_CY__ && window.__abtUpdateCyTheme) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
const kinds = {json.dumps(list(_NODE_KINDS))};
const edgeProbes = {json.dumps(list(_EDGE_PROBES))};
waitBoot().then(() => {{
  const cy = window.__TEST_CY__;
  cy.add(kinds.flatMap(k => [
    {{ group: 'nodes', data: {{ id: 'probe:' + k, label: k, nodeKind: k }} }},
    {{ group: 'nodes', data: {{ id: 'sel:' + k, label: k, nodeKind: k }}, classes: 'selected' }},
  ]));
  cy.add({{ group: 'nodes', data: {{ id: 'e:a', label: 'a' }} }});
  cy.add({{ group: 'nodes', data: {{ id: 'e:b', label: 'b' }} }});
  edgeProbes.forEach((d, i) => {{
    cy.add({{ group: 'edges', data: {{ id: 'edge:' + i, source: 'e:a', target: 'e:b', ...d }} }});
    cy.add({{ group: 'edges', data: {{ id: 'conn:' + i, source: 'e:a', target: 'e:b', ...d }}, classes: 'connected' }});
  }});
  const swatches = [...window.document.querySelectorAll('.legend-swatch')].map(el => {{
    const mode = [...el.classList].find(c => c.startsWith('mode-')).slice(5);
    return {{ kind: mode === 'approval' ? 'approval_gate' : mode, el }};
  }});
  const snapshot = () => ({{
    nodes: Object.fromEntries(kinds.flatMap(k => ['probe:', 'sel:'].map(p => {{
      const n = cy.getElementById(p + k);
      return [p + k, {{ bg: n.style('background-color'), border: n.style('border-color'), text: n.style('color') }}];
    }}))),
    edges: Object.fromEntries(cy.edges().map(e => [e.id(), e.style('line-color')])),
    legend: swatches.map(({{ kind, el }}) => {{
      const cs = window.getComputedStyle(el);
      return {{ kind, bg: cs.backgroundColor, border: cs.borderTopColor }};
    }}),
  }});
  const out = {{ dark: snapshot() }};
  window.document.getElementById('theme-toggle').click();
  out.light = snapshot();
  window.document.getElementById('theme-toggle').click();
  out.back = snapshot();
  console.log('SNAPSHOT ' + JSON.stringify(out));
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    snap = json.loads(
        next(line for line in proc.stdout.splitlines() if line.startswith("SNAPSHOT "))[len("SNAPSHOT ") :]
    )

    assert snap["back"] == snap["dark"], "switching to light and back must restore the dark colours exactly"
    dark_fills = [k for k, v in snap["light"]["nodes"].items() if _luminance(v["bg"]) < 0.5]
    assert dark_fills == [], f"dark fills in light mode: {dark_fills}"
    faint_edges = [k for k, v in snap["light"]["edges"].items() if _contrast(v, _LIGHT_CANVAS) < 3]
    assert faint_edges == [], f"edges below 3:1 on the light canvas: {faint_edges}"
    dark_edges, light_edges = snap["dark"]["edges"], snap["light"]["edges"]
    flattened = [
        _EDGE_PROBES[i]
        for i in range(len(_EDGE_PROBES))
        if dark_edges[f"edge:{i}"] != dark_edges["edge:0"] and light_edges[f"edge:{i}"] == light_edges["edge:0"]
    ]
    assert flattened == [], f"edge kinds coloured in dark mode but plain in light mode: {flattened}"
    for theme in ("dark", "light"):
        nodes = snap[theme]["nodes"]
        mismatched = [
            f"{theme}/{s['kind']}"
            for s in snap[theme]["legend"]
            if (_rgb(s["bg"]), _rgb(s["border"]))
            != (_rgb(nodes["probe:" + s["kind"]]["bg"]), _rgb(nodes["probe:" + s["kind"]]["border"]))
        ]
        assert mismatched == [], f"legend swatches that differ from their node: {mismatched}"


def test_docs_ui_bundled_libraries_highlight_sanitize_and_theme(tmp_path: Path) -> None:
    """marked, DOMPurify, highlight.js and the fonts ship inside the page: fenced code is highlighted,
    hostile markdown is sanitized, and the highlight theme follows the light/dark toggle."""
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async () => ({{ ok: false }});
  win.HTMLCanvasElement.prototype.getContext = () => ({{ font: '', measureText: t => ({{ width: String(t).length * 7 }}) }});
  win.matchMedia = () => ({{ matches: false, addEventListener() {{}} }});
}} }});
const {{ window }} = dom;
const doc = window.document;
async function waitBoot() {{
  for (let i = 0; i < 40; i++) {{
    if (window.ABT && window.ABT.markdownToSafeHtml) return;
    await new Promise(r => setTimeout(r, 25));
  }}
  throw new Error('boot timeout');
}}
waitBoot().then(() => {{
  const md = window.ABT.markdownToSafeHtml;
  const code = md('```python\\ndef f():\\n    return 1\\n```');
  console.log('highlighted: ' + code.includes('hljs-keyword'));
  const payloads = [
    '<img src=x onerror=alert(1)>',
    '[x](javascript:alert(1))',
    '<script>alert(1)</script>',
    '<svg onload=alert(1)><circle/></svg>',
    '<a href="JaVaScRiPt:alert(1)">x</a>',
    '<iframe src="javascript:alert(1)"></iframe>',
  ];
  const evil = payloads.map(md).join('');
  console.log('sanitized: ' + (!/onerror|onload|javascript:|<script|<iframe/i.test(evil)));
  console.log('fonts inlined: ' + doc.getElementById('abt-fonts').textContent.includes('data:font/woff2'));
  const dark = doc.getElementById('hljs-dark');
  const light = doc.getElementById('hljs-light');
  console.log('dark theme initially: ' + (!dark.disabled && light.disabled));
  doc.getElementById('theme-toggle').click();
  console.log('light theme after toggle: ' + (dark.disabled && !light.disabled));
  process.exit(0);
}}).catch(e => {{ console.error(e); process.exit(1); }});
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    for line in (
        "highlighted: true",
        "sanitized: true",
        "fonts inlined: true",
        "dark theme initially: true",
        "light theme after toggle: true",
    ):
        assert line in proc.stdout, proc.stdout


def test_docs_ui_light_theme_restyles_prompt_panels(tmp_path: Path) -> None:
    """System prompts and markdown bodies are dark panels by default; the light theme must override them."""
    _write_minimal_docs_project(tmp_path)
    html_path = tmp_path / "index.html"
    html_path.write_text(_render_docs_html(tmp_path), encoding="utf-8")

    proc = _run_node(f"""
import {{ JSDOM }} from 'jsdom';
import fs from 'node:fs';
const html = fs.readFileSync({json.dumps(str(html_path))}, 'utf8');
const dom = new JSDOM(html, {{ runScripts: 'dangerously', url: 'http://127.0.0.1:8080/', beforeParse(win) {{
  win.fetch = async () => ({{ ok: false }});
  win.HTMLCanvasElement.prototype.getContext = () => ({{ font: '', measureText: t => ({{ width: String(t).length * 7 }}) }});
  win.matchMedia = () => ({{ matches: false, addEventListener() {{}} }});
}} }});
const {{ window }} = dom;
const doc = window.document;
setTimeout(() => {{
  const panels = ['prompt-block', 'prompt-block-md'].map(cls => {{
    const el = doc.createElement('div');
    el.className = cls;
    doc.body.appendChild(el);
    return el;
  }});
  const bg = () => panels.map(el => window.getComputedStyle(el).backgroundColor);
  const dark = bg();
  doc.body.classList.add('light-theme');
  const light = bg();
  console.log('dark panels: ' + JSON.stringify(dark));
  console.log('restyled in light: ' + panels.every((_, i) => light[i] !== dark[i]));
  process.exit(0);
}}, 300);
""")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "restyled in light: true" in proc.stdout, proc.stdout
