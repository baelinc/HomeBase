(() => {
'use strict';

const $ = (sel, el = document) => el.querySelector(sel);

/* Build DOM safely: text always goes in as text, never as HTML. */
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === false || v == null) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style') el.setAttribute('style', v);
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

const ICONS = {
  apps: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" aria-hidden="true"><rect x="3.5" y="3.5" width="7" height="7" rx="2"/><rect x="13.5" y="3.5" width="7" height="7" rx="2"/><rect x="3.5" y="13.5" width="7" height="7" rx="2"/><rect x="13.5" y="13.5" width="7" height="7" rx="2"/></svg>',
  modules: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="2.5" y="7" width="19" height="10" rx="5"/><circle cx="16.5" cy="12" r="2.6" fill="currentColor" stroke="none"/></svg>',
  add: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 8v8M8 12h8"/></svg>',
};

const state = {
  me: null, apps: [], modules: [], errors: {}, catalog: [],
  busy: new Map(),          // module id -> label while a switch is moving
  view: 'apps', sheetId: null,
};

/* ---- network ----------------------------------------------------------- */
async function api(path, { method = 'GET', body, zip = false, text = false } = {}) {
  let res;
  try {
    res = await fetch(path, {
      method, body, credentials: 'same-origin',
      headers: { 'X-Requested-With': 'homebase', ...(zip ? { 'Content-Type': 'application/zip' } : {}) },
    });
  } catch {
    throw new Error('Can’t reach HomeBase. Check your connection, or reload to sign in again.');
  }
  if (!res.ok) {
    const d = await res.json().catch(() => ({}));
    const msg = typeof d.detail === 'string' && d.detail ? d.detail : `Something went wrong (${res.status}).`;
    throw new Error(msg.charAt(0).toUpperCase() + msg.slice(1) + (/[.!?]$/.test(msg) ? '' : '.'));
  }
  return text ? res.text() : res.json();
}

/* ---- small helpers ------------------------------------------------------ */
const HUES = [150, 205, 35, 335, 265, 95, 15];
const hue = id => HUES[[...id].reduce((a, c) => (Math.imul(a, 31) + c.charCodeAt(0)) >>> 0, 7) % HUES.length];
const initial = name => (name || '?').trim().charAt(0).toUpperCase();
const list = arr => new Intl.ListFormat('en', { style: 'long', type: 'conjunction' }).format(arr);
const rolesText = roles => { const t = list(roles.map(r => r + 's')); return t.charAt(0).toUpperCase() + t.slice(1); };
const size = n => n < 1024 ? `${n} B` : n < 1048576 ? `${(n / 1024).toFixed(0)} KB` : `${(n / 1048576).toFixed(1)} MB`;
const monogram = (id, name, cls = 'mono') => h('span', { class: cls, style: `--h:${hue(id)}`, 'aria-hidden': 'true' }, initial(name));

const STATE_TEXT = { running: 'On', starting: 'Starting…', problem: 'Needs attention', off: 'Off' };

function toast(message, kind = '') {
  const box = $('#toasts');
  if (box.showPopover && !box.matches(':popover-open')) box.showPopover();
  const el = h('div', { class: 'toast ' + kind }, message);
  box.append(el);
  setTimeout(() => { el.remove(); if (!box.children.length && box.hidePopover) { try { box.hidePopover(); } catch {} } }, kind === 'error' ? 7000 : 3500);
}

/* ---- views -------------------------------------------------------------- */
function renderTabs() {
  const tabs = $('#tabs');
  tabs.replaceChildren();
  if (!state.me.isAdmin) return;
  for (const [id, label] of [['apps', 'Apps'], ['modules', 'Modules'], ['add', 'Add']]) {
    const a = h('a', { href: '#' + id, 'aria-current': state.view === id ? 'page' : false });
    a.innerHTML = ICONS[id === 'add' ? 'add' : id];
    a.append(h('span', {}, label));
    tabs.append(h('li', {}, a));
  }
}

function renderApps() {
  const box = $('#apps');
  box.replaceChildren();
  box.setAttribute('aria-busy', 'false');
  if (!state.apps.length) {
    box.append(h('div', { class: 'empty' },
      h('h2', {}, 'No apps yet'),
      h('p', {}, state.me.isAdmin
        ? 'Turn on a module and it will show up here for everyone who can use it.'
        : 'Ask an admin to turn on an app for you.'),
      state.me.isAdmin && h('a', { class: 'btn', href: '#modules' }, 'Go to modules')));
    return;
  }
  for (const app of state.apps) {
    box.append(h('a', { class: 'tile', href: app.url, target: '_blank', rel: 'noopener', style: `--h:${hue(app.id)}` },
      h('span', { class: 'mono', 'aria-hidden': 'true' }, initial(app.name)),
      h('span', { class: 'name' }, app.name),
      h('span', { class: 'desc' }, app.description || ''),
      (app.health === 'starting' || app.health === 'problem') &&
        h('span', { class: 'state ' + app.health }, STATE_TEXT[app.health])));
  }
}

function renderAccount() {
  const ul = $('#account-links');
  ul.replaceChildren();
  const link = (href, title, hint) => h('li', {}, h('a', { href, target: '_blank', rel: 'noopener' },
    h('span', {}, title), h('small', {}, hint)));
  ul.append(link(state.me.accountUrl, 'Your account', 'Password and sign-in'));
  if (state.me.isAdmin) ul.append(link(state.me.usersUrl, 'People and groups', 'Add or remove household members'));
}

function stateLabel(m) {
  return state.busy.get(m.id) || STATE_TEXT[m.health] || 'Off';
}

function renderPanel() {
  const panel = $('#panel');
  panel.setAttribute('aria-busy', 'false');
  panel.replaceChildren();
  const on = state.modules.filter(m => m.active).length;
  $('#modules-summary').textContent = state.modules.length
    ? `${on} on` + (state.modules.length > on ? ` and ${state.modules.length - on} off` : '')
    : '';
  if (!state.modules.length) {
    panel.append(h('li', { class: 'empty', style: 'display:block;border:0;border-radius:0' },
      h('h2', {}, 'No modules installed'),
      h('p', {}, 'Pick one from the catalog to get started.'),
      h('a', { class: 'btn', href: '#add' }, 'Add a module')));
  }
  for (const m of state.modules) {
    const busy = state.busy.has(m.id);
    const sw = h('button', {
      class: 'switch', role: 'switch', type: 'button',
      'aria-checked': String(m.active), 'aria-busy': busy ? 'true' : false,
      'aria-label': m.active ? `Turn off ${m.name}` : `Turn on ${m.name}`,
      disabled: busy, onclick: () => toggle(m),
    }, h('span', { class: 'knob' }));
    panel.append(h('li', {},
      h('button', { class: 'row-main', type: 'button', onclick: () => openSheet(m.id) },
        monogram(m.id, m.name),
        h('span', { class: 'row-text' },
          h('span', { class: 'row-name' }, m.name),
          h('span', { class: 'state ' + (busy ? 'starting' : m.health) }, stateLabel(m)))),
      sw));
  }
  const errs = $('#module-errors');
  errs.replaceChildren(...Object.entries(state.errors).map(([id, e]) =>
    h('li', {}, `${id} can’t be used: ${e}`)));
}

function renderCatalog() {
  const ul = $('#catalog');
  ul.replaceChildren();
  if (!state.catalog.length) {
    ul.append(h('li', {}, h('span', { class: 'grow desc' }, 'The catalog is empty.')));
    return;
  }
  for (const c of state.catalog) {
    const btn = h('button', { class: 'btn' + (c.installed ? ' quiet' : ''), type: 'button', disabled: c.installed,
      'aria-label': c.installed ? `${c.name} is installed` : `Install ${c.name}`,
      onclick: () => install(c, btn) }, c.installed ? 'Installed' : 'Install');
    ul.append(h('li', { style: `--h:${hue(c.id)}` },
      monogram(c.id, c.name),
      h('div', { class: 'grow' }, h('div', { class: 'row-name' }, c.name), h('div', { class: 'desc' }, c.description)),
      btn));
  }
}

/* ---- actions -------------------------------------------------------------- */
async function toggle(m) {
  if (state.busy.has(m.id)) return;
  const turningOn = !m.active;
  state.busy.set(m.id, turningOn ? 'Turning on…' : 'Turning off…');
  renderPanel();
  try {
    await api(`/api/modules/${m.id}/${turningOn ? 'activate' : 'deactivate'}`, { method: 'POST' });
    toast(`${m.name} is ${turningOn ? 'on' : 'off'}.`);
  } catch (e) {
    toast(`Couldn’t turn ${turningOn ? 'on' : 'off'} ${m.name}. ${e.message}`, 'error');
  } finally {
    state.busy.delete(m.id);
    await refreshModules();
    if (state.sheetId === m.id) openSheet(m.id, true);
  }
}

async function install(c, btn) {
  btn.disabled = true;
  try {
    await api(`/api/catalog/${c.id}/install`, { method: 'POST' });
    toast(`Installed ${c.name}. Turn it on in Modules.`);
  } catch (e) {
    toast(`Couldn’t install ${c.name}. ${e.message}`, 'error');
  }
  await Promise.all([refreshCatalog(), refreshModules()]);
}

async function uploadZip(file) {
  if (!file) return;
  try {
    const r = await api('/api/modules/upload', { method: 'POST', body: file, zip: true });
    toast(`Installed ${r.name}. Turn it on in Modules.`);
  } catch (e) {
    toast(`Couldn’t install that file. ${e.message}`, 'error');
  }
  $('#zip').value = '';
  await Promise.all([refreshCatalog(), refreshModules()]);
}

/* ---- detail sheet ---------------------------------------------------------- */
const sheet = $('#sheet');

async function openSheet(id, keepOpen = false) {
  state.sheetId = id;
  let d;
  try { d = await api(`/api/modules/${id}`); }
  catch (e) { toast(e.message, 'error'); return; }
  const body = $('#sheet-body');
  const prevLogs = $('pre.logs', body)?.textContent;
  body.replaceChildren(...sheetContent(d, prevLogs));
  if (!keepOpen && !sheet.open) sheet.showModal();
  else if (!sheet.open) sheet.showModal();
}

function actionButton(label, doneText, path, d) {
  const b = h('button', { class: 'btn quiet', type: 'button' }, label);
  b.addEventListener('click', async () => {
    b.disabled = true;
    const original = b.textContent;
    b.textContent = label.replace(/ now$/, '') + '…';
    try {
      const r = await api(path, { method: 'POST' });
      toast(typeof doneText === 'function' ? doneText(r) : doneText);
    } catch (e) {
      toast(`Couldn’t ${label.toLowerCase()}. ${e.message}`, 'error');
    }
    b.textContent = original;
    b.disabled = false;
    await refreshModules();
    if (state.sheetId === d.id) openSheet(d.id, true);
  });
  return b;
}

function sheetContent(d, prevLogs) {
  const close = h('button', { class: 'btn quiet sheet-close', type: 'button', onclick: () => sheet.close() }, 'Close');
  const head = h('div', { class: 'sheet-head', style: `--h:${hue(d.id)}` },
    monogram(d.id, d.name),
    h('div', { class: 'grow' }, h('h2', { id: 'sheet-title' }, d.name),
      h('span', { class: 'state ' + d.health }, STATE_TEXT[d.health])),
    close);

  const out = [head];
  if (d.description) out.push(h('p', { class: 'lede', style: 'margin:0' }, d.description));

  if (d.active) {
    out.push(h('a', { class: 'btn', href: d.url, target: '_blank', rel: 'noopener' }, `Open ${d.name}`));
    out.push(h('div', { class: 'sec' }, h('h3', {}, 'Maintenance'),
      h('div', { class: 'grid3' },
        actionButton('Restart', `Restarted ${d.name}.`, `/api/modules/${d.id}/restart`, d),
        actionButton('Update', `Updated ${d.name}.`, `/api/modules/${d.id}/update`, d),
        actionButton('Back up now', r => `Backed up ${d.name} (${size(r.bytes)}).`, `/api/modules/${d.id}/backup`, d))));
    out.push(h('div', { class: 'sec' }, h('h3', {}, 'Running parts'),
      d.containers.length
        ? h('ul', { class: 'kv' }, d.containers.map(c => h('li', {}, h('span', {}, c.name), h('span', {}, c.health || c.state))))
        : h('p', {}, 'Nothing is running. Try Restart.')));
    out.push(logsSection(d, prevLogs));
    out.push(h('div', { class: 'sec' }, h('h3', {}, 'Backups'),
      d.backups.length
        ? h('ul', { class: 'kv' }, d.backups.slice(0, 5).map(b => h('li', {},
            h('span', {}, new Date(b.mtime * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })),
            h('span', {}, size(b.bytes)))))
        : h('p', {}, 'No backups yet.'),
      d.backups.length > 0 && h('p', { style: 'margin-top:.5rem' }, 'Files are in the backups folder on your server.')));
  } else {
    out.push(h('p', {}, `${d.name} is off. Its data is kept. Turn it on from the Modules list.`));
  }

  out.push(h('div', { class: 'sec' }, h('h3', {}, 'Who can open it'),
    h('p', {}, d.access.length ? rolesText(d.access) : 'Nobody yet.')));
  out.push(h('div', { class: 'sec danger-zone' },
    h('button', { class: 'btn quiet', type: 'button', style: 'color:var(--fault);border-color:var(--fault)', onclick: () => removeModule(d) }, `Remove ${d.name}`)));
  return out;
}

