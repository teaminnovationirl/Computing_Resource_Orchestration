// The live board of the system monitor and of the administrators' console (D-299, design 8; D-304; D-305; D-312; C-3,
// D-327): one bar per resources row, the admission state, the queue in the server's order and the running jobs. A
// capacity event redraws the bars at once when its `at` is newer than the last applied (to the microsecond, D-47); a
// resources answer is dropped when a capacity event came while it was in flight. The hub sends staff no other user's
// job_state (D-237), so the lists are read again after system events, at most once per REFRESH_S plus one trailing, and
// every POLL_S while the page is visible; an answer older than the last applied one is dropped, and a read that failed
// is repeated by the next refresh. A row that stays keeps its focused link. Administrators get the policy switch and,
// while admission is paused, Resume beside the reason (D-360). The console adds what each running job booked and how long
// it has run, links to the jobs' pages, the workers, the alerts and the events (alerts.js); its refresh reads the status
// each time, for the alerts and the watchdog's age. Every server text is text.
import { alertsPart, eventsPart } from './alerts.js';
import { api, runtime } from './api.js';
import { append, attr, el, put, setText } from './dom.js';
import { atMicros, connectLive } from './live.js';
import { liveText } from './page.js';
import { drawRows, jobCell, studentCell, table } from './table.js';
import { KINDS, LANGUAGES, clock, named, number, waited } from './words.js';

export const REFRESH_S = 1.1;  // the lists at most once per REFRESH_S plus one trailing (the queue is shared for 1 s)
export const POLL_S = 5;  // and every POLL_S while the page is visible (D-304)
const JOBS_PAGE = 50;  // the server's page of GET /api/jobs (api.py's JOBS_PAGE)
const WORKERS_MAX = 200;  // the server's most in GET /api/admin/workers (api.py's WORKERS_MAX)
const RUNNING = new Set(['allocated', 'running']);
const UNITS = { cpu: ['millicores', 1000], ram: ['MiB', 1024], gpu: ['MiB', 1024] };  // a tick each step (D-305)
const TICK_MIN_PCT = 2;  // at most 50 ticks a bar
const POLICIES = { fcfs: 'first come, first served', need: 'by need class' };
const RESUME = 'Resume';
const CHECKING = 'Checking Docker, up to 20 s';
const ANSWER_S = 30;  // the longest wait for a read, for Apply and for Resume (a proposal): a database that restarts takes 20 s
const STAFF = new Set(['faculty', 'administrator']);

const pct = (part, whole) => `${Math.min(100, Math.max(0, (part * 100) / whole))}%`;

function resourceName(row) {
  if (row.kind === 'cpu') return 'CPU';
  if (row.kind === 'ram') return 'Memory';
  return `GPU ${row.gpu_index} memory`;
}

