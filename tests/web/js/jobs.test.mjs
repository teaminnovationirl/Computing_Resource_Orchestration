// jobs.js (C-3, questions 2, 5 and 6): the address holds the filters, fills the form and becomes the request; From and
// To are whole days of the browser's zone; a refusal goes beside its field and nothing wider is ever asked; one page of
// 50, Older jobs with the same filters; the export has the filters of the list shown; what a job lacks is said in words;
// the memory gauge; every server text and the address itself are text.
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { byId, findAll, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { start } from '../../../web/js/jobs.js';

const JOB = (job_id, more = {}) => ({ job_id, user_id: '01FE24BCS901', type_code: 'code_eval', language: 'py',
  problem_id: 12, problem_title: 'Two Sum', state: 'released', outcome: 'completed', need_class: 3,
  submitted_at: '2026-12-11T05:12:07.000001+00:00', started_at: '2026-12-11T05:12:09+00:00',
  ended_at: '2026-12-11T05:12:11+00:00', cpu_millicores: 1000, ram_mib: 256, vram_mib: 0, peak_ram_mib: 64,
  end_reason: 'completed', verdict: 'Accepted 10/10', ...more });
const page50 = (first) => Array.from({ length: 50 }, (_, k) => JOB(first - k));

async function log(search = '', { role = 'faculty', reply = [200, [JOB(7)]] } = {}) {
  const env = install({ path: `/jobs.html${search}`, token: 't' });
  env.clock.t = Date.parse('2026-12-23T06:00:00Z');
  env.server.on('GET /api/me', [200, { user_id: 'FAC001', role, sitting: null, server_now: '2026-12-23T06:00:00+00:00' }]);
  env.server.on('GET /api/jobs', reply);
  const started = start();
  if (reply !== null) await started;  // null: no answer yet
  await flush();
  env.asked = () => env.server.sent('GET /api/jobs').map((sent) => sent.query);
  return env;
}

const cells = (row = 0) => tagged(byId('job-rows'), 'tr')[row].children;
const texts = (row = 0) => cells(row).map((cell) => cell.textContent);
const focused = (env) => env.document.activeElement?.id ?? null;
const heading = () => byId('results-title').textContent;
const summary = () => byId('results-summary').textContent;
const fieldError = (name) => byId(`${name}-error`).textContent;
const says = () => byId('status').textContent;

test('without a filter: the newest jobs of everyone, and the focus stays where it is', async () => {
  const env = await log();
  assert.deepEqual(env.asked(), [{ owner: 'all' }]);
  assert.equal(heading(), '1 job');
  assert.equal(summary(), 'Newest first, read at 11:30:00.');
  assert.equal(focused(env), null);
  assert.deepEqual(unlabelled(env.document.body), []);
  assert.equal(env.sockets.length, 0);  // read on demand (D-327)
  await env.clock.advance(60000);
  assert.equal(env.server.requests.length, 2);
});

test('the address fills the form and becomes the request; the results take the focus', async () => {
  const env = await log('?user_id=01FE24BCS901&language=py&problem_id=12&state=completed&from=2026-12-11&to=2026-12-12&before=90');
  assert.deepEqual(['user_id', 'language', 'problem_id', 'state', 'from', 'to'].map((name) => byId(name).value),
    ['01FE24BCS901', 'py', '12', 'completed', '2026-12-11', '2026-12-12']);
  assert.deepEqual(env.asked(), [{ owner: 'all', user_id: '01FE24BCS901', language: 'py', problem_id: '12',
    state: 'completed', since: '2026-12-10T18:30:00.000Z', until: '2026-12-12T18:30:00.000Z', before: '90' }]);
  assert.equal(heading(), '1 older job of 01FE24BCS901');
  assert.equal(focused(env), 'results-title');
});

test('the title of a full page, and of every page after the first, never reads as the total', async () => {
  for (const [search, jobs, title] of [['', page50(180), 'Newest 50 jobs'], ['?before=131', page50(130), '50 older jobs'],
    ['?user_id=01FE24BCS901', page50(180), 'Newest 50 jobs of 01FE24BCS901'],
    ['?user_id=01FE24BCS901&before=131', page50(130), '50 older jobs of 01FE24BCS901'],
    ['?before=9', [JOB(8), JOB(7)], '2 older jobs'], ['?state=completed', page50(180).slice(1), '49 jobs']]) {
    await log(search, { reply: [200, jobs] });
    assert.equal(heading(), title, search);
  }
});

test('the results never take the focus from a user who is typing already', async () => {
  const env = await log('?state=failed', { reply: null });
  byId('user_id').focus();
  env.server.pending('GET /api/jobs')[0].answer(200, [JOB(7)]);
  await flush();
  assert.equal(focused(env), 'user_id');
});

test('Show jobs puts the filters in the address, empty ones and stray spaces left out', async () => {
  const env = await log();
  type(byId('user_id'), '  01FE24BCS901 ');
  type(byId('problem_id'), ' 12 ');
  byId('state').value = 'failed';
  byId('from').value = '2026-12-11';
  assert.equal(submit(byId('filters')), false);
  assert.deepEqual(env.location.visits, ['/jobs.html?user_id=01FE24BCS901&problem_id=12&state=failed&from=2026-12-11']);
  const bare = await log('?state=failed');
  byId('state').value = '';
  submit(byId('filters'));
  assert.deepEqual(bare.location.visits, ['/jobs.html']);
  assert.equal(findAll(bare.document.body, (n) => n.tagName === 'A' && n.textContent === 'Clear filters')[0].href, '/jobs.html');
});

test('From after To is said beside To and nothing is asked, from the form and from the address', async () => {
  const env = await log();
  byId('from').value = '2026-12-12';
  byId('to').value = '2026-12-11';
  submit(byId('filters'));
  assert.match(fieldError('to'), /before From/);
  assert.equal(byId('to').getAttribute('aria-invalid'), 'true');
  assert.equal(focused(env), 'to');
  assert.deepEqual(env.location.visits, []);
  const linked = await log('?from=2026-12-12&to=2026-12-11');
  assert.match(fieldError('to'), /before From/);
  assert.deepEqual(linked.asked(), []);
  const day = await log('?from=2026-12-11&to=2026-12-11');  // one whole day
  assert.deepEqual(day.asked(), [{ owner: 'all', since: '2026-12-10T18:30:00.000Z', until: '2026-12-11T18:30:00.000Z' }]);
});

test('a date half typed or not a day is refused beside its field, never dropped for a wider list', async () => {
  const env = await log();
  byId('from').validity = { badInput: true };  // a browser gives '' for a date half typed
  submit(byId('filters'));
  assert.match(fieldError('from'), /whole date/);
  assert.equal(focused(env), 'from');
  assert.deepEqual(env.location.visits, []);
  for (const from of ['2026-02-31', 'yesterday', '12026-12-11', '2026-12-11T00:00']) {
    const linked = await log(`?from=${from}`);
    assert.match(fieldError('from'), /whole date/, from);
    assert.deepEqual(linked.asked(), [], from);
    assert.equal(tagged(byId('job-rows'), 'tr').length, 0);
  }
});

test("the server's refusal goes beside the field it names, in the page's own names", async () => {
  for (const [search, field, shownAt] of [['?user_id=ab', 'user_id', 'user_id'], ['?language=rust', 'language', 'language'],
    ['?problem_id=twelve', 'problem_id', 'problem_id'], ['?state=released', 'state', 'state'],
    ['?from=0001-01-01', 'since', 'from'], ['?to=9999-12-31', 'until', 'to']]) {
    const env = await log(search, { reply: [400, { error: 'is refused', field }] });
    assert.equal(env.asked().length, 1, search);
    assert.equal(fieldError(shownAt), 'is refused', search);
    assert.equal(focused(env), shownAt, search);
    assert.equal(heading(), 'No jobs shown', search);
    assert.equal(byId('export').hidden, true, search);
  }
  await log('?before=x', { reply: [400, { error: 'is refused', field: 'before' }] });
  assert.match(says(), /before.*is refused/);  // no field of the form
});

test('an address with a filter this page does not know asks nothing and says which', async () => {
  const env = await log('?usr_id=01FE24BCS901');
  assert.deepEqual(env.asked(), []);
  assert.match(says(), /usr_id/);
  assert.equal(heading(), 'No jobs shown');
});

test('an address that gives a filter twice asks nothing and says which', async () => {
  for (const [search, name] of [['?state=failed&state=cancelled', 'state'], ['?language=c&before=9&before=8', 'before']]) {
    const env = await log(search);
    assert.deepEqual(env.asked(), [], search);
    assert.match(says(), new RegExp(`twice: ${name}`), search);
    assert.equal(heading(), 'No jobs shown', search);
  }
});

test('a job in a row: its number a link, then who, what, when and how much', async () => {
  await log();
  assert.deepEqual(texts(), ['7', '01FE24BCS901', 'Submit', 'Python', '12 Two Sum', 'completedAccepted 10/10',
    '11 Dec 10:42:07', '10:42:09', '10:42:11', '1,000', '0', '64 of 256 MiB']);
  assert.equal(tagged(cells()[0], 'a')[0].href, '/job.html?id=7');
  const heads = tagged(byId('job-rows').parentNode, 'th').map((th) => th.textContent);
  assert.deepEqual(cells().map((cell) => cell.getAttribute('data-label')), heads);  // the blocks of a narrow screen
  const used = findAll(cells()[11], (node) => node.classList.contains('gauge-used'))[0];
  assert.equal(used.style.width, '25%');
});

test('what a job lacks is said in words, never as null', async () => {
  const waiting = { state: 'queued', outcome: null, started_at: null, ended_at: null, peak_ram_mib: null, verdict: null,
    end_reason: null, problem_id: null, problem_title: null, type_code: 'code_run' };
  await log('', { reply: [200, [JOB(9, waiting), JOB(8, { ...waiting, state: 'running',
    started_at: '2026-12-11T05:12:09+00:00' }), JOB(7, { outcome: 'failed', end_reason: 'timeout', peak_ram_mib: null,
    verdict: null }), JOB(6, { outcome: 'failed', end_reason: 'worker_lost', peak_ram_mib: null, verdict: null,
    problem_title: null })]] });
  assert.deepEqual(texts(0).slice(4), ['none', 'queued', '11 Dec 10:42:07', 'not started', 'not ended', '1,000', '0',
    '256 MiB booked']);
  assert.deepEqual(texts(1).slice(5), ['running', '11 Dec 10:42:07', '10:42:09', 'not ended', '1,000', '0',
    '256 MiB booked']);
  assert.deepEqual([texts(2)[5], texts(2)[11]], ['failedtime limit', '256 MiB, not measured']);
  assert.deepEqual([texts(3)[4], texts(3)[5]], ['12', 'failedworker lost']);
  assert.equal(/null|undefined|NaN/.test(byId('job-rows').textContent), false);
});

test('a memory kill fills the gauge and says it reached its limit (D-331)', async () => {
  await log('', { reply: [200, [JOB(7, { outcome: 'failed', end_reason: 'memory_limit', peak_ram_mib: null, verdict: null })]] });
  assert.equal(texts()[11], '256 MiB, reached its limit');
  assert.equal(findAll(cells()[11], (node) => node.classList.contains('gauge-used'))[0].style.width, '100%');
  assert.equal(texts()[5], 'failedmemory limit');
});

test('a Submit with a case that timed out used at least the peak measured, since that case has none', async () => {
  await log('', { reply: [200, [JOB(9, { verdict: 'Time Limit Exceeded 9/10', ram_mib: 1024, peak_ram_mib: 279 }),
    JOB(8, { verdict: 'Time Limit Exceeded 0/10', peak_ram_mib: null }), JOB(7, { verdict: 'Wrong Answer 9/10' })]] });
  assert.deepEqual([0, 1, 2].map((row) => texts(row)[11]),
    ['at least 279 of 1,024 MiB', '256 MiB, not measured', '64 of 256 MiB']);
});

test('Older jobs keeps the filters and goes on after the last job shown', async () => {
  const link = (env, words) => findAll(env.document.body, (n) => n.tagName === 'A' && n.textContent === words)[0]?.href;
  const env = await log('?user_id=01FE24BCS901&from=2026-12-11', { reply: [200, page50(180)] });
  assert.equal(link(env, 'Older jobs'), '/jobs.html?user_id=01FE24BCS901&from=2026-12-11&before=131');
  assert.equal(link(env, 'Newest jobs'), undefined);
  const older = await log('?user_id=01FE24BCS901&before=131', { reply: [200, page50(130)] });
  assert.equal(link(older, 'Older jobs'), '/jobs.html?user_id=01FE24BCS901&before=81');
  assert.equal(link(older, 'Newest jobs'), '/jobs.html?user_id=01FE24BCS901');
  assert.equal(link(await log('?before=3', { reply: [200, [JOB(2), JOB(1)]] }), 'Older jobs'), undefined);  // the last page
  const none = await log('?before=1', { reply: [200, []] });
  assert.equal(heading(), 'No older job');
  assert.equal(link(none, 'Newest jobs'), '/jobs.html');
});

test('an address with a space or a sign in a value still gets its links and its focus', async () => {
  const link = (env, words) => findAll(env.document.body, (n) => n.tagName === 'A' && n.textContent === words)[0]?.href;
  const env = await log('?problem_id=+12&user_id=a*b', { reply: [200, page50(180)] });
  assert.equal(link(env, 'Older jobs'), '/jobs.html?user_id=a*b&problem_id=+12&before=131');
  assert.equal(focused(env), 'results-title');
});

test('the name stands beside the USN, and a missing one is never "null"', async () => {
  const env = await log('', { reply: [200, [JOB(4, { name: 'Asha Rao' }), JOB(3, { name: null }), JOB(2), JOB(1, { name: '' })]] });
  assert.deepEqual([0, 1, 2, 3].map((row) => texts(row)[1]), ['01FE24BCS901 Asha Rao', '01FE24BCS901', '01FE24BCS901', '01FE24BCS901']);
  assert.deepEqual(tagged(env.document.body, 'span').filter((one) => one.className === 'whole').map((one) => one.textContent), ['Asha Rao']);
  assert.equal(env.document.body.textContent.includes('null'), false);
  assert.equal(env.document.body.textContent.includes('undefined'), false);
});

test('an empty list says what to do', async () => {
  await log('?user_id=01fe24bcs901', { reply: [200, []] });
  assert.equal(heading(), 'No job matches these filters');
  assert.equal(summary(), 'Change a filter, or clear them all.');  // the server matches an ID in any capitals (D-376)
  assert.equal(byId('export').hidden, true);
  await log('?state=failed', { reply: [200, []] });
  assert.equal(summary(), 'Change a filter, or clear them all.');
  await log('', { reply: [200, []] });
  assert.equal(heading(), 'No job yet');
});

test('Export CSV has the filters of the list shown, not of a form edited since', async () => {
  const env = await log('?state=failed&from=2026-12-11&before=90');
  env.server.on('GET /api/jobs.csv', undefined);
  byId('state').value = 'completed';
  type(byId('user_id'), '01FE24BCS902');
  byId('export').focus();
  byId('export').click();
  byId('export').click();
  await flush();
  const sent = env.server.sent('GET /api/jobs.csv');
  assert.deepEqual(sent.map((one) => one.query), [{ state: 'failed', since: '2026-12-10T18:30:00.000Z' }]);  // one, and every page
  assert.equal(sent[0].headers.authorization, 'Bearer t');
  assert.equal(byId('export').getAttribute('aria-disabled'), 'true');
  assert.equal(focused(env), 'export');
  sent[0].answer(200, 'job,student\r\n');
  await flush();
  assert.deepEqual(env.document.saved.map((file) => file.name), ['jobs.csv']);
  assert.match(says(), /Saved jobs\.csv/);
  assert.equal(byId('export').getAttribute('aria-disabled'), 'false');
  assert.equal(focused(env), 'export');
});

test('Log out while the file is being built: whatever arrives first, nothing is saved', async () => {
  for (const first of ['the file', "the logout's answer"]) {
    const env = await log();
    env.server.on('GET /api/jobs.csv', undefined);
    env.server.on('POST /api/auth/logout', undefined);
    byId('export').click();
    byId('logout').click();
    await flush();
    const [leaving] = env.server.pending('POST /api/auth/logout');
    assert.equal(leaving.headers.authorization, 'Bearer t', first);  // the server still learns which login ended
    const answers = [() => env.server.pending('GET /api/jobs.csv')[0].answer(200, 'job,student\r\n'), () => leaving.answer(204, '')];
    for (const answer of first === 'the file' ? answers : answers.reverse()) {
      answer();
      await flush();
    }
    assert.equal(env.document.saved.length, 0, first);
    assert.deepEqual(env.location.visits, ['/'], first);
  }
});

test('an export refused, busy or unanswered is said, and the button works again', async () => {
  const env = await log();
  for (const [reply, words] of [[[400, { error: 'more than 10,000 jobs match: narrow the filters' }], /10,000 jobs match: narrow/],
    [[503, { error: 'another export is being built: try again' }, { 'Retry-After': '2' }], /another export/],
    ['fail', /did not answer/], [[500, null], /answered 500/]]) {
    env.server.on('GET /api/jobs.csv', reply);
    byId('export').click();
    await flush();
    assert.match(says(), words);
    assert.equal(byId('status').classList.contains('tone-error'), true);
    assert.equal(byId('export').getAttribute('aria-disabled'), 'false');
  }
  assert.equal(env.document.saved.length, 0);
  assert.equal(env.server.sent('GET /api/jobs.csv').length, 4);
});

test('a list the server did not give is said, and no older one is claimed', async () => {
  for (const [reply, words] of [['fail', /did not answer/], [[500, { error: 'internal error' }], /internal error/],
    [[200, { jobs: 1 }], /could not be read/]]) {
    await log('?state=failed', { reply });
    assert.match(says(), words);
    assert.equal(heading(), 'No jobs shown');
    assert.equal(byId('export').hidden, true);
  }
});

test('hostile titles, IDs and addresses are text', async () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const job = JOB(7, { user_id: hostile, name: hostile, problem_title: hostile, verdict: hostile, type_code: hostile, language: hostile });
  const env = await log(`?user_id=${encodeURIComponent(hostile)}`, { reply: [200, [job, JOB(hostile)]] });
  assert.equal(tagged(env.document.body, 'img').length, 0);
  assert.equal(texts()[4], `12 ${hostile}`);
  assert.equal(heading(), `2 jobs of ${hostile}`);
  assert.equal(tagged(cells(1)[0], 'a').length, 0);  // no number, no link
  assert.equal(byId('user_id').value, hostile);
  await log(`?${encodeURIComponent(hostile)}=1`);
  assert.equal(tagged(document.body, 'img').length, 0);
  assert.match(says(), /<img src=x/);
});

test('a student is told whom the page is for, and nothing is read', async () => {
  const env = await log('', { role: 'student' });
  assert.deepEqual(env.asked(), []);
  assert.match(env.document.body.textContent, /This page is for faculty and administrators/);
});