function logsSection(d, prevLogs) {
  const wrap = h('div', { class: 'sec' }, h('h3', {}, 'Logs'));
  const holder = h('div', {});
  const load = async btn => {
    btn.disabled = true;
    try {
      const t = await api(`/api/modules/${d.id}/logs?tail=200`, { text: true });
      holder.replaceChildren(h('pre', { class: 'logs', tabindex: '0', 'aria-label': `${d.name} logs` }, t.trim() || 'No log lines yet.'));
      btn.textContent = 'Refresh logs';
      const pre = $('pre', holder); pre.scrollTop = pre.scrollHeight;
    } catch (e) { toast(`Couldn’t load logs. ${e.message}`, 'error'); }
    btn.disabled = false;
  };
  const btn = h('button', { class: 'linkish', type: 'button' }, prevLogs ? 'Refresh logs' : 'Show logs');
  btn.addEventListener('click', () => load(btn));
  wrap.append(btn, holder);
  return wrap;
}

function confirmDialog({ title, text, ok, check }) {
  const dlg = $('#confirm');
  $('#confirm-title').textContent = title;
  $('#confirm-text').textContent = text;
  $('#confirm-ok').textContent = ok;
  const wrap = $('#confirm-check-wrap');
  wrap.hidden = !check;
  $('#confirm-check').checked = false;
  $('#confirm-check-label').textContent = check || '';
  return new Promise(resolve => {
    dlg.addEventListener('close', () => resolve({ ok: dlg.returnValue === 'ok', checked: $('#confirm-check').checked }), { once: true });
    dlg.returnValue = 'cancel';
    dlg.showModal();
  });
}

