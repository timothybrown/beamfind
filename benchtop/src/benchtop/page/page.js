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

// Seven segments draw a number and nothing else.
function reading(line, draws) {
  const [, before, digits, after] = line.match(/^(set )?(-?[\d.]+)(.*)$/) || [];
  if (draws !== 'numeric') return el('span', 'digits', line);
  return digits ? el('span', '', '', el('small', '', before), el('span', 'digits', digits), el('small', '', after))
    : el('small', '', line);
}

function tile(t) {
  const win = el('div', `win ${t.look.lights} ${t.look.draws} ${t.look.color}`);
  win.style.setProperty('--fade', t.fade);
  for (const v of t.values) win.append(el('span', 'digits', v.digits), el('small', '', v.unit));
  if (t.cells.length) {
    win.append(el('div', 'cells', '', ...t.cells.map(c => el('div', 'cell', '',
      el('span', '', '', el('i', `light ${c.lamp}`), c.label),
      ...c.lines.map(line => reading(line, t.look.draws))))));
  }
  if (t.picture) win.append(image(t.picture, `The screen of ${t.name}`));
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

// One element for each address, so that a picture doesn't flicker as the tiles are made anew.
const images = new Map();
function image(address, alt) {
  if (!images.has(address)) {
    const made = el('img');
    made.src = address;
    made.alt = alt;
    if (images.size > 20) images.delete(images.keys().next().value);
    images.set(address, made);
  }
  return images.get(address);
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
  pin(rows.sheets);
  at('read').textContent = rows.read;
  at('read').value = rows.reading ? '/read?end' : '/read';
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

at('read').onclick = async () => {
  const failed = () => bar('waiting', "Beamfind didn't start reading. Try again.", []);
  const answer = await fetch(at('read').value, {method: 'POST', signal: AbortSignal.timeout(SEND_MS)}).catch(() => null);
  if (!answer?.ok) failed();
  last = null;
};

// The whiteboard. A sheet is fetched once. Its lines come as fractions of the plot.
const THUMBS = 8;
const fetched = new Map();
let sheets = []; // the newest first
let picked = null; // null: the newest
let listed = '';

const seen = {
  get id() { try { return localStorage.getItem('seen'); } catch { return null; } },
  set id(id) { try { localStorage.setItem('seen', id); } catch { /* it's only a mark */ } },
};

function sheet(id) {
  if (!fetched.has(id)) {
    const coming = fetch(`/board/${id}`).then(answer => {
      if (!answer.ok) throw new Error();
      return answer.json();
    });
    coming.catch(() => fetched.delete(id));
    fetched.set(id, coming);
  }
  return fetched.get(id);
}

// Small pictures come one after the other. A browser has only a few connections to one
// server, and the Stop needs one.
let turn = Promise.resolve();
const inTurn = job => { turn = turn.then(job).catch(() => {}); };

// `beside`: the plots of the same sheet, so that the same time stands at the same place.
function draw(canvas, plot, beside, small) {
  const box = canvas.getBoundingClientRect(), style = getComputedStyle(canvas);
  if (!box.width) return;
  const pen = canvas.getContext('2d'), dense = devicePixelRatio || 1;
  canvas.width = box.width * dense;
  canvas.height = box.height * dense;
  pen.scale(dense, dense);
  pen.font = `14px ${style.fontFamily}`;
  const widest = Math.max(0, ...beside.flatMap(one => one.y.ticks).map(t => pen.measureText(t[1]).width));
  const last = pen.measureText(plot.x.ticks.at(-1)?.[1] ?? '').width / 2 + 2;
  const [left, top, right, bottom] = small ? [2, 3, 2, 3] : [Math.max(34, widest) + 12, 26, Math.max(14, last), 44];
  const w = box.width - left - right, h = box.height - top - bottom;
  const x = part => left + part * w, y = part => top + (1 - part) * h;
  if (!small) {
    pen.fillStyle = style.getPropertyValue('--label');
    pen.strokeStyle = style.getPropertyValue('--grid');
    pen.beginPath();
    pen.textBaseline = 'middle';
    pen.textAlign = 'right';
    for (const [part, text] of plot.y.ticks) {
      if (!plot.lanes) { pen.moveTo(left, y(part)); pen.lineTo(left + w, y(part)); }
      pen.fillText(text, left - 8, y(part));
    }
    pen.textAlign = 'center';
    pen.textBaseline = 'top';
    let free = 0;
    for (const [part, text] of plot.x.ticks) {
      pen.moveTo(x(part), top);
      pen.lineTo(x(part), top + h);
      const half = pen.measureText(text).width / 2;
      if (x(part) - half < free) continue; // no room for it on a phone
      pen.fillText(text, x(part), top + h + 6);
      free = x(part) + half + 10;
    }
    pen.stroke();
    pen.textAlign = 'left';
    pen.fillText(plot.y.unit, left, 4);
    pen.textAlign = 'right';
    pen.fillText(plot.x.unit, left + w, top + h + 25);
  }
  pen.lineWidth = small ? 1 : 1.6;
  pen.lineJoin = 'round';
  plot.lines.forEach((line, n) => {
    pen.strokeStyle = pen.fillStyle = style.getPropertyValue(`--line-${plot.lanes ? 1 : n + 1}`);
    for (const run of line.runs) { // a gap stays between two runs
      pen.beginPath();
      if (run.length === 2) pen.arc(x(run[0]), y(run[1]), 1.5, 0, 7);
      for (let i = 0; i < run.length; i += 2) pen.lineTo(x(run[i]), y(run[i + 1]));
      run.length === 2 ? pen.fill() : pen.stroke();
    }
  });
}

function plotted(plot, title, beside) {
  const canvas = el('canvas');
  canvas.role = 'img';
  canvas.ariaLabel = `${title}: ${plot.lines.map(line => line.name).join(', ')}`;
  if (plot.lanes) canvas.style.minHeight = `${70 + 18 * plot.lines.length}px`;
  const names = plot.lanes ? [] : plot.lines.map((line, n) => {
    const key = el('i');
    key.style.background = `var(--line-${n + 1})`;
    return el('span', '', '', key, line.name);
  });
  const figure = el('figure', plot.lanes ? 'lanes' : '', '', el('figcaption', '', '', ...names), canvas);
  new ResizeObserver(() => draw(canvas, plot, beside)).observe(canvas);
  return figure;
}

async function show() {
  const entry = sheets.find(s => s.id === picked) || sheets[0];
  if (!entry) {
    at('sheet').replaceChildren(el('p', '', "Nothing here yet. Ask Claude to show you a recording, a scope's screen or a plot."));
    return;
  }
  for (const b of at('strip').children) b.setAttribute('aria-pressed', b.dataset.id === entry.id);
  let its;
  try {
    its = await sheet(entry.id);
  } catch {
    its = {title: entry.title, text: "This sheet couldn't be loaded. Tap it again.", source: '', notes: null, plots: null};
  }
  if (entry.id !== (sheets.find(s => s.id === picked) || sheets[0])?.id) return; // another was picked
  const body = (its.plots || []).map((plot, _, all) => plotted(plot, its.title, all));
  if (entry.picture && its.source) body.push(image(`/board/${entry.id}/image`, its.title));
  at('sheet').replaceChildren(el('h2', '', its.title), el('p', '', its.text), el('p', 'from', its.source),
    ...body, ...(its.notes || []).map(note => el('p', 'note', note)));
}

function thumb(entry, n) {
  const button = el('button', '', '', el('span', '', entry.title));
  button.dataset.id = entry.id;
  button.onclick = () => { picked = entry === sheets[0] ? null : entry.id; show(); pin(sheets); };
  if (n >= THUMBS) return button;
  if (entry.picture) {
    const small = el('img');
    small.alt = '';
    inTurn(() => { small.src = `/board/${entry.id}/image`; return small.decode(); });
    button.prepend(small);
  } else {
    const small = el('canvas');
    small.ariaHidden = 'true';
    button.prepend(small);
    inTurn(async () => {
      const [plot] = (await sheet(entry.id)).plots;
      if (plot) new ResizeObserver(() => draw(small, plot, [], true)).observe(small);
    });
  }
  return button;
}

// Takes the list of sheets. It's drawn only while the whiteboard is open.
function pin(list) {
  sheets = list;
  const here = document.body.dataset.view === 'board', newest = sheets[0]?.id;
  const text = here + JSON.stringify(sheets);
  if (here && newest && !picked) seen.id = newest;
  at('to-board').textContent = newest && newest !== seen.id ? 'Whiteboard, new' : 'Whiteboard';
  if (!here || text === listed) { if (!here) listed = ''; return; }
  listed = text;
  at('strip').replaceChildren(...sheets.map(thumb));
  show();
}

function view() {
  const name = {'#room': 'room', '#board': 'board'}[location.hash] || 'rack';
  document.body.dataset.view = name;
  picked = null;
  pin(sheets);
  for (const link of document.querySelectorAll('nav a')) {
    link.hash === `#${name}` ? link.setAttribute('aria-current', 'page') : link.removeAttribute('aria-current');
  }
}
addEventListener('hashchange', view);
view();
