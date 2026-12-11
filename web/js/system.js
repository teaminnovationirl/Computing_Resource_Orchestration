// The system monitor (D-299, design 8; D-304; D-305; D-312): one bar per resources row, the admission state, the queue
// in the server's order and the running jobs. A capacity event redraws the bars at once when its `at` is newer than the
// last applied (to the microsecond, D-47); a resources answer is dropped when a capacity event came while it was in
// flight. The hub sends staff no other user's job_state (D-237), so the queue and the running list are read again
// after system events, at most once per REFRESH_S plus one trailing, and every POLL_S while the page is visible; an
// answer older than the last applied one is dropped, and a read that failed is repeated by the next refresh.
// Administrators get the policy switch. Every server text is text.
import { api, runtime } from './api.js';
import { attr, el, setText } from './dom.js';
import { atMicros, connectLive } from './live.js';
import { liveText, startPage } from './page.js';

export const REFRESH_S = 1.1;  // the lists at most once per REFRESH_S plus one trailing (the queue is shared for 1 s)
export const POLL_S = 5;  // and every POLL_S while the page is visible (D-304)
const JOBS_PAGE = 50;  // the server's page of GET /api/jobs (api.py's JOBS_PAGE)
const RUNNING = new Set(['allocated', 'running']);
const UNITS = { cpu: ['millicores', 1000], ram: ['MiB', 1024], gpu: ['MiB', 1024] };  // a tick each step (D-305)
const TICK_MIN_PCT = 2;  // at most 50 ticks a bar
const POLICIES = { fcfs: 'first come, first served', need: 'by need class' };
const TYPES = { code_run: 'Run', code_eval: 'Evaluation', python_ml: 'Python ML' };
const STAFF = new Set(['faculty', 'administrator']);

const number = (n) => (Number.isFinite(n) ? n.toLocaleString('en-US') : String(n ?? ''));
const pct = (part, whole) => `${Math.min(100, Math.max(0, (part * 100) / whole))}%`;
const named = (table, key) => (Object.hasOwn(table, key) ? table[key] : String(key));

function waited(seconds) {
  if (!Number.isFinite(seconds)) return '';
  const whole = Math.round(seconds);
  return whole < 60 ? `${whole} s` : `${Math.floor(whole / 60)} min ${whole % 60} s`;
}

function clock(at) {
  const micros = atMicros(at);
  return micros === null ? '' : new Date(micros / 1000).toLocaleTimeString('en-GB');
}

function resourceName(row) {
  if (row.kind === 'cpu') return 'CPU';
  if (row.kind === 'ram') return 'Memory';
  return `GPU ${row.gpu_index} memory`;
}