async function removeModule(d) {
  const r = await confirmDialog({
    title: `Remove ${d.name}?`,
    text: d.active ? `${d.name} will be turned off and taken out of HomeBase.` : `${d.name} will be taken out of HomeBase.`,
    ok: 'Remove',
    check: 'Also delete its data and sign-in setup. This can’t be undone.',
  });
  if (!r.ok) return;
  try {
    await api(`/api/modules/${d.id}?delete_data=${r.checked}`, { method: 'DELETE' });
    toast(`Removed ${d.name}.`);
    sheet.close();
  } catch (e) { toast(`Couldn’t remove ${d.name}. ${e.message}`, 'error'); }
  await Promise.all([refreshCatalog(), refreshModules()]);
}

sheet.addEventListener('close', () => { state.sheetId = null; });
sheet.addEventListener('click', e => { if (e.target === sheet) sheet.close(); });

/* ---- data + routing --------------------------------------------------------- */
async function refreshApps() {
  try { state.apps = (await api('/api/apps')).apps; renderApps(); } catch (e) { if (!state.apps.length) toast(e.message, 'error'); }
}
async function refreshModules() {
  try {
    const d = await api('/api/modules');
    state.modules = d.modules; state.errors = d.errors;
    if (state.view === 'modules') renderPanel();
  } catch (e) { toast(e.message, 'error'); }
}
async function refreshCatalog() {
  try { state.catalog = (await api('/api/catalog')).catalog; if (state.view === 'add') renderCatalog(); }
  catch (e) { toast(e.message, 'error'); }
}

