// Third-party code and assets bundled into the page so the generated HTML works offline from file://.
import cytoscape from 'cytoscape';
import cytoscapeDagre from 'cytoscape-dagre';
import hljs from 'highlight.js/lib/core';
import bash from 'highlight.js/lib/languages/bash';
import diff from 'highlight.js/lib/languages/diff';
import ini from 'highlight.js/lib/languages/ini';
import javascript from 'highlight.js/lib/languages/javascript';
import json from 'highlight.js/lib/languages/json';
import markdown from 'highlight.js/lib/languages/markdown';
import python from 'highlight.js/lib/languages/python';
import sql from 'highlight.js/lib/languages/sql';
import typescript from 'highlight.js/lib/languages/typescript';
import xml from 'highlight.js/lib/languages/xml';
import yaml from 'highlight.js/lib/languages/yaml';
import hljsDarkCss from 'highlight.js/styles/github-dark.min.css?inline';
import hljsLightCss from 'highlight.js/styles/github.min.css?inline';
import fontsCss from '../fonts.css?inline';

cytoscape.use(cytoscapeDagre);

Object.entries({ bash, diff, ini, javascript, json, markdown, python, sql, typescript, xml, yaml }).forEach(
  ([name, language]) => hljs.registerLanguage(name, language),
);

function addStyle(id, css, { disabled = false } = {}) {
  const el = document.createElement('style');
  el.id = id;
  el.textContent = css;
  document.head.appendChild(el);
  el.disabled = disabled;
}

addStyle('abt-fonts', fontsCss);
addStyle('hljs-dark', hljsDarkCss);
// 09-theme.js flips these two when the theme toggles.
addStyle('hljs-light', hljsLightCss, { disabled: true });

export { cytoscape, hljs };
