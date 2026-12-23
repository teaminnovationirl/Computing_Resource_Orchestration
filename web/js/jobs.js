// The job log for faculty and administrators (C-3; D-320, D-324 to D-329): every job, newest first, 50 a page, read
// when the page opens and never by itself (D-327). The address holds the filters: it fills the form and becomes the
// request, so Back, a reload and a kept link give the same list (in a tab that is logged in: the login page opens the
// role's own page, D-294). A filter that cannot be read is said beside its field and nothing is asked, since a dropped
// one would give a wider list; the server refuses the rest by name. From and To are whole days of the browser's zone. The export has the filters of the list shown, whatever the form says since.
import { api, download, runtime } from './api.js';
import { append, attr, el, setText } from './dom.js';
import { STAFF, startPage } from './page.js';
import { drawRows, gauge, jobCell, table } from './table.js';
import { KINDS, LANGUAGES, clock, moment, named, number, shown, timedOut, verdictOf } from './words.js';

const JOBS_PAGE = 50;  // the server's page of GET /api/jobs (api.py's JOBS_PAGE)
const PATH = '/jobs.html';
const STATES = ['queued', 'running', 'completed', 'failed', 'cancelled'];
const FIELDS = [['user_id', 'Student ID'], ['language', 'Language'], ['problem_id', 'Problem number'],
  ['state', 'State'], ['from', 'From'], ['to', 'To']];
const SHOWN_AS = { since: 'from', until: 'to' };  // the server's name of a filter: the form's
const DATE = /^(\d{4})-(\d{2})-(\d{2})$/;
const HEADS = [['Job', 'num'], ['Student'], ['Kind'], ['Language'], ['Problem'], ['State'], ['Submitted'], ['Started'],
  ['Ended'], ['CPU (millicores)', 'num'], ['GPU memory (MiB)', 'num'], ['Memory']];

// The start of a day of the browser's zone, plus days, as the server's time; null for what is no day.
function dayStart(text, plus = 0) {
  const parts = DATE.exec(text);
  if (parts === null) return null;
  const [year, month, day] = parts.slice(1).map(Number);
  const at = new Date(2000, 0, 1);
  at.setFullYear(year, month - 1, day);
  if (at.getMonth() !== month - 1 || at.getDate() !== day) return null;  // 31 February
  at.setDate(day + plus);
  return at.toISOString();
}

function pathOf(asked, before = null) {
  const query = new URLSearchParams(Object.entries(asked).filter(([, value]) => value !== ''));
  if (before !== null) query.set('before', String(before));
  return query.size === 0 ? PATH : `${PATH}?${query}`;
}

// The server's filters for the form's, without the page: [name, value] pairs.
function filtersOf(asked) {
  const { from = '', to = '', ...rest } = asked;
  const times = [['since', from === '' ? '' : dayStart(from)], ['until', to === '' ? '' : dayStart(to, 1)]];
  return [...Object.entries(rest), ...times].filter(([, value]) => value !== '');
}

// What is wrong with the dates, before anything is asked: [field, words], or null.
function wrongDates({ from = '', to = '' }) {
  for (const [name, value] of [['from', from], ['to', to]]) {
    if (value !== '' && dayStart(value) === null) return [name, 'is not a whole date'];
  }
  return from !== '' && to !== '' && to < from ? ['to', 'is before From'] : null;
}

