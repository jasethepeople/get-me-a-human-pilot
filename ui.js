'use strict';
const $ = id => document.getElementById(id);
const names = {
  dialing:'Dialing the business', disclosing:'Disclosing the automated assistant', navigating:'Working through the menu',
  requesting:'Requesting a representative', holding:'Waiting on hold', challenge_playing:'Checking for a live representative',
  challenge_wait:'Waiting for a reply', stopping_media:'Turning off audio processing', announcing:'Announcing the handoff',
  calling_back:'Ringing your callback number', accept_callback:'Waiting for you to press 1', bridging:'Connecting the two calls',
  in_call:'Bridged — audio processing is off', connected:'Bridge completed (representative not verified by the app)',
  auth_handoff:'Handed off for authentication', no_connection:'No connection', cancelled:'Stopped', timed_out:'Timed out',
  failed:'Pilot could not complete the call', interrupted:'Pilot interrupted'
};
const done = new Set(['connected','auth_handoff','no_connection','cancelled','timed_out','failed','interrupted']);
let token = '', info, current, timer, busy = false, restoring = false;
const error = message => { $('error').textContent = message || ''; $('error').hidden = !message; };
async function api(path, body) {
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const res = await fetch(`/api/${path}`, {headers, cache:'no-store', method: body === undefined ? 'GET' : 'POST',
    body: body === undefined ? undefined : JSON.stringify(body)});
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const e = new Error(data.error || `Request failed (${res.status}).`);
    e.code = res.status;
    throw e;
  }
  return data;
}
function controls() {
  const active = Boolean(info?.active);
  $('cancel').hidden = !active;
  $('start').disabled = busy || active || (info?.mode === 'live' && !$('approve').checked);
}
function outcome(r) {
  if (r.human_confirmed === 1) return 'Human confirmed by operator';
  if (r.human_confirmed === 0) return 'Not a human — operator marked';
  return names[r.state] || r.state;
}
function show(r) {
  $('status').hidden = false;
  $('stage').textContent = outcome(r);
  $('elapsed').textContent = `${r.seconds} s`;
  $('reason').textContent = r.reason;
  $('confirm').hidden = r.state !== 'connected' || r.human_confirmed !== null;
}
async function refresh() {
  info = await api('info');
  $('login').hidden = true;
  $('panel').hidden = false;
  $('log').hidden = false;
  $('mode').textContent = info.mode === 'live' ? 'PRIVATE PILOT' : 'SIMULATION';
  $('company').textContent = `${info.company} · ${info.department}`;
  const live = info.mode === 'live';
  $('hint').textContent = live ? `Number checked ${info.checked}. This places a real call and rings the configured callback phone.` : 'Try the call flow. Nothing is dialed and no phone number is needed.';
  $('scenarioLabel').hidden = live;
  $('consent').hidden = !live;
  $('start').textContent = live ? 'Get me a human' : 'Start demo';
  $('empty').hidden = Boolean(info.runs.length);
  $('runs').replaceChildren(...info.runs.map(r => {
    const li = document.createElement('li');
    const title = document.createElement('strong');
    title.textContent = outcome(r);
    const detail = document.createElement('span');
    detail.textContent = `${new Date(r.started * 1000).toLocaleString()} · ${r.seconds}s${r.handoff_seconds === null ? '' : ` · bridge after ${r.handoff_seconds}s`}`;
    li.append(title, detail);
    return li;
  }));
  if (info.active) {
    current = info.active;
    clearTimeout(timer);
    timer = setTimeout(poll, 0);
  } else if (!current && info.runs.length) {
    current = info.runs[0].id;
    show(info.runs[0]);
  }
  controls();
}
async function poll() {
  const id = current;
  try {
    const r = await api(`calls/${id}`);
    if (current !== id) return;
    show(r);
    if (done.has(r.state)) {
      await refresh();
      return;
    }
  } catch (e) {
    error(e.message);
  }
  clearTimeout(timer);
  if (current === id) timer = setTimeout(poll, 850);
}
async function open() {
  if (restoring) return;
  restoring = true;
  try { await refresh(); error(''); }
  catch(e) { $('login').hidden = e.code !== 401; error(e.code === 401 && !token ? '' : e.message); }
  finally { restoring = false; }
}
$('unlock').onclick = () => { token = $('token').value.trim(); $('token').value = ''; open(); };
$('token').onkeydown = e => { if (e.key === 'Enter') $('unlock').click(); };
$('approve').onchange = controls;
$('start').onclick = async () => {
  if (busy || info?.active) return;
  busy = true; controls(); error('');
  try {
    const res = await api('calls', info.mode === 'live' ? {confirm:$('approve').checked} : {scenario:$('scenario').value});
    $('approve').checked = false;
    current = res.id;
    info.active = res.id;
    clearTimeout(timer);
    timer = setTimeout(poll,0);
  } catch(e) { error(e.message); }
  finally { busy = false; controls(); }
};
$('cancel').onclick = async () => {
  try { await api(`calls/${info.active}/cancel`, {}); }
  catch(e) { error(e.message); }
};
async function confirm(human_confirmed) {
  try { await api(`calls/${current}/confirm`, {human_confirmed}); await poll(); }
  catch(e) { error(e.message); }
}
$('yes').onclick = () => confirm(true);
$('no').onclick = () => confirm(false);
open();
