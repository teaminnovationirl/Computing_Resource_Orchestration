// One job for faculty and administrators (C-3; D-320, D-327, D-331): its facts, its history with every state, and each
// attempt with its cases, read once from GET /api/jobs/{id}. C-2 adds the compile log, the Run results and the first
// failing case, and opens the page to students for their own jobs.
import { api, runtime } from './api.js';
import { el, setText } from './dom.js';
import { STAFF, startPage } from './page.js';
import { drawRows, gauge, table, whole } from './table.js';
import { CASES, ENDINGS, KINDS, LANGUAGES, clock, isName, moment, named, number, shown, verdictOf, waited } from './words.js';

const JOB_ID = /^[1-9][0-9]{0,18}$/;
const USER_ID = /^[A-Za-z0-9._-]{3,32}$/;  // users.user_id's CHECK
const ENGINES = { E1: 'E1 execution', E2: 'E2 scheduling', E3: 'E3 allocation', E4: 'E4 monitoring' };

// A list of facts: a text, an element, or nothing for a fact that is not there.
function factList(id, pairs) {
  return el('dl', { id, class: 'facts' }, ...pairs.flatMap(([name, value]) => [el('dt', {}, name),
    el('dd', {}, value)]));
}

export async function start() {
  const page = await startPage('job', STAFF);
  if (page === null) return null;
  const { main, status } = page;
  const id = new URLSearchParams(location.search).get('id') ?? '';
  const nothing = (title, words) => main.append(el('h1', {}, title), el('p', {}, words),
    el('p', {}, el('a', { href: '/jobs.html' }, 'Open the job log')));
  if (!JOB_ID.test(id)) {
    nothing('No job to show', 'This address has no job number.');
    return page;
  }
  document.title = `Job ${id}`;
  const done = await api(`/api/jobs/${id}`);
  if (done.status === 401) return page;
  if (done.status === 404 || (done.status === 400 && done.data?.field === 'job_id')) {
    nothing(`No job ${id}`, 'No job has this number.');
    return page;
  }
  if (done.status !== 200 || done.data === null || typeof done.data !== 'object') {
    main.append(el('h1', {}, `Job ${id}`));
    status.set(done.status === 0 ? 'The server did not answer. Reload the page to try again.'
      : typeof done.data?.error === 'string' ? done.data.error : `The server answered ${done.status}.`, 'error');
    return page;
  }
  draw(main, id, done.data);
  return page;
}

function draw(main, id, job) {
  const past = table('history-rows', 'History table', [['Time'], ['State'], ['Engine'], ['Reason', 'reason']]);
  past.classList.add('history');
  const attempts = Array.isArray(job.attempts) ? job.attempts : [];
  const history = Array.isArray(job.history) ? job.history : [];
  const ended = job.outcome !== null && job.outcome !== undefined;
  // A job lost once and cancelled while it waited never ran again: how the lost attempt ended is not how the job did.
  const waiting = history.filter((row) => row.to === job.outcome).at(-1)?.from === 'queued';
  const note = ended && !waiting ? verdictOf({ verdict: job.verdict, end_reason: attempts.at(-1)?.end_reason }) : '';
  const who = String(job.user_id ?? '');
  const problem = job.problem_id === null ? 'none' : `${job.problem_id} ${job.problem_title ?? ''}`.trim();
  const booked = [`${number(job.cpu_millicores)} millicores`, `${number(job.ram_mib)} MiB`,
    job.vram_mib > 0 ? `${number(job.vram_mib)} MiB of GPU memory` : 'no GPU memory'];
  main.append(
    el('h1', {}, `Job ${id}`),
    el('p', { id: 'job-state', class: 'job' }, note === '' ? shown(job) : `${shown(job)}: ${note}`),
    el('p', { id: 'read-at', class: 'summary' }, `Read at ${clock(new Date(runtime.now()).toISOString())}.`
      + `${ended ? '' : ' Reload the page to read it again.'}`),
    factList('facts', [
      ['Student', el('span', {}, USER_ID.test(who) ? el('a', { href: `/jobs.html?user_id=${who}` }, who) : who,
        ...(isName(job.name) ? [' ', whole(job.name)] : []))],
      ['Kind', named(KINDS, job.type_code)], ['Language', named(LANGUAGES, job.language)],
      ['Problem', Number.isSafeInteger(job.problem_id)
        ? el('a', { href: `/jobs.html?problem_id=${job.problem_id}` }, problem) : problem],
      ['State', job.state === 'released' ? 'released (its resources are returned)' : String(job.state)],
      ['Submitted', moment(job.submitted_at)], ['Booked', booked.join(', ')],
      ['Time limit', waited(job.time_limit_s)], ['Need class', number(job.need_class)], ['Retries', number(job.retry_count)]]),
    el('section', { aria: { labelledby: 'history-title' } }, el('h2', { id: 'history-title' }, 'History'), past),
    el('section', { id: 'attempts', aria: { labelledby: 'attempts-title' } },
      el('h2', { id: 'attempts-title' }, 'Attempts'),
      attempts.length === 0 && el('p', { class: 'summary' }, 'No attempt yet.'), ...attempts.map((one) => attempt(job, one))));
  drawRows(document.getElementById('history-rows'), history, (row) => history.indexOf(row), (row) => [moment(row.at),
    String(row.to), named(ENGINES, row.actor), { class: 'reason', text: row.reason }]);
  for (const one of attempts) {
    const rows = document.getElementById(`attempt-${one.attempt_no}-cases`);
    if (rows !== null) {
      drawRows(rows, one.cases, (row) => row.case_no, (row) => [{ class: 'num', text: number(row.case_no) },
        named(CASES, row.verdict), { class: 'num', text: number(row.time_ms) }]);
    }
  }
}

function attempt(job, one) {
  const name = `attempt-${one.attempt_no}`;
  const cases = Array.isArray(one.cases) && one.cases.length > 0;
  const atLeast = cases && one.cases.some((row) => row.verdict === 'TLE');
  return el('section', { class: 'attempt', aria: { labelledby: `${name}-title` } },
    el('h3', { id: `${name}-title` }, `Attempt ${one.attempt_no}`),
    el('div', { id: name }, factList(undefined, [
      ['Started', moment(one.started_at) || 'not started'], ['Ended', moment(one.ended_at, one.started_at) || 'not ended'],
      ['Ending', named(ENDINGS, one.end_reason) || 'none yet'], ['Verdict', String(one.verdict ?? 'none')],
      ['Memory', gauge({ booked: job.ram_mib, peak: one.peak_ram_mib, endReason: one.end_reason, atLeast })]])),
    cases && table(`${name}-cases`, `Cases of attempt ${one.attempt_no}`, [['Case', 'num'], ['Verdict'],
      ['Time (ms)', 'num']]));
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