export async function start() {
  const page = await startPage('jobs', STAFF);
  if (page === null) return null;
  const { main, status } = page;
  const query = new URLSearchParams(location.search);
  const names = FIELDS.map(([name]) => name);
  const given = [...query.keys()];
  const unknown = given.find((name) => name !== 'before' && !names.includes(name));
  const twice = given.find((name, at) => given.indexOf(name) !== at);
  const asked = Object.fromEntries(names.filter((name) => query.has(name)).map((name) => [name, query.get(name)]));
  const before = query.get('before');

  const choices = (table) => [el('option', { value: '' }, 'Any'),
    ...Object.entries(table).map(([value, label]) => el('option', { value }, label))];
  const text = { type: 'text', autocomplete: 'off', spellcheck: false };
  const inputs = {
    user_id: el('input', { ...text, attrs: { autocapitalize: 'off' } }),
    language: el('select', {}, ...choices(LANGUAGES)),
    problem_id: el('input', { ...text, inputMode: 'numeric' }),
    state: el('select', {}, ...choices(Object.fromEntries(STATES.map((state) => [state, state])))),
    from: el('input', { type: 'date' }),
    to: el('input', { type: 'date' }),
  };
  const errors = {};
  const form = el('form', { id: 'filters', class: 'filters', attrs: { novalidate: '' } });
  for (const [name, label] of FIELDS) {
    const input = inputs[name];
    Object.assign(input, { id: name, name, value: asked[name] ?? '' });
    attr(input, 'aria-describedby', `${name}-error`);
    errors[name] = el('p', { id: `${name}-error`, class: 'field-error' });
    append(form, el('div', { class: 'field' }, el('label', { for: name }, label), input, errors[name]));
  }
  append(form, el('p', { class: 'actions' }, el('button', { type: 'submit', class: 'primary' }, 'Show jobs'),
    el('a', { href: PATH }, 'Clear filters')));

  const title = el('h2', { id: 'results-title', tabIndex: -1 }, 'Reading the log');
  const summary = el('p', { id: 'results-summary', class: 'summary' });
  const save = el('button', { type: 'button', id: 'export', class: 'quiet', hidden: true }, 'Export CSV');
  const wrap = table('job-rows', 'Jobs table', HEADS);
  wrap.classList.add('log');
  const more = el('p', { id: 'more', class: 'actions' });
  main.append(el('h1', {}, 'Job log'), form, el('section', { class: 'results', aria: { labelledby: 'results-title' } },
    el('div', { class: 'results-head' }, el('div', {}, title, summary), save), wrap, more));
  wrap.hidden = true;

  // The focus goes to node once the page has read its list, never away from a user who has moved it since.
  function focusFirst(node) {
    if (document.activeElement === null || document.activeElement === document.body) node.focus();
  }

  function refuse(name, words) {
    for (const [field] of FIELDS) {
      setText(errors[field], field === name ? words : '');
      if (field === name) attr(inputs[field], 'aria-invalid', 'true');
      else inputs[field].removeAttribute('aria-invalid');
    }
  }

  function nothingShown(words) {
    setText(title, 'No jobs shown');
    setText(summary, words);
  }

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    const next = Object.fromEntries(names.map((name) => [name, inputs[name].value.trim()]));
    const half = ['from', 'to'].find((name) => inputs[name].validity?.badInput);  // its value is '' then
    const wrong = half === undefined ? wrongDates(next) : [half, 'is not a whole date'];
    if (wrong === null) {
      location.assign(pathOf(next));
      return;
    }
    refuse(...wrong);
    inputs[wrong[0]].focus();
  });

  let saving = false;
  save.addEventListener('click', async () => {
    if (saving) return;
    saving = true;
    attr(save, 'aria-disabled', 'true');  // not disabled: the pressed button keeps the focus
    status.set('Building the file.', 'info');
    const wanted = new URLSearchParams(filtersOf(asked));
    const done = await download(`/api/jobs.csv?${wanted}`, 'jobs.csv');
    saving = false;
    attr(save, 'aria-disabled', 'false');
    if (done.status === 200) status.set('Saved jobs.csv with every job that matches, not only this page.', 'info');
    else if (done.status !== 401) {
      status.set(done.status === 0 ? 'The server did not answer. Press Export CSV again.' : said(done), 'error');
    }
  });

  if (unknown !== undefined || twice !== undefined) {
    status.set(unknown !== undefined ? `This address has a filter the job log does not know: ${unknown}.`
      : `This address gives a filter twice: ${twice}.`, 'error');
    nothingShown('Choose the filters above, then press Show jobs.');
    return page;
  }
  const wrong = wrongDates(asked);
  if (wrong !== null) {
    refuse(...wrong);
    nothingShown('Correct the filter, then press Show jobs.');
    focusFirst(inputs[wrong[0]]);
    return page;
  }

  const wanted = new URLSearchParams([['owner', 'all'], ...filtersOf(asked)]);
  if (before !== null) wanted.set('before', before);
  const done = await api(`/api/jobs?${wanted}`);
  if (done.status === 401) return page;
  if (done.status !== 200 || !Array.isArray(done.data)) {
    const field = SHOWN_AS[done.data?.field] ?? done.data?.field;
    if (done.status === 400 && Object.hasOwn(inputs, field ?? '')) {
      refuse(field, String(done.data.error));
      nothingShown('Correct the filter, then press Show jobs.');
      focusFirst(inputs[field]);
      return page;
    }
    nothingShown('');
    status.set(done.status === 0 ? 'The server did not answer. Reload the page to try again.'
      : done.status === 200 ? 'The answer could not be read. Reload the page to try again.'
        : `${typeof field === 'string' ? `${field}: ` : ''}${said(done)}`, 'error');
    return page;
  }

  const jobs = done.data.filter((job) => job !== null && typeof job === 'object');
  const filtered = Object.values(asked).some((value) => value !== '');
  if (jobs.length > 0) {
    // Never read as the total: a full first page is the newest 50, and every page after it is older jobs
    const counted = `${jobs.length} ${before === null ? '' : 'older '}${jobs.length === 1 ? 'job' : 'jobs'}`;
    setText(title, `${before === null && jobs.length === JOBS_PAGE ? 'Newest ' : ''}${counted}`
      + `${asked.user_id ? ` of ${asked.user_id}` : ''}`);
    setText(summary, `Newest first, read at ${clock(new Date(runtime.now()).toISOString())}.`);
    drawRows(document.getElementById('job-rows'), jobs, (job) => job.job_id, cellsOf);
    wrap.hidden = false;
    save.hidden = false;
  } else if (before !== null) {
    setText(title, 'No older job');
  } else {
    setText(title, filtered ? 'No job matches these filters' : 'No job yet');
    setText(summary, asked.user_id ? 'Student IDs are matched exactly, capitals included.'
      : filtered ? 'Change a filter, or clear them all.' : 'Jobs appear here once a student submits one.');
  }
  const last = jobs.at(-1)?.job_id;
  append(more, jobs.length === JOBS_PAGE && Number.isSafeInteger(last)
    && el('a', { href: pathOf(asked, last) }, 'Older jobs'),
  before !== null && el('a', { href: pathOf(asked) }, 'Newest jobs'));
  if (filtered || before !== null) focusFirst(title);
  return page;
}