// The parts on page (startPage()'s answer), kept live. console: the administrators' page; its role check is
// startPage()'s, and the server's for every read.
export function board(page, { title, console: full = false }) {
  const { me, main, status } = page;
  const aheadMs = (Date.parse(me.server_now) || runtime.now()) - runtime.now();  // the server's clock against this one
  const staff = STAFF.has(me.role);
  const administrator = me.role === 'administrator';

  const meters = el('div', { id: 'meters', class: 'meters' });
  const swatch = (name) => el('span', { class: `swatch swatch-${name}`, aria: { hidden: 'true' } });
  const admState = el('p', { id: 'admission-state', class: 'admission-state', tabIndex: -1 });
  const resumeButton = administrator ? el('button', { type: 'button', id: 'resume', class: 'primary' }, RESUME) : null;
  const resumeSaid = administrator ? el('p', { id: 'resume-said', class: 'resume-said', aria: { live: 'polite' } }) : null;
  const resumeRow = administrator ? el('div', { id: 'resume-row', class: 'resume', hidden: true }, resumeButton,
    resumeSaid) : null;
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
  el('h2', { id: 'admission-title' }, 'Admission'),
  el('div', { class: 'admission-line' }, admState, resumeRow), admPolicy, admDoubt, form);
  const queueSummary = el('p', { id: 'queue-summary', class: 'summary' });
  const runningSummary = el('p', { id: 'running-summary', class: 'summary' });
  const workerSummary = el('p', { id: 'worker-summary', class: 'summary' });
  const queue = el('section', { class: 'queue', aria: { labelledby: 'queue-title' } },
    el('h2', { id: 'queue-title' }, 'Queue'), queueSummary,
    table('queue-rows', 'Queue table', [['Position', 'num'], ['Job', 'num'], ['User'], ['Need class', 'num'],
      ['Waiting', 'num'], ['CPU (millicores)', 'num'], ['RAM (MiB)', 'num']]));
  const running = el('section', { class: 'running', aria: { labelledby: 'running-title' } },
    el('h2', { id: 'running-title' }, 'Running jobs'), runningSummary,
    table('running-rows', 'Running jobs table', full ? [['Job', 'num'], ['Student'], ['Kind'], ['Language'],
      ['CPU (millicores)', 'num'], ['Memory (MiB)', 'num'], ['GPU memory (MiB)', 'num'], ['Running for', 'num']]
      : [['Job', 'num'], ['User'], ['Type'], ['State'], ['Submitted']]));
  const workers = full && el('section', { class: 'workers', aria: { labelledby: 'workers-title' } },
    el('h2', { id: 'workers-title' }, 'Workers'), workerSummary,
    table('worker-rows', 'Workers table', [['Job', 'num'], ['Attempt', 'num'], ['Status'], ['Last heartbeat']]));
  const grid = el('div', { class: full ? 'monitor console' : 'monitor' });
  const heard = el('p', { id: 'heard', class: 'heard', role: 'status' });  // for a screen reader alone
  const alerts = full ? alertsPart(grid, title, (words) => setText(heard, words), () => line?.heardAgoS() ?? null) : null;
  append(grid, el('section', { class: 'capacity', aria: { labelledby: 'capacity-title' } },
    el('h2', { id: 'capacity-title' }, 'Capacity'),
    el('p', { class: 'key' }, swatch('used'), 'in use', swatch('reserve'), 'reserved, never allocated',
      swatch('free'), 'free'),
    meters),
  admission, ...(full ? [running, workers, queue] : [queue, running]));
  const events = full ? eventsPart(grid) : null;
  append(main, el('h1', {}, title), grid, heard);
  const queueRows = document.getElementById('queue-rows');
  const runningRows = document.getElementById('running-rows');
  const workerRows = document.getElementById('worker-rows');

  let live = liveText('connecting');
  let line = null;  // connectLive()'s answer
  let up = false;  // the live line
  const failed = new Map();  // the kinds whose newest read failed: its number and what the status line says of it
  let applying = false;
  let resuming = false;
  let told = null;  // Apply's words in the status line: {policy, set, words}, until an event shows they no longer hold
  const reading = new Map();  // the newest read of each kind: whether it is under way, and whether to read again after it
  const asked = {};
  const applied = {};
  let capAt = null;
  let capVersion = 0;  // capacity events applied, so a resources answer in flight is dropped
  let capMissed = false;  // one was dropped for its older time: a clock that stepped back, so the bars are read
  let admAt = null;
  let admVersion = 0;
  let admShown = null;  // the state drawn last
  let policyShown = null;
  let shape = '';
  const parts = new Map();  // resource_id: the meter's elements, updated in place so a width change shows (D-305)
  let lastRefresh = -Infinity;
  let trailing = null;
  let poll = null;

  // What the status line says between two events: that Apply is to be pressed again, a read that failed, a policy that was
  // set, or the connection's words.
  function restore() {
    const [last] = [...failed.values()].slice(-1);
    if (told !== null && !told.set) status.set(told.words, 'error');
    else if (last !== undefined) status.set(last.words, 'error');
    else if (told !== null) status.set(told.words, 'info');
    else status.set(...live);
  }

  function fail(name, ask, words) {
    failed.delete(name);  // the newest stands last
    failed.set(name, { ask, words });
    restore();
  }

  // One read of a kind at a time: a server that gives no answer gets no pile of them, and Resume does not wait behind it.
  // What is asked for meanwhile is read once the answer is there. anew: beside the one under way, whose answer may be from
  // before a gap in the events, or never come, on a connection that is gone; that one then counts no more.
  async function once(name, read, anew = false) {
    const before = reading.get(name);
    if (before?.busy && !anew) {
      before.again = true;
      return;
    }
    const now = { busy: true, again: false };
    reading.set(name, now);
    try {
      await read();
    } catch (error) {  // a mistake of this page's: said, and the next read goes on
      console.error(error);
      fail(name, asked[name] ?? 0, 'This page could not show an answer of the server. The monitor tries again.');
    }
    now.busy = false;
    if (now.again) once(name, read);
  }

  // The answer of the newest request of its kind, else null: the answer or the failure of an older one is dropped.
  async function newest(name, read) {
    asked[name] = (asked[name] ?? 0) + 1;
    const ask = asked[name];
    const done = await read();
    if (ask < (applied[name] ?? 0)) return null;
    if (done.status !== 200 || done.data === null || typeof done.data !== 'object') {
      if (done.status !== 401) {
        fail(name, ask, done.status === 0 ? 'The server did not answer. The monitor tries again with the next update.'
          : `${typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}`}.`);
      }
      return null;
    }
    applied[name] = ask;
    if (failed.get(name)?.ask < ask) {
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
    admShown = state;
    admission.hidden = false;
    const paused = state.paused === true;
    put(admState, paused ? `Paused: ${state.reason ?? 'no reason given'}` : 'Admitting jobs');
    admState.className = paused ? 'admission-state paused' : 'admission-state';
    if (resumeRow !== null) showResume(paused);
    if (admDoubt !== null) {
      const doubt = Number.isInteger(state.in_doubt) ? state.in_doubt : null;
      admDoubt.hidden = doubt === null;
      put(admDoubt, doubt === null ? '' : `Job ${doubt} is in doubt: its allocation is checked again next cycle.`);
    }
    showPolicy(state.policy);
  }

  function showResume(paused) {
    if (!paused) {
      setText(resumeSaid, '');
      if (document.activeElement === resumeButton) admState.focus();  // the focus never goes with the button
    }
    resumeRow.hidden = !paused;
  }

  function showPolicy(policy) {
    put(admPolicy, `Policy: ${named(POLICIES, policy)}`);
    if (told !== null && (policy === told.policy) !== told.set) {  // no longer set, or set though no answer came
      told = null;
      restore();
    }
    if (radios === null || policy === policyShown) return;
    policyShown = policy;
    radios.fcfs.checked = policy === 'fcfs';
    radios.need.checked = policy === 'need';
  }

  const objects = (list) => list.filter((item) => item !== null && typeof item === 'object');
  const num = (text) => ({ class: 'num', text });
  const jobNumber = (id) => (full ? jobCell(id) : num(id));

  function drawQueue(entries) {
    drawRows(queueRows, objects(entries), (entry) => entry.job_id, (entry) => [num(entry.position),
      jobNumber(entry.job_id), entry.user_id ? studentCell(entry.user_id, entry.name) : studentCell('another user'),
      num(entry.need_class), num(waited(entry.wait_s)), num(number(entry.cpu_millicores)), num(number(entry.ram_mib))]);
    const n = entries.length;
    setText(queueSummary, n === 0 ? 'No job is waiting.'
      : `${n} ${n === 1 ? 'job' : 'jobs'} waiting, in the order admission tries them.`);
  }

  // A student's jobs are their own only (D-299), and the words say so.
  function runningWords(n) {
    if (staff) return n === 0 ? 'No job is running' : `${n} running`;
    return n === 0 ? 'None of your jobs is running' : `${n} of your jobs ${n === 1 ? 'is' : 'are'} running`;
  }

  function runningFor(job) {
    const started = Date.parse(job.started_at ?? '');
    return Number.isNaN(started) ? 'starting' : waited(Math.max(0, runtime.now() + aheadMs - started) / 1000);
  }

  function drawRunning(jobs) {
    const active = objects(jobs).filter((job) => RUNNING.has(job.state));
    drawRows(runningRows, active, (job) => job.job_id, (job) => [jobNumber(job.job_id), studentCell(job.user_id, job.name),
      named(KINDS, job.type_code), ...(full ? [named(LANGUAGES, job.language), num(number(job.cpu_millicores)),
        num(number(job.ram_mib)), num(number(job.vram_mib)), num(runningFor(job))] : [job.state, clock(job.submitted_at)])]);
    const more = jobs.length >= JOBS_PAGE ? ', the newest: there may be more' : '';
    setText(runningSummary, `${runningWords(active.length)}${more}.`);
  }

  function drawWorkers(shown, lostAfter) {
    const status = (worker) => (worker.status === 'alive' && worker.silent_s > lostAfter ? 'late' : worker.status);
    drawRows(workerRows, shown, (worker) => worker.attempt_id, (worker) => [jobNumber(worker.job_id),
      num(worker.attempt_no), { class: `worker-${status(worker) === 'alive' ? 'alive' : 'silent'}`, text: status(worker) },
      `${clock(worker.last_beat_at)}, ${waited(worker.silent_s)} ago`]);
    const alive = shown.filter((worker) => worker.status === 'alive').length;
    const more = shown.length >= WORKERS_MAX ? ', the newest: there may be more' : '';
    setText(workerSummary, shown.length === 0 ? 'No worker is alive, and none was lost in the last hour.'
      : `${alive} alive, ${shown.length - alive} lost in the last hour${more}. A worker silent for ${waited(lostAfter)} is lost.`);
  }

  async function readResources() {
    const version = capVersion;
    const data = await newest('resources', () => api('/api/resources', { waitS: ANSWER_S }));
    if (Array.isArray(data) && version === capVersion) drawBars(data);
  }

  async function readStatus() {
    const version = admVersion;
    const from = runtime.steady();
    const data = await newest('status', () => api('/api/admin/status', { waitS: ANSWER_S }));
    if (data === null || Array.isArray(data)) {
      if (full && failed.has('status')) alerts.failed();
      return;
    }
    if (version === admVersion) drawAdmission(data);
    if (!full) return;
    alerts.show(data.alerts);
    alerts.age(data.watchdog_s, from);
    line?.notAfter(data.alerts?.at, from);
  }

  async function readQueue() {
    const data = await newest('queue', () => api('/api/queue', { waitS: ANSWER_S }));
    if (Array.isArray(data)) drawQueue(data);
  }

  async function readJobs() {
    const path = `/api/jobs?owner=${staff ? 'all' : 'me'}&state=running`;
    const data = await newest('jobs', () => api(path, { waitS: ANSWER_S }));
    if (Array.isArray(data)) drawRunning(data);
  }

  async function readWorkers() {
    const data = await newest('workers', () => api('/api/admin/workers', { waitS: ANSWER_S }));
    if (Array.isArray(data?.workers)) drawWorkers(objects(data.workers), data.lost_after_s);
  }

  // The lists, and with them what failed to be read. The admission state is read again while it names a job in doubt:
  // each job is in doubt while it is being allocated, and no event follows when the allocation went well. The console
  // reads it each time, so that a page whose live line was taken still gets the alerts (all but the database's own, since
  // the read needs the database: the words beside the alerts then say that something is wrong).
  function refresh(everything = false) {
    lastRefresh = runtime.now();
    if (everything || capMissed || (full && !up) || failed.has('resources')) once('resources', readResources, everything);
    capMissed = false;
    if (staff && (everything || full || failed.has('status') || !admDoubt.hidden)) once('status', readStatus, everything);
    once('queue', readQueue, everything);
    once('jobs', readJobs, everything);
    if (full) once('workers', readWorkers, everything);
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
    if (full && message.type === 'alerts') {
      alerts.show(message);
      return;
    }
    if (full) showEvent(message);
    if (message.type === 'capacity' && Array.isArray(message.resources)) {
      const micros = newer(message.at, capAt);
      if (micros === null) {
        capMissed = true;
        requestRefresh();
        return;
      }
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

  function showEvent(message) {
    const micros = atMicros(message.at);
    if (micros === null) return;
    const now = line?.serverNow() ?? null;
    events.add(message, now === null ? null : Math.max(0, now - micros / 1000) / 1000);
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
      if (choice === undefined || applying) return;
      applying = true;
      attr(applyButton, 'aria-disabled', 'true');  // not disabled: the pressed button keeps the focus
      const version = admVersion;
      const done = await api('/api/admin/policy', { method: 'PUT', json: { policy: choice }, waitS: ANSWER_S });
      applying = false;
      attr(applyButton, 'aria-disabled', 'false');
      if (done.status === 200 && typeof done.data?.policy === 'string') {
        const { policy } = done.data;
        if (version === admVersion) showPolicy(policy);
        admVersion += 1;  // a status asked for before this answer is older than it
        if (policyShown !== policy) return;  // a newer event has another administrator's
        told = { policy, set: true, words: `Policy set: ${named(POLICIES, policy)}.` };
        status.set(told.words, 'info');
      } else if (done.status !== 401) {
        told = { policy: choice, set: false, words: done.status === 0 ? 'The server did not answer. Press Apply again.'
          : typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}.` };
        restore();
      }
    });
  }

  // Docker may take up to 20 s to answer the server (D-364), so the button says that it is being asked.
  if (resumeButton !== null) {
    resumeButton.addEventListener('click', async () => {
      if (resuming) return;
      resuming = true;
      attr(resumeButton, 'aria-disabled', 'true');  // not disabled: the pressed button keeps the focus
      setText(resumeButton, CHECKING);
      setText(resumeSaid, '');
      put(heard, 'Checking Docker.');
      const version = admVersion;
      const done = await api('/api/admin/resume', { method: 'POST', waitS: ANSWER_S });
      resuming = false;
      attr(resumeButton, 'aria-disabled', 'false');
      setText(resumeButton, RESUME);
      if (done.status === 200) {
        if (version === admVersion) drawAdmission({ ...admShown, paused: false, reason: null });
        admVersion += 1;  // a status asked for before this answer is older than it
        put(heard, 'Admission goes on.');
        once('status', readStatus, true);
      } else if (done.status !== 401 && !resumeRow.hidden) {
        setText(resumeSaid, done.status === 0 ? 'The server did not answer. Press Resume again.'
          : typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}.`);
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
  line = connectLive({
    topics: ['system'],
    onEvent,
    onResync: reload,
    onStatus(kind, detail) {
      live = liveText(kind, detail);
      if (kind !== 'refused') up = kind === 'live';
      if (kind === 'live') {
        if (told?.set) told = null;
        restore();  // a read that failed is not answered yet
      } else status.set(...live);
      alerts?.live(kind);
      events?.live(kind);
    },
  });
}
