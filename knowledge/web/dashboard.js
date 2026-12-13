const $ = id => document.getElementById(id);
const number = new Intl.NumberFormat('en-US');
const display = x => x == null ? '—' : typeof x === 'number' ? number.format(x) : x;
function node(tag, value) {
  const el = document.createElement(tag);
  if (value != null) el.textContent = value;
  return el;
}
function theme(value) {
  document.documentElement.dataset.theme = value;
  $('theme').textContent = value === 'dark' ? 'Light theme' : 'Dark theme';
}
theme(localStorage.theme || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
$('theme').onclick = () => theme(localStorage.theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark');
function metrics(id, values) {
  $(id).replaceChildren(...Object.entries(values).map(([label, value]) => {
    const card = node('div');
    card.append(node('small', label), node('strong', display(value)));
    return card;
  }));
}
function table(id, rows, columns, empty = 'No activity in this period.') {
  const table = node('table');
  const box = node('div');
  box.className = 'scroll';
  box.append(table);
  $(id).replaceChildren(rows.length ? box : node('p', empty));
  if (!rows.length) return;
  const header = table.createTHead().insertRow();
  const body = table.createTBody();
  function draw(key, desc) {
    body.replaceChildren();
    header.replaceChildren();
    for (const [field, label] of Object.entries(columns)) {
      const button = node('button', label + (key === field ? desc ? ' ↓' : ' ↑' : ''));
      button.onclick = () => draw(field, key !== field || !desc);
      const th = node('th');
      th.append(button);
      header.append(th);
    }
    const sorted = key ? rows.toSorted((a, b) => {
      const x = a[key], y = b[key];
      if (x == null || y == null) return Number(x == null) - Number(y == null);
      return (desc ? -1 : 1) * (typeof x === 'number' ? x - y : x.localeCompare(y));
    }) : rows;
    for (const row of sorted) {
      const tr = body.insertRow();
      for (const field of Object.keys(columns)) {
        const value = row[field];
        tr.insertCell().textContent = field === 'last_read' && value ? new Date(value * 1000).toISOString().slice(0, 16).replace('T', ' ') : display(value);
      }
    }
  }
  draw();
}
function trend(days) {
  const max = Math.max(1, ...days.flatMap(day => [day.reads, day.searches]));
  $('trend').replaceChildren(...days.map(day => {
    const col = node('div');
    col.title = day.day + ': ' + day.reads + ' reads, ' + day.searches + ' searches';
    col.append(node('small', day.reads + ' / ' + day.searches));
    for (const key of ['reads', 'searches']) {
      const bar = node('meter');
      bar.max = max;
      bar.value = day[key];
      bar.setAttribute('aria-label', day.day + ' ' + key);
      col.append(bar);
    }
    col.append(node('small', day.day.slice(5)));
    return col;
  }));
  if (!days.length) $('trend').append(node('p', 'No searches or reads yet.'));
  $('trend').scrollLeft = $('trend').scrollWidth;
}
const changes = { proposed:'Proposed', drafts:'Drafts', in_review:'In review', accepted:'Accepted', rejected:'Rejected', cancelled:'Withdrawn', superseded:'Superseded' };
function render(data) {
  const { totals:t, search:s, library:l } = data;
  $('range').textContent = (data.from || 'First event') + ' → ' + data.through + ' UTC';
  $('status').textContent = Object.keys(data.failures).length ? 'Collection failures since startup: ' + JSON.stringify(data.failures) : '';
  const project = $('project').value;
  $('project').replaceChildren(new Option('All projects', ''), ...data.projects.map(p => new Option(p, p, false, p === project)));
  metrics('overview', {Impressions:t.impressions, Reads:t.reads, 'Reading sessions':t.sessions, Characters:t.characters, Proposed:t.proposed, Accepted:t.accepted});
  trend(data.trend);
  $('filter').oninput = () => table('note-list', data.notes.filter(r => r.path.toLowerCase().includes($('filter').value.toLowerCase())), {
    path:'Path', reads:'Reads', impressions:'Impressions', tracked_impressions:'Tracked impressions', opens:'Opens', sessions:'Sessions', untracked_reads:'Without session', repeats:'Repeats', full_reads:'Full', section_reads:'Sections', lookups:'Lookups', related:'Related', characters:'Characters', response_bytes:'Response bytes', last_read:'Last read UTC', origin:'Origin', ...changes
  }, 'No matching notes.');
  $('filter').oninput();
  metrics('quality', {Searches:s.searches, Empty:s.empty, Tracked:s.tracked, 'With opens':s.opened, 'Open rate (%)':s.opened_pct, 'Mean rank':s.mean_rank, 'Searches before read':s.searches_before_read, 'Mean time (ms)':s.mean_ms, 'Semantic failures':s.unavailable});
  table('sources', data.sources, {source:'Source', impressions:'Impressions', opens:'Opens', mean_rank:'Mean opened rank'});
  metrics('health', {Indexed:l.indexed, Read:l.used, 'Never read':l.never_read, 'Review candidates':l.review, Noise:l.noise, 'Reused memories':l.reused_memory});
  const flags = {review:'Review', noise:'Noise', never_read:'Never read'};
  table('candidates', data.notes.filter(r => r.active).map(r => ({...r, flag:Object.keys(flags).filter(k => r[k]).map(k => flags[k]).join(', ')})).filter(r => r.flag), {path:'Path', flag:'Signal', reads:'Reads', impressions:'Impressions'}, 'No candidates.');
  table('clients', data.agents.map(r => ({...r, client:r.client || 'Unknown'})), {client:'Client',version:'Version',device:'Device',model:'Model',searches:'Searches',reads:'Reads',untracked_reads:'Without session',conversations:'Sessions',reads_per_session:'Reads / session',chars_per_session:'Chars / session',characters:'Characters', ...changes});
  $('results').hidden = false;
}
let controller;
async function refresh(event) {
  event?.preventDefault();
  controller?.abort();
  controller = new AbortController();
  $('status').textContent = 'Loading…';
  try {
    const response = await fetch('/api/usage?' + new URLSearchParams(new FormData($('filters'))), {signal:controller.signal});
    const data = await response.json();
    if (!response.ok) throw new Error(data.error);
    render(data);
  } catch (error) {
    if (error.name === 'AbortError') return;
    $('results').hidden = true;
    $('status').textContent = error.message || 'Analytics unavailable.';
  }
}
$('filters').onsubmit = refresh;
for (const select of document.querySelectorAll('select')) select.onchange = refresh;
refresh();