function said(done) {
  return typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}.`;
}

function cellsOf(job) {
  const state = shown(job);
  const note = verdictOf(job);
  const values = [jobCell(job.job_id), { class: 'id', text: job.user_id }, { class: 'kind', text: named(KINDS, job.type_code) },
    { class: 'language', text: named(LANGUAGES, job.language) },
    { class: 'problem', text: job.problem_id === null ? 'none' : `${job.problem_id} ${job.problem_title ?? ''}`.trim() },
    { class: 'state', node: el('div', {}, el('span', { class: `state-name state-${STATES.includes(state) ? state : 'other'}`,
      text: state }), note !== '' && el('span', { class: 'state-note', text: note })) },
    { class: 'submitted', text: moment(job.submitted_at) }, moment(job.started_at, job.submitted_at) || 'not started',
    moment(job.ended_at, job.submitted_at) || 'not ended',
    { class: 'num', text: number(job.cpu_millicores) }, { class: 'num', text: number(job.vram_mib) },
    { class: 'memory', node: gauge({ booked: job.ram_mib, peak: job.peak_ram_mib, endReason: job.end_reason,
      atLeast: timedOut(job.verdict) }) }];
  return values.map((value, n) => ({ ...(typeof value === 'object' ? value : { text: value }), label: HEADS[n][0] }));
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
