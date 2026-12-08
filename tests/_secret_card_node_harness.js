// Behavioral (not string-match) harness for the credential-prompt card in
// static/messages.js. Extracts the self-contained secret-card module block
// and runs it in a minimal fake-DOM sandbox so respondSecret/cancelSecret/
// showSecretCard/hideSecretCard actually execute, with a mock `api()` whose
// resolution timing we control -- the thing a pure source-text assertion
// cannot exercise (owner-snapshot-before-hide, stale-response-must-not-
// mutate-other-prompt, confirmed-save-only toasts).
'use strict';
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const MESSAGES_PATH = path.join(__dirname, '..', 'static', 'messages.js');
const src = fs.readFileSync(MESSAGES_PATH, 'utf8');
const start = src.indexOf('// ── Protected credential prompt');
const end = src.indexOf('var _clarifyEventSource');
if (start < 0 || end < 0) throw new Error('could not locate secret-card module block');
const block = src.slice(start, end);

function makeElement(tag) {
  const el = {
    tagName: String(tag || '').toUpperCase(),
    _children: [],
    classList: {
      _set: new Set(),
      add(...names) { names.forEach(n => this._set.add(n)); },
      remove(...names) { names.forEach(n => this._set.delete(n)); },
      contains(n) { return this._set.has(n); },
      toggle(n, on) { if (on) this._set.add(n); else this._set.delete(n); },
    },
    attrs: {},
    style: {},
    value: '',
    disabled: false,
    textContent: '',
    childNodes: [],
    setAttribute(k, v) { this.attrs[k] = v; },
    getAttribute(k) { return this.attrs[k]; },
    appendChild(child) { this._children.push(child); this.childNodes.push(child); return child; },
    addEventListener() {},
    focus() {},
    querySelector() { return null; },
  };
  Object.defineProperty(el, 'innerHTML', {
    get() { return this._innerHTML || ''; },
    set(v) { this._innerHTML = v; },
  });
  return el;
}

function buildSandbox() {
  const byId = new Map();
  const document = {
    createElement: (tag) => makeElement(tag),
    createElementNS: (_ns, tag) => makeElement(tag),
    getElementById: (id) => byId.get(id) || null,
    activeElement: null,
    documentElement: {},
    addEventListener() {},
    createTextNode: (text) => ({ nodeType: 3, textContent: String(text) }),
  };
  const $ = (id) => {
    if (!byId.has(id)) {
      // _ensureSecretCardDom creates these lazily via document.createElement + ids;
      // register them the first time showSecretCard/etc looks them up so the
      // sandbox mirrors the real DOM's id-indexed lookup.
      return null;
    }
    return byId.get(id);
  };
  const toasts = [];
  const statuses = [];
  const apiCalls = [];
  const pendingApiResolvers = [];
  const sandbox = {
    console,
    setInterval: () => 1,
    clearInterval: () => {},
    document,
    $,
    _byId: byId,
    S: { session: { session_id: 'sid-A' } },
    t: (key) => ({
      secret_saved: 'Credential saved securely.',
      secret_received_unconfirmed: 'Credential received — confirming it was stored…',
      secret_store_failed: 'Credential could not be stored.',
    }[key] || key),
    showToast: (msg) => { toasts.push(msg); },
    setStatus: (msg) => { statuses.push(msg); },
    syncTopbar: () => {},
    applyLocaleToDOM: () => {},
    _promptActiveSessionId: () => sandbox.S.session && sandbox.S.session.session_id,
    _sessionProfileMismatchFromError: (e) => !!(e && e.profileMismatch),
    api: (url, opts) => {
      apiCalls.push({ url, opts });
      return new Promise((resolve, reject) => {
        pendingApiResolvers.push({ url, opts, resolve, reject });
      });
    },
    _isImeEnter: () => false,
    __test__: { toasts, statuses, apiCalls, pendingApiResolvers },
  };
  // _ensureSecretCardDom builds elements and reads them back by id via $();
  // patch createElement so every created element auto-registers under the id
  // it is later given via `.id = "..."` (a setter intercept).
  document.createElement = (tag) => {
    const el = makeElement(tag);
    let _id = '';
    Object.defineProperty(el, 'id', {
      get() { return _id; },
      set(v) { _id = v; byId.set(v, el); },
    });
    return el;
  };
  // _ensureSecretCardDom mounts the card under #msgInner (falling back to
  // #messages); register a host so the card actually gets built.
  byId.set('msgInner', makeElement('div'));
  return vm.createContext(sandbox);
}

