// The "Trigger" grouping in Analysis: attributes fire threads and their
// sub-threads to the trigger id, uses live trigger names, and falls back
// cleanly when triggers.json is missing.
import fs from 'fs';

const html = fs.readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const src = html.match(/<script>([\s\S]*)<\/script>\s*<\/body>/)[1];

// --- minimal DOM / SDK stubs -------------------------------------------------
const els = new Map();
function mkEl(id) {
  return {
    id, children: [], dataset: {}, style: {}, open: false, hidden: false,
    classList: { _s: new Set(), add(...c) { c.forEach((x) => this._s.add(x)); }, remove(...c) { c.forEach((x) => this._s.delete(x)); },
      toggle(c, on) { on ? this._s.add(c) : this._s.delete(c); }, contains(c) { return this._s.has(c); } },
    _text: '', set textContent(v) { this._text = String(v); }, get textContent() { return this._text; },
    insertAdjacentHTML(_w, h) { this._html = h + (this._html || ''); },
    set innerHTML(v) { this._html = v; if (v === '') this.children = []; }, get innerHTML() { return this._html || ''; },
    setAttribute() {}, getAttribute() { return null; }, addEventListener() {}, appendChild(c) { this.children.push(c); },
    insertBefore(c) { this.children.push(c); }, removeChild() {},
    querySelector(sel) { this._q = this._q || {}; if (!this._q[sel]) this._q[sel] = mkEl('q'); return this._q[sel]; },
    querySelectorAll() { return []; }, get firstChild() { return this.children[0] || null; },
    get lastChild() { return this.children[this.children.length - 1] || null; },
    get offsetWidth() { return 1; }, getBoundingClientRect() { return { top: 0, left: 0, width: 0, height: 0, bottom: 0 }; },
    value: '7', focus() {}, click() {},
  };
}
function getEl(id) { if (!els.has(id)) els.set(id, mkEl(id)); return els.get(id); }

global.document = { getElementById: getEl, querySelector: () => null, querySelectorAll: () => [],
  createElement: () => mkEl('new'), addEventListener() {}, body: { appendChild() {} }, hidden: false, baseURI: 'https://x/ws/app/token-cost/' };
global.location = { pathname: '/dev/app/token-cost/', origin: 'https://host', href: 'https://host/dev/app/token-cost/' };
global.window = { addEventListener() {}, innerWidth: 1200, AudioContext: null, location: global.location };
Object.defineProperty(globalThis, 'navigator', { value: { platform: 'MacIntel', userAgent: 'node', maxTouchPoints: 0 }, configurable: true });
global.performance = { now: () => Date.now() };
global.localStorage = { getItem: () => null, setItem() {} };
global.setInterval = () => 0;
global.setTimeout = () => 0;
global.clearTimeout = () => {};
global.fetch = async () => ({ ok: true, json: async () => [] });

const priceTableRaw = fs.readFileSync(new URL('./fixtures/price-table.json', import.meta.url), 'utf8');
const emptyDaily = { generated: new Date().toISOString(), last_sequence: 0, bucket_edges: [0, 32000, 64000, 128000, 200000, 400000], days: {}, hours: {} };
const reject = () => Promise.reject(Object.assign(new Error('HTTP 404'), { httpCode: 404 }));
const disk = { triggers: null, threads: null };
let liveTriggers = [];
let liveThreads = [];

