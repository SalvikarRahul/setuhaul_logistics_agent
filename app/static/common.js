// Shared helpers for index.html, driver.html and ops.html.
// Session lives in httpOnly cookies; these helpers never touch tokens.
(function () {
  const SH = {};

  SH.$ = (id) => document.getElementById(id);

  // Safe DOM builder: strings always go in as text, never as HTML.
  SH.el = function el(tag, attrs, ...kids) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v == null || v === false) continue;
      if (k === 'class') n.className = v;
      else if (k.startsWith('on')) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v === true ? '' : v);
    }
    for (const kid of kids.flat()) {
      if (kid == null || kid === false) continue;
      n.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return n;
  };

  SH.toast = function (text, isErr) {
    let wrap = document.querySelector('.toast-wrap');
    if (!wrap) { wrap = SH.el('div', { class: 'toast-wrap', role: 'status', 'aria-live': 'polite' }); document.body.append(wrap); }
    const t = SH.el('div', { class: 'toast' + (isErr ? ' err' : '') }, text);
    wrap.append(t);
    setTimeout(() => t.remove(), 4000);
  };

  // GET /auth/session always answers 200 and refreshes an expired token server-side.
  SH.session = async function () {
    try {
      const r = await fetch('/auth/session', { credentials: 'same-origin' });
      return r.ok ? await r.json() : { authenticated: false };
    } catch (_) {
      return { authenticated: false, error: 'Cannot reach the server. Is it running?' };
    }
  };

  SH.homeFor = (role) => (role === 'coordinator' ? '/ops.html' : '/driver.html');

  SH.goToSignIn = function (role, reason) {
    const q = new URLSearchParams();
    if (role) q.set('role', role);
    if (reason) q.set('reason', reason);
    window.location.replace('/' + (q.toString() ? '?' + q : ''));
  };

  SH.errorDetail = async function (res) {
    const body = await res.json().catch(() => ({}));
    if (typeof body.detail === 'string') return body.detail;
    if (res.status === 429) return 'Too many requests. Please wait a moment and try again.';
    if (res.status === 422) return 'That message is too long.';
    return `Request failed (${res.status}).`;
  };

  // fetch wrapper: on 401, refresh once via /auth/session, else send the user to sign-in.
  SH.api = async function (path, options = {}, role) {
    const opts = { credentials: 'same-origin', ...options };
    let res = await fetch(path, opts);
    if (res.status === 401) {
      const s = await SH.session();
      if (s.authenticated) res = await fetch(path, opts);
    }
    if (res.status === 401) {
      SH.goToSignIn(role, 'expired');
      throw new Error('unauthenticated');
    }
    return res;
  };

  SH.postJson = (path, body, role) =>
    SH.api(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}) }, role);

  SH.signOut = async function (role) {
    try { await fetch('/auth/logout', { method: 'POST', credentials: 'same-origin' }); } catch (_) {}
    SH.goToSignIn(role, 'signed-out');
  };

  SH.initials = (name) => (name || '?').split(/\s+/).filter(Boolean).slice(0, 2).map(w => w[0]).join('').toUpperCase();

  SH.hhmm = (ts) => (ts ? ts.slice(11, 16) : '—');

  // Truck mark used in the top bar.
  SH.brandMark = function () {
    const span = document.createElement('span');
    span.className = 'brand-mark';
    span.setAttribute('aria-hidden', 'true');
    span.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 7h11v9H3z"/><path d="M14 10h4l3 3v3h-7"/><circle cx="7" cy="17.5" r="1.8"/><circle cx="17" cy="17.5" r="1.8"/></svg>';
    return span;
  };

  window.SH = SH;
})();