async function flushMicrotasks() {
  await new Promise((r) => setTimeout(r, 0));
  await new Promise((r) => setTimeout(r, 0));
}

async function run() {
  const results = [];
  const check = (name, cond) => results.push({ name, pass: !!cond });

  // ── Scenario 1: cancelSecret snapshots the owner BEFORE hide() clears it ──
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext(
      "showSecretCard({secret_id:'sec-1', stream_id:'stream-1', env_var:'FOO_KEY', session_id:'sid-A'})",
      ctx
    );
    vm.runInContext('cancelSecret()', ctx);
    await flushMicrotasks();
    const calls = ctx.__test__.apiCalls;
    const sentStreamId = calls.length ? JSON.parse(calls[calls.length - 1].opts.body).stream_id : null;
    check('cancel sends the snapshotted stream_id, not an empty one', sentStreamId === 'stream-1');
  }

  // ── Scenario 2: a stale deferred respond() for a NEW prompt in the same
  //    session must not hide the new prompt's card or wipe its typed input ──
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext(
      "showSecretCard({secret_id:'sec-old', stream_id:'stream-old', env_var:'OLD_KEY', session_id:'sid-A'})",
      ctx
    );
    vm.runInContext("$('secretInput').value = 'typed-old-value'", ctx);
    // Fire-and-forget the first submit; it will resolve AFTER a newer prompt
    // has already replaced it.
    vm.runInContext('respondSecret()', ctx);
    await flushMicrotasks();
    // A new prompt opens (supersedes) before the first response arrives.
    vm.runInContext(
      "showSecretCard({secret_id:'sec-new', stream_id:'stream-new', env_var:'NEW_KEY', session_id:'sid-A'})",
      ctx
    );
    vm.runInContext("$('secretInput').value = 'typed-new-value'", ctx);
    // Now resolve the FIRST request.
    const resolvers = ctx.__test__.pendingApiResolvers;
    resolvers[0].resolve({ ok: true, accepted: true, stored: true, stored_as: 'OLD_KEY' });
    await flushMicrotasks();
    const stillShowingNew = vm.runInContext("$('secretInput').value", ctx) === 'typed-new-value';
    const cardVisible = vm.runInContext("$('secretCard').classList.contains('visible')", ctx);
    check('stale response for a superseded prompt does not wipe the new prompt input', stillShowingNew);
    check('stale response for a superseded prompt does not hide the new prompt card', cardVisible);
  }

  // ── Scenario 3: no success toast unless the save is actually confirmed ──
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext(
      "showSecretCard({secret_id:'sec-1', stream_id:'stream-1', env_var:'FOO_KEY', session_id:'sid-A'})",
      ctx
    );
    vm.runInContext("$('secretInput').value = 'typed-value'", ctx);
    vm.runInContext('respondSecret()', ctx);
    await flushMicrotasks();
    ctx.__test__.pendingApiResolvers[0].resolve({
      ok: true, accepted: true, stored: null, stored_as: 'FOO_KEY', pending_confirmation: true,
    });
    await flushMicrotasks();
    const toasts = ctx.__test__.toasts;
    check(
      'ok:true + unconfirmed stored does NOT show the "saved securely" toast',
      !toasts.some((m) => /saved securely/i.test(m))
    );
    check(
      'unconfirmed save shows the received/unconfirmed toast instead',
      toasts.some((m) => /confirming/i.test(m))
    );
  }

  // ── Scenario 4: a confirmed save DOES show the success toast ──────────────
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext(
      "showSecretCard({secret_id:'sec-1', stream_id:'stream-1', env_var:'FOO_KEY', session_id:'sid-A'})",
      ctx
    );
    vm.runInContext("$('secretInput').value = 'typed-value'", ctx);
    vm.runInContext('respondSecret()', ctx);
    await flushMicrotasks();
    ctx.__test__.pendingApiResolvers[0].resolve({ ok: true, accepted: true, stored: true, stored_as: 'FOO_KEY' });
    await flushMicrotasks();
    const toasts = ctx.__test__.toasts;
    check('a confirmed save shows the "saved securely" toast', toasts.some((m) => /saved securely/i.test(m)));
    const cardVisible = vm.runInContext("$('secretCard').classList.contains('visible')", ctx);
    check('a confirmed save hides the card', !cardVisible);
  }

  // ── Scenario 5: a failed/not-stored response (ok:true, stored:false) must
  //    not toast success either ──────────────────────────────────────────
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext(
      "showSecretCard({secret_id:'sec-1', stream_id:'stream-1', env_var:'FOO_KEY', session_id:'sid-A'})",
      ctx
    );
    vm.runInContext("$('secretInput').value = 'typed-value'", ctx);
    vm.runInContext('respondSecret()', ctx);
    await flushMicrotasks();
    ctx.__test__.pendingApiResolvers[0].resolve({ ok: true, accepted: true, stored: false, stored_as: 'FOO_KEY' });
    await flushMicrotasks();
    const toasts = ctx.__test__.toasts;
    check('ok:true + stored:false does NOT show the success toast', !toasts.some((m) => /saved securely/i.test(m)));
  }

  // ── Scenario 6: client-side expiry hides the card without a server round trip ──
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext(
      "showSecretCard({secret_id:'sec-1', stream_id:'stream-1', env_var:'FOO_KEY', session_id:'sid-A', expires_at: 1})",
      ctx
    );
    vm.runInContext("_applySecretPendingSnapshot('sid-A', {secret_id:'sec-1', stream_id:'stream-1', env_var:'FOO_KEY', expires_at: 1})", ctx);
    const cardVisible = vm.runInContext("$('secretCard').classList.contains('visible')", ctx);
    check('a prompt past its expires_at is hidden client-side', !cardVisible);
  }

  // Duplicate metadata must preserve both a typed draft and submit state.
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext("showSecretCard({secret_id:'same',stream_id:'run',session_id:'sid-A'}); $('secretInput').value='synthetic-draft'; showSecretCard({secret_id:'same',stream_id:'run',session_id:'sid-A'})", ctx);
    check('duplicate prompt metadata preserves typed input', vm.runInContext("$('secretInput').value==='synthetic-draft'", ctx));
  }
  // An older empty poll snapshot must not erase a newly opened prompt.
  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext("checkSecretPendingOnce('sid-A')", ctx);
    vm.runInContext("showSecretCard({secret_id:'new-after-poll',stream_id:'new-run',session_id:'sid-A'})", ctx);
    ctx.__test__.pendingApiResolvers[0].resolve({pending:null});
    await flushMicrotasks();
    check('stale empty pending response preserves newer prompt', vm.runInContext("$('secretCard').classList.contains('visible')", ctx));
  }

  {
    const ctx = buildSandbox();
    vm.runInContext(block, ctx);
    vm.runInContext("startSecretPolling('sid-A')", ctx);
    vm.runInContext("showSecretCard({secret_id:'new-after-tick',stream_id:'new-run',session_id:'sid-A'})", ctx);
    ctx.__test__.pendingApiResolvers[0].resolve({pending:null});
    await flushMicrotasks();
    check('stale background poll preserves newer prompt', vm.runInContext("$('secretCard').classList.contains('visible')", ctx));
  }

  const failed = results.filter((r) => !r.pass);
  console.log(JSON.stringify({ total: results.length, failed: failed.length, results }, null, 2));
  process.exit(failed.length ? 1 : 0);
}

run().catch((e) => {
  console.error(e && e.stack || e);
  process.exit(2);
});
