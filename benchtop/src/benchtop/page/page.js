// Paints what the server sends. Every word comes from there (words.py), and all of it goes
// in as text, never as HTML.
'use strict';
const at = id => document.getElementById(id);
const LOST_MS = 5000; // a door that hangs still gives an event every 3 s
const AGAIN_MS = 10000;
const SEND_MS = 4000;
const WARN_MS = 60000;
const open = new Set(); // the tiles that are open
let heard = performance.now();
let opened = heard; // when we last began to listen
let last = null; // the last event's text
let clock = ''; // when it came
let unsent = ''; // why the last Stop didn't get through

const time = () => new Date().toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', hourCycle: 'h23'});

function el(tag, name, text, ...children) {
  const made = document.createElement(tag);
  if (name) made.className = name;
  if (text) made.textContent = text;
  made.append(...children);
  return made;
}

function tile(t) {
  const win = el('div', `win ${t.look.kind} ${t.look.color}`);
  win.style.setProperty('--fade', t.fade);
  for (const v of t.values) win.append(el('span', 'digits', v.digits), el('small', '', v.unit));
  if (t.cells.length) {
    win.append(el('div', 'cells', '', ...t.cells.map(c => el('div', 'cell', '',
      el('span', '', '', el('i', `light ${c.lamp}`), c.label),
      ...c.lines.map(line => el('span', 'digits', line))))));
  }
  if (t.note) win.append(el('small', '', t.note));
  const unit = el('button', `unit${t.away ? ' away' : ''}`, '',
    el('div', 'top', '', el('b', '', t.name), el('span', '', t.model), el('span', '', t.age)),
    win, ...t.more.map(line => el('p', 'more', line)));
  unit.setAttribute('aria-expanded', open.has(t.name));
  unit.dataset.name = t.name;
  unit.onclick = () => {
    open.has(t.name) ? open.delete(t.name) : open.add(t.name);
    unit.setAttribute('aria-expanded', open.has(t.name));
  };
  return unit;
}

function bar(mood, headline, said) {
  at('bar').className = mood;
  at('bar').replaceChildren(el('b', '', headline), ...said.map(line => el('span', '', line)));
}

function room(mood, r) {
  at('far').className = mood;
  at('far').replaceChildren(el('h2', '', r.headline),
    el('div', 'big', '', ...r.numbers.map(n =>
      el('div', '', '', el('span', '', n.label), el('strong', '', n.digits), ` ${n.unit}`))),
    el('p', '', r.rest));
}

function paint(rows) {
  const focused = document.activeElement?.dataset?.name;
  if (unsent) bar('waiting', unsent, [rows.bar.headline, ...rows.bar.said]);
  else bar(rows.bar.mood, rows.bar.headline, rows.bar.said);
  room(rows.bar.mood, rows.room);
  document.body.classList.toggle('stale', rows.bar.mood === 'lost');
  at('units').replaceChildren(...rows.tiles.map(tile));
  for (const unit of at('units').children) if (unit.dataset.name === focused) unit.focus();
}

function lost() {
  const since = clock ? `No news since ${clock}.` : 'No news yet.';
  document.body.classList.add('stale');
  const rest = 'Nothing here is known. Stop at the panels.';
  if (unsent) bar('waiting', unsent, [since, rest]);
  else bar('lost', since, [rest]);
  room('lost', {headline: 'Unknown', numbers: [], rest: since});
}

const events = () => {
  opened = performance.now();
  const source = new EventSource('/events');
  source.onmessage = event => {
    heard = performance.now();
    clock = time();
    if (event.data !== last) paint(JSON.parse(last = event.data));
  };
  return source;
};
let source = events();
setInterval(() => {
  if (performance.now() - heard < LOST_MS) return;
  if (last !== null || clock) lost();
  last = null;
  // A dead connection can stay open for minutes, so it's made anew.
  if (performance.now() - Math.max(heard, opened) < AGAIN_MS) return;
  source.close();
  source = events();
}, 500);
// A phone that slept may still show what was there before.
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  lost();
  last = null;
  source.close();
  source = events();
});

// keepalive: it still goes out if the page is closed or loaded again right after the tap.
at('stop').onclick = async () => {
  unsent = 'Sending the Stop.';
  bar('waiting', unsent, []);
  const giveUp = new AbortController();
  setTimeout(() => giveUp.abort(), SEND_MS);
  try {
    const answer = await fetch('/stop', {method: 'POST', keepalive: true, signal: giveUp.signal});
    if (!answer.ok) throw new Error(await answer.text());
    unsent = '';
  } catch (error) {
    const warning = `The Stop at ${time()} may not have got through. Stop at the panels. ${error.message}`;
    unsent = warning;
    bar('waiting', unsent, []);
    setTimeout(() => { if (unsent === warning) unsent = ''; last = null; }, WARN_MS);
  }
  last = null;
};

function view() {
  const name = location.hash === '#room' ? 'room' : 'rack';
  document.body.dataset.view = name;
  for (const link of document.querySelectorAll('nav a')) {
    link.hash === `#${name}` ? link.setAttribute('aria-current', 'page') : link.removeAttribute('aria-current');
  }
}
addEventListener('hashchange', view);
view();