export async function start() {
  const page = await startPage('system');
  if (page === null) return null;
  const { me, main, status } = page;
  const staff = STAFF.has(me.role);
  const administrator = me.role === 'administrator';

  const meters = el('div', { id: 'meters', class: 'meters' });
  const swatch = (name) => el('span', { class: `swatch swatch-${name}`, aria: { hidden: 'true' } });
  const admState = el('p', { id: 'admission-state', class: 'admission-state' });
  const admPolicy = el('p', { id: 'admission-policy' });
  const admDoubt = staff ? el('p', { id: 'admission-doubt', hidden: true }) : null;
  const radios = administrator ? {
    fcfs: el('input', { type: 'radio', id: 'policy-fcfs', name: 'policy', value: 'fcfs' }),
    need: el('input', { type: 'radio', id: 'policy-need', name: 'policy', value: 'need' }),
  } : null;
  const applyButton = administrator ? el('button', { type: 'submit', id: 'apply', class: 'primary' }, 'Apply') : null;
  const form = administrator ? el('form', { id: 'policy-form', class: 'policy-form' },
    el('fieldset', {}, el('legend', {}, 'Policy'),
      el('div', { class: 'choice' }, radios.fcfs, el('label', { for: 'policy-fcfs' }, 'First come, first served')),
      el('div', { class: 'choice' }, radios.need, el('label', { for: 'policy-need' }, 'By need class'))),
    applyButton) : null;
  const admission = el('section', { id: 'admission', class: 'admission', hidden: !staff,
    aria: { labelledby: 'admission-title' } },
  el('h2', { id: 'admission-title' }, 'Admission'), admState, admPolicy, admDoubt, form);
  const table = (id, heads) => el('div', { class: 'table-wrap' }, el('table', {},
    el('thead', {}, el('tr', {}, ...heads.map(([head, kind]) => el('th', { scope: 'col', class: kind ?? '' }, head)))),
    el('tbody', { id })));
  const queueSummary = el('p', { id: 'queue-summary', class: 'summary' });
  const runningSummary = el('p', { id: 'running-summary', class: 'summary' });
  main.append(
    el('h1', {}, 'System monitor'),
    el('div', { class: 'monitor' },
      el('section', { class: 'capacity', aria: { labelledby: 'capacity-title' } },
        el('h2', { id: 'capacity-title' }, 'Capacity'),
        el('p', { class: 'key' }, swatch('used'), 'in use', swatch('reserve'), 'reserved, never allocated',
          swatch('free'), 'free'),
        meters),
      admission,
      el('section', { class: 'queue', aria: { labelledby: 'queue-title' } },
        el('h2', { id: 'queue-title' }, 'Queue'), queueSummary,
        table('queue-rows', [['Position', 'num'], ['Job', 'num'], ['User'], ['Need class', 'num'],
          ['Waiting', 'num'], ['CPU (millicores)', 'num'], ['RAM (MiB)', 'num']])),
      el('section', { class: 'running', aria: { labelledby: 'running-title' } },
        el('h2', { id: 'running-title' }, 'Running jobs'), runningSummary,
        table('running-rows', [['Job', 'num'], ['User'], ['Type'], ['State'], ['Submitted']]))));
  const queueRows = document.getElementById('queue-rows');
  const runningRows = document.getElementById('running-rows');

  let live = liveText('connecting');
  const failed = new Map();  // the kinds whose newest read failed, with its number: said in the status line
  let told = null;  // Apply's words in the status line: {policy, set}, until an event shows they no longer hold
  const asked = {};
  const applied = {};
  let capAt = null;
  let capVersion = 0;  // capacity events applied, so a resources answer in flight is dropped
  let admAt = null;
  let admVersion = 0;
  let policyShown = null;
  let shape = '';
  const parts = new Map();  // resource_id: the meter's elements, updated in place so a width change shows (D-305)
  let lastRefresh = -Infinity;
  let trailing = null;
  let poll = null;

  // The connection's words again, unless a failed read is still to be repeated.
  function restore() {
    if (failed.size === 0) status.set(...live);
  }

  // The answer of the newest request of its kind, else null: the answer or the failure of an older one is dropped.
  async function newest(name, read) {
    asked[name] = (asked[name] ?? 0) + 1;
    const ask = asked[name];
    const done = await read();
    if (ask < (applied[name] ?? 0)) return null;
    if (done.status !== 200 || done.data === null || typeof done.data !== 'object') {
      if (done.status !== 401) {
        failed.set(name, ask);
        status.set(done.status === 0 ? 'The server did not answer. The monitor tries again with the next update.'
          : `${typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}`}.`,
        'error');
      }
      return null;
    }
    applied[name] = ask;
    if (failed.get(name) < ask) {
      failed.delete(name);
      restore();
    }
    return done.data;
  }

  function buildMeter(row) {
    const name = resourceName(row);
    const head = el('div', { class: 'meter-head' }, el('h3', { class: 'meter-name' }, name));
    const box = el('div', { id: `meter-${row.resource_id}`, class: 'meter' }, head);
    if (!(row.total > 0)) {
      head.append(el('p', { class: 'meter-figure' }, 'none'));
      return { box, bar: null };
    }
    const figure = el('p', { class: 'meter-figure' });
    const fill = el('span', { class: 'bar-used' });
    const reserve = el('span', { class: 'bar-reserve' });
    const bar = el('div', { class: 'bar', role: 'img' }, fill, reserve);
    const legend = el('p', { class: 'meter-legend' });
    head.append(figure);
    box.append(bar, legend);
    return { box, name, figure, bar, fill, reserve, legend };
  }

  function fillMeter(meter, row) {
    if (meter === undefined || meter.bar === null) return;
    const [unit, step] = UNITS[row.kind] ?? ['', 0];
    const used = `${number(row.allocated)} of ${number(row.total)} ${unit} in use`;
    const rest = `${number(row.reserved)} reserved, ${number(row.total - row.reserved - row.allocated)} free`;
    setText(meter.figure, used);
    setText(meter.legend, rest);
    attr(meter.bar, 'aria-label', `${meter.name}: ${used}, ${rest}`);
    meter.fill.style.width = pct(row.allocated, row.total);
    meter.reserve.style.width = pct(row.reserved, row.total);
    if (step > 0) meter.bar.style.setProperty('--tick', `${Math.max(TICK_MIN_PCT, (step * 100) / row.total)}%`);
  }

  function drawBars(rows) {
    const valid = rows.filter((row) => row !== null && typeof row === 'object');
    const next = valid.map((row) => `${row.resource_id}:${row.kind}:${row.gpu_index}:${row.total > 0}`).join(' ');
    if (next !== shape) {
      shape = next;
      parts.clear();
      meters.replaceChildren(...valid.map((row) => {
        const meter = buildMeter(row);
        parts.set(row.resource_id, meter);
        return meter.box;
      }));
    }
    for (const row of valid) fillMeter(parts.get(row.resource_id), row);
  }

  function drawAdmission(state) {
    admission.hidden = false;
    const paused = state.paused === true;
    setText(admState, paused ? `Paused: ${state.reason ?? 'no reason given'}` : 'Admitting jobs');
    admState.className = paused ? 'admission-state paused' : 'admission-state';
    if (admDoubt !== null) {
      const doubt = Number.isInteger(state.in_doubt) ? state.in_doubt : null;
      admDoubt.hidden = doubt === null;
      setText(admDoubt, doubt === null ? '' : `Job ${doubt} is in doubt: its allocation is checked again next cycle.`);
    }
    showPolicy(state.policy);
  }

  function showPolicy(policy) {
    setText(admPolicy, `Policy: ${named(POLICIES, policy)}`);
    if (told !== null && (policy === told.policy) !== told.set) {  // no longer set, or set though no answer came
      told = null;
      restore();
    }
    if (radios === null || policy === policyShown) return;
    policyShown = policy;
    radios.fcfs.checked = policy === 'fcfs';
    radios.need.checked = policy === 'need';
  }

  function drawQueue(entries) {
    queueRows.replaceChildren(...entries.filter((entry) => entry !== null && typeof entry === 'object')
      .map((entry) => el('tr', {},
        el('td', { class: 'num' }, String(entry.position)),
        el('td', { class: 'num' }, String(entry.job_id)),
        el('td', {}, String(entry.user_id ?? 'another user')),
        el('td', { class: 'num' }, String(entry.need_class)),
        el('td', { class: 'num' }, waited(entry.wait_s)),
        el('td', { class: 'num' }, number(entry.cpu_millicores)),
        el('td', { class: 'num' }, number(entry.ram_mib)))));
    const n = entries.length;
    setText(queueSummary, n === 0 ? 'No job is waiting.'
      : `${n} ${n === 1 ? 'job' : 'jobs'} waiting, in the order admission tries them.`);
  }

  // A student's jobs are their own only (D-299), and the words say so.
  function runningWords(n) {
    if (staff) return n === 0 ? 'No job is running' : `${n} running`;
    return n === 0 ? 'None of your jobs is running' : `${n} of your jobs ${n === 1 ? 'is' : 'are'} running`;
  }

  function drawRunning(jobs) {
    const running = jobs.filter((job) => job !== null && typeof job === 'object' && RUNNING.has(job.state));
    runningRows.replaceChildren(...running.map((job) => el('tr', {},
      el('td', { class: 'num' }, String(job.job_id)),
      el('td', {}, String(job.user_id)),
      el('td', {}, named(TYPES, job.type_code)),
      el('td', {}, String(job.state)),
      el('td', {}, clock(job.submitted_at)))));
    const older = jobs.length >= 2 * JOBS_PAGE ? ` among the newest ${jobs.length}` : '';  // there may be more
    setText(runningSummary, `${runningWords(running.length)}${older}.`);
  }

  async function readResources() {
    const version = capVersion;
    const data = await newest('resources', () => api('/api/resources'));
    if (Array.isArray(data) && version === capVersion) drawBars(data);
  }

  async function readStatus() {
    const version = admVersion;
    const data = await newest('status', () => api('/api/admin/status'));
    if (data !== null && !Array.isArray(data) && version === admVersion) drawAdmission(data);
  }

  async function readQueue() {
    const data = await newest('queue', () => api('/api/queue'));
    if (Array.isArray(data)) drawQueue(data);
  }

  // The newest jobs, and after a full page the one before it: the running jobs of a burst are its oldest.
  async function jobPages() {
    const path = `/api/jobs?owner=${staff ? 'all' : 'me'}`;
    const first = await api(path);
    if (first.status !== 200 || !Array.isArray(first.data) || first.data.length < JOBS_PAGE) return first;
    const second = await api(`${path}&before=${first.data.at(-1)?.job_id}`);
    return Array.isArray(second.data) ? { ...second, data: [...first.data, ...second.data] } : second;
  }

  async function readJobs() {
    const data = await newest('jobs', jobPages);
    if (Array.isArray(data)) drawRunning(data);
  }

  // The lists, and with them what failed to be read. The admission state is read again while it names a job in doubt:
  // each job is in doubt while it is being allocated, and no event follows when the allocation went well.
  function refresh(everything = false) {
    lastRefresh = runtime.now();
    if (everything || failed.has('resources')) readResources();
    if (staff && (everything || failed.has('status') || !admDoubt.hidden)) readStatus();
    readQueue();
    readJobs();
  }

  // At most one refresh per REFRESH_S; a request inside the window is served once, at its end.
  function requestRefresh() {
    if (trailing !== null) return;
    const wait = Math.min(REFRESH_S * 1000, lastRefresh + REFRESH_S * 1000 - runtime.now());  // a clock set back
    if (wait <= 0) {
      refresh();
      return;
    }
    trailing = runtime.setTimeout(() => {
      trailing = null;
      refresh();
    }, wait);
  }

  // At load, at every new connection and after a gap in the events. Events may have been missed and the server may be
  // back with its clock behind, so the next event counts whatever its time; a student's admission line is hidden until
  // that event, since no route serves it to students.
  function reload() {
    capAt = null;
    admAt = null;
    if (!staff) admission.hidden = true;
    refresh(true);
  }

  function newer(at, last) {
    const micros = atMicros(at);
    return micros !== null && (last === null || micros > last) ? micros : null;
  }

  function onEvent(message) {
    if (message.type === 'capacity' && Array.isArray(message.resources)) {
      const micros = newer(message.at, capAt);
      if (micros === null) return;
      capAt = micros;
      capVersion += 1;
      drawBars(message.resources);
      requestRefresh();
    } else if (message.type === 'admission') {
      const micros = newer(message.at, admAt);
      if (micros === null) return;
      admAt = micros;
      admVersion += 1;
      drawAdmission(message);
      requestRefresh();
    }
  }

  function startPoll() {
    if (poll === null) poll = runtime.setInterval(requestRefresh, POLL_S * 1000);
  }

  function stopPoll() {
    if (poll !== null) runtime.clearInterval(poll);
    poll = null;
  }

  if (form !== null) {
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      const choice = [radios.fcfs, radios.need].find((radio) => radio.checked)?.value;
      if (choice === undefined) return;
      applyButton.disabled = true;
      const version = admVersion;
      const done = await api('/api/admin/policy', { method: 'PUT', json: { policy: choice } });
      applyButton.disabled = false;
      if (done.status === 200 && typeof done.data?.policy === 'string') {
        const { policy } = done.data;
        if (version === admVersion) showPolicy(policy);
        if (policyShown !== policy) return;  // a newer event has another administrator's
        told = { policy, set: true };
        status.set(`Policy set: ${named(POLICIES, policy)}.`, 'info');
      } else if (done.status !== 401) {
        told = { policy: choice, set: false };
        status.set(done.status === 0 ? 'The server did not answer. Press Apply again.'
          : typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}.`, 'error');
      }
    });
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
      requestRefresh();
      startPoll();
    } else {
      stopPoll();
    }
  });
  if (document.visibilityState === 'visible') startPoll();
  reload();
  connectLive({
    topics: ['system'],
    onEvent,
    onResync: reload,
    onStatus(kind, detail) {
      live = liveText(kind, detail);
      status.set(...live);
    },
  });
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
