/* The Lineage search grammar. Pure string logic, no graph or DOM access.
 *
 * A query is space-separated terms; matches of the plain terms add up, and a term starting with `-` takes its
 * matches out again. A term is a name, `tag:pattern` or `kind:kind`. A name may carry graph operators: `+name`
 * adds what feeds it, `name+` what it feeds, and a number limits the levels (`2+name`, `name+1`). Terms are cut at
 * whitespace, so a name or tag containing a space cannot be searched. */

import { NODE_COLORS } from './palette.js';

const NODE_KINDS = Object.keys(NODE_COLORS).filter(kind => kind !== 'default');

export function tagPatternMatchesNodeTags(tags, pattern) {
  const pat = pattern.trim();
  if (!pat) return true;
  const esc = pat.replace(/[.+^${}()|[\]\\]/g, '\\$&').replace(/\*/g, '.*').replace(/\?/g, '.');
  const re = new RegExp('^' + esc + '$', 'i');
  return (tags || []).some(t => re.test(String(t)));
}

// A number is a depth only next to a `+` that follows or precedes the name (`2+name`, `name+1`), so `+2fa` is the
// name `2fa` with its upstream.
const NAME_TERM = /^(?:(?<up>\d*)\+)?(?<name>[^+]+?)(?:\+(?<down>\d*))?$/;

// Levels to follow: `null` is unlimited, which is what a bare `+` means.
function depth(raw) {
  return raw === '' ? null : Number(raw);
}

function parseName(token) {
  const m = token.match(NAME_TERM);
  if (!m) {
    return token.includes('+') && token.replace(/[+\d]/g, '') === ''
      ? { error: `Add a name next to "${token}"` }
      : { error: `Put + only at the start or end of "${token}"` };
  }
  const { up, name, down } = m.groups;
  // `2+` and `+2` read as a name made of digits, but the digits are a depth whose name is still to come.
  if ((up !== undefined || down !== undefined) && /^\d+$/.test(name)) return { error: `Add a name next to "${token}"` };
  return {
    type: 'name',
    name,
    up: up === undefined ? null : { levels: depth(up) },
    down: down === undefined ? null : { levels: depth(down) },
  };
}

function parseTerm(token) {
  const prefixed = token.match(/^([A-Za-z_]+):(.*)$/);
  if (!prefixed) return parseName(token);
  const key = prefixed[1].toLowerCase();
  const value = prefixed[2];
  if (key === 'tag') return { type: 'tag', pattern: value };
  if (key === 'kind') {
    const kind = value.toLowerCase();
    if (kind && !NODE_KINDS.includes(kind)) return { error: `Unknown kind "${value}". Kinds: ${NODE_KINDS.join(', ')}` };
    return { type: 'kind', kind };
  }
  return { error: `Unknown filter "${prefixed[1]}:". Use a name, tag:, or kind:` };
}

// `tag:` and `kind:` with nothing after the colon: a query still being typed, which keeps every node when it
// adds matches and removes none when it takes them away.
export const isEmptyFilter = term => (term.type === 'tag' && !term.pattern.trim()) || (term.type === 'kind' && !term.kind);

/** Returns `{ include: [term], exclude: [term] }`, or `{ error }` naming the first term that cannot be read. */
export function parseSearchQuery(query) {
  const include = [];
  const exclude = [];
  for (const token of query.split(/\s+/).filter(Boolean)) {
    const negated = token.startsWith('-');
    const body = negated ? token.slice(1) : token;
    if (!body) return { error: 'Add a name after "-"' };
    const term = parseTerm(body);
    if (term.error) return { error: term.error };
    (negated ? exclude : include).push(term);
  }
  return { include, exclude };
}