const sseHandlers = new Map();
global.lucidos = {
  apiUrl: (s) => '/dev/api/v1' + (s.startsWith('/') ? s : '/' + s),
  ui: { applyPreferences() {}, watchPreferences() {}, enhanceSelects() {}, toast() {}, navigate() {},
    Select: { create: (o) => { const sel = { element: mkEl('sel'), options: o.options, value: o.value, getValue: () => sel.value,
      setValue(v) { sel.value = v; }, setOptions(x) { sel.options = x; }, destroy() {} }; return sel; } } },
  priceTable: { get: async () => JSON.parse(priceTableRaw) },
  data: {
    read: async (p) => {
      if (p.includes('triggers.json')) return disk.triggers ? JSON.stringify(disk.triggers) : reject();
      if (p.includes('threads-daily')) return disk.threads ? JSON.stringify(disk.threads) : reject();
      if (p.includes('ui-state')) return '{}';
      if (p.includes('daily.json')) return JSON.stringify(emptyDaily);
      return reject();
    },
    write: async () => ({ success: true }), url: (p) => '/dev/data/' + p,
  },
  events: { query: async () => [] }, request: async () => [],
  threads: { list: async () => liveThreads },
  triggers: { list: async () => liveTriggers },
  sse: { connect() {}, on(type, handler) { sseHandlers.set(type, handler); } },
  utils: { escapeHtml: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'),
    escapeHtmlAttr: (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;'),
    timeAgo: () => '1m ago' },
};

const harness = src + `
;globalThis.__tc = {
  renderAnalysis, factsFor, groupLevel, dimOf, dimLabel, threadMeta, localDay,
  setGroups(g){ groups = g; },
  setPricing(p){ pricing = p; },
  reset(){ threadsDaily = null; threadsState = 'idle'; triggersDoc = null; triggersState = 'idle';
           triggerNames.clear(); threadMeta.clear(); threadLookupAt = 0; },
};
`;
new Function(harness)();
global.window.lucidos = global.lucidos;
const tc = globalThis.__tc;
const settle = async () => { for (let i = 0; i < 4; i++) await new Promise((r) => setImmediate(r)); };
await settle();

let pass = 0, fail = 0;
const ok = (c, m) => { if (c) { pass++; console.log('  ok  ' + m); } else { fail++; console.log('  FAIL ' + m); } };
const near = (a, b) => Math.abs(a - b) < 1e-9;

tc.setPricing({ currency: 'USD', producers: {}, fx: { rates: { USD: 1 } }, models: {
  'acme-1': { uncached_in: 1, cache_write: 0, cache_read: 0, out: 0 },
  'acme-2': { uncached_in: 2, cache_write: 0, cache_read: 0, out: 0 },
} });

const dayOffset = (n) => { const d = new Date(); d.setHours(12, 0, 0, 0); d.setDate(d.getDate() + n); return tc.localDay(d); };
const today = dayOffset(0), d3 = dayOffset(-3);
const at = (day, hh) => new Date(`${day}T${hh}:00:00`).toISOString();
const F = ['calls', 'cached_calls', 'in'];

const threadsFile = () => ({
  last_sequence: 0, fields: F, hours: {},
  threads: { a1: ['Daily digest', null], a2: ['Morning digest', null], a2kid: ['Digest helper', 'a2'], solo: ['Unrelated', null] },
  days: {
    [today]: { a1: { 'trigger|acme-1|': [1, 0, 1e6] }, a2kid: { 'claude_code|acme-2|high': [1, 0, 2e6] }, solo: { 'main_llm|acme-1|': [1, 0, 7e6] } },
    [d3]: { a2: { 'trigger|acme-1|': [1, 0, 3e6] } },
  },
});

const triggersFile = () => ({
  generated: new Date().toISOString(), last_sequence: 0, timezone: 'Europe/Oslo', fields: F,
  triggers: { 'trg-a': { name: 'Morning digest', fires: { [today]: 1, [d3]: 1 } } },
  threads: { a1: ['trg-a', at(today, '08')], a2: ['trg-a', at(d3, '08')] },
  calls: {},
});

console.log('\n1. missing triggers.json leaves Trigger out with a note');
tc.reset(); disk.triggers = null; disk.threads = threadsFile();
tc.setGroups(['trigger']);
tc.renderAnalysis([today, d3], 'all');
await settle();
tc.renderAnalysis([today, d3], 'all');
ok(/no trigger rollup yet/i.test(getEl('an-note').textContent) && !getEl('an-note').hidden, 'note says there is no trigger rollup yet');

console.log('\n2. Trigger grouping folds fires and sub-threads under the live trigger name');
tc.reset(); disk.triggers = triggersFile(); disk.threads = threadsFile();
liveTriggers = [{ id: 'trg-a', name: 'Digest (renamed)' }];
tc.setGroups(['trigger']);
tc.renderAnalysis([today, d3], 'all');
await settle();
const facts = [today, d3].flatMap((d) => tc.factsFor(d, null, true));
const grouped = tc.groupLevel(facts, ['trigger'], '');
const a = grouped.find((n) => n.id === 'trg-a');
const non = grouped.find((n) => n.id === '');
ok(a && near(a.cost, 1 + 3 + 4), 'trigger row includes both fires and the sub-thread: ' + (a && a.cost));
ok(tc.dimLabel('trigger', 'trg-a') === 'Digest (renamed)', 'uses the live trigger name');
ok(non && near(non.cost, 7) && tc.dimLabel('trigger', '') === 'Not a trigger', 'non-trigger threads group under Not a trigger');

console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