function route() {
  const wanted = location.hash.slice(1);
  const allowed = state.me.isAdmin ? ['apps', 'modules', 'add'] : ['apps'];
  state.view = allowed.includes(wanted) ? wanted : 'apps';
  for (const v of ['apps', 'modules', 'add']) $('#view-' + v).hidden = v !== state.view;
  renderTabs();
  document.title = ({ apps: 'Apps', modules: 'Modules', add: 'Add modules' })[state.view] + ' – HomeBase';
  if (state.view === 'apps') refreshApps();
  if (state.view === 'modules') { renderPanel(); refreshModules(); }
  if (state.view === 'add') { renderCatalog(); refreshCatalog(); }
}

function tick() {
  if (document.hidden || sheet.open || $('#confirm').open) return;
  if (state.view === 'modules' && !state.busy.size) refreshModules();
  if (state.view === 'apps') refreshApps();
}

async function start() {
  try {
    state.me = await api('/api/me');
  } catch (e) {
    $('#main').replaceChildren(h('div', { class: 'empty', style: 'margin-top:3rem' },
      h('h2', {}, 'Can’t open HomeBase'), h('p', {}, e.message),
      h('button', { class: 'btn', type: 'button', onclick: () => location.reload() }, 'Reload')));
    return;
  }
  document.body.classList.toggle('single', !state.me.isAdmin);
  const first = (state.me.name || '?').trim();
  $('#avatar').textContent = initial(first);
  $('#avatar').style.setProperty('--h', hue(first));
  $('#avatar').setAttribute('aria-label', `Signed in as ${first}`);
  $('#who').replaceChildren(h('span', { class: 'avatar', style: `--h:${hue(first)}`, 'aria-hidden': 'true' }, initial(first)), h('span', {}, first));
  renderAccount();
  $('#zip').addEventListener('change', e => uploadZip(e.target.files[0]));
  window.addEventListener('hashchange', route);
  document.addEventListener('visibilitychange', tick);
  setInterval(tick, 8000);
  route();
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
}

start();
})();
