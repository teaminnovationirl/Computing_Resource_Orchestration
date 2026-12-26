// alerts.js on the console (C-1c; docs/plans/C-1c.md, Design 3 and tests 36 to 42): the list of alerts in words, those
// that hold first; the newer list wins, whichever way it came; how long ago the server checked itself, growing while the
// reads fail; the tab's title; the events with their delay by the server's own clock, whatever this computer's says.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, find, findAll, flush, install, tagged } from './fakes.mjs';
import { start } from '../../../web/js/admin.js';

const NOW = Date.parse('2026-12-23T06:00:00Z');
const AT = (s) => new Date(NOW - s * 1000).toISOString();  // s seconds before the page opened, by the server's clock
const HM = (at) => new Date(at).toLocaleTimeString('en-GB').slice(0, 5);
const DAY = (at) => new Date(at).toLocaleDateString('en-GB', { day: 'numeric', month: 'short' });
const ALERT = (id, state, more = {}) => ({ id, kind: 'admission_stalled', state, since: AT(600),
  until: state === 'holds' ? null : AT(300), times: 1, job_id: null, address: null, detail: null,
  what: 'Waiting jobs are not being started.', do: 'Wait a minute.', ...more });
const LIST = (rev, alerts, more = {}) => ({ type: 'alerts', at: AT(0), rev, started_at: AT(7200), alerts, more: 0,
  ...more });
const STATUS = (list, watchdog_s = 0.6) => ({ paused: false, reason: null, policy: 'fcfs', in_doubt: null,
  lock_held_s: null, last_cycle_s: 0.4, queued: 0, running: 0, watchdog_s, alerts: list });
const DOWN = [500, { error: 'internal error' }];

// The console with its live line up. serverAhead: how far the server's clock is before this computer's, in seconds.
async function console_({ list = LIST(1, []), watchdog = 0.6, visible = true, serverAhead = 0, live = true } = {}) {
  const env = install({ path: '/admin.html', token: 't' });
  env.clock.t = NOW - serverAhead * 1000;
  if (!visible) env.document.visibilityState = 'hidden';
  env.serverMs = () => env.clock.t + serverAhead * 1000 + (env.serverStep ?? 0);
  env.stamp = (agoS = 0) => new Date(env.serverMs() - agoS * 1000).toISOString();
  env.server.on('GET /api/me', [200, { user_id: 'ADM001', role: 'administrator', sitting: null, server_now: AT(0) }]);
  env.server.on('GET /api/resources', [200, []]);
  env.server.on('GET /api/queue', [200, []]);
  env.server.on('GET /api/jobs', [200, []]);
  env.server.on('GET /api/admin/workers', [200, { lost_after_s: 6, workers: [] }]);
  env.status = (next, seconds = 0.6) => env.server.on('GET /api/admin/status',
    () => [200, STATUS({ ...next, at: env.stamp() }, seconds)]);
  env.status(list, watchdog);
  await start();
  await flush();
  const seqs = {};
  // One message of a topic, sent behindS seconds ago and only now read by the page; its event happened agoS before that.
  env.say = (topic, message, { behindS = 0, agoS = 0 } = {}) => {
    seqs[topic] = (seqs[topic] ?? 0) + 1;
    env.socket.receive({ topic, seq: seqs[topic], sent_at: env.stamp(behindS), at: env.stamp(behindS + agoS), ...message });
  };
  env.capacity = (when) => env.say('system', { type: 'capacity', resources: [] }, when);
  env.connect = async (behindS = 0) => {
    for (const topic of Object.keys(seqs)) delete seqs[topic];
    env.socket.open();
    env.socket.receive({ sent_at: env.stamp(behindS), type: 'hello', user_id: 'ADM001', role: 'administrator',
      topics: ['user:ADM001', 'staff'] });
    await flush();
  };
  if (live) await env.connect();
  env.clock.setInterval(() => {  // the hub's pings, until the server's PC is gone
    if (!env.gone && env.socket?.readyState === 1) env.socket.receive({ type: 'ping' });
  }, 20000);
  return env;
}

const entries = () => byId('alerts-list').children;
const texts = (name) => findAll(byId('alerts-list'), (node) => node.classList.contains(name)).map((node) => node.textContent);
const line = () => byId('server-check');
const red = () => line().classList.contains('silent');
const UNANSWERED = 'The server does not answer this page in time. New alerts still come over the live line.';
const HEARD = (age) => `This page last heard ${age} ago that the server checks itself. New problems may not show here.`;
const delays = () => tagged(byId('event-rows'), 'tr').map((row) => row.children[2].textContent);

// --- 36: the list -----------------------------------------------------------------------------------------------------

test('each state in words, those that hold first, and only those with a solid lamp', async () => {
  await console_({ list: LIST(1, [ALERT(3, 'over', { what: 'The database did not answer.' }), ALERT(1, 'holds'),
    ALERT(2, 'happened', { until: AT(600) }), ALERT(4, 'happened', { times: 5 })]) });
  assert.deepEqual(texts('alert-when'), [`Holds since ${HM(AT(600))}`, `Over: ${HM(AT(600))} to ${HM(AT(300))}`,
    `Happened at ${HM(AT(600))}`, `Happened 5 times, ${HM(AT(600))} to ${HM(AT(300))}`]);
  assert.deepEqual(entries().map((entry) => entry.classList.contains('holds')), [true, false, false, false]);
  assert.match(entries()[0].textContent, /Waiting jobs are not being started\.\s*What to do: Wait a minute\./);
  assert.match(entries()[1].textContent, /The database did not answer\./);
});

test('one minute is not written twice, and a day that is not today is named', async () => {
  await console_({ list: LIST(1, [ALERT(1, 'over', { since: AT(600), until: AT(600) }),
    ALERT(2, 'happened', { since: AT(600), until: AT(600), times: 3 }),
    ALERT(3, 'happened', { since: AT(20 * 3600), until: AT(20 * 3600) })]) });
  assert.deepEqual(texts('alert-when'), [`Over: ${HM(AT(600))}`, `Happened 3 times at ${HM(AT(600))}`,
    `Happened at ${DAY(AT(20 * 3600))} ${HM(AT(20 * 3600))}`]);
});

test("the numbers and the address stand below what to do, where the words say they are; a job is a link", async () => {
  await console_({ list: LIST(1, [ALERT(1, 'holds', { job_id: 812, address: '10.0.0.7', detail: '3 in the last minute' })]) });
  const [entry] = entries();
  assert.match(entry.textContent, /What to do: .*Details: 3 in the last minute.*Address: 10\.0\.0\.7/s);
  assert.equal(find(entry, (node) => node.tagName === 'A').textContent, 'Job 812');
  assert.equal(find(entry, (node) => node.tagName === 'A').href, '/job.html?id=812');
});

test("a job's link keeps its focus when the list changes around it, and the heading gets it when the alert leaves",
  async () => {
    const env = await console_({ list: LIST(1, [ALERT(1, 'happened', { job_id: 812 })]) });
    const link = find(byId('alerts-list'), (node) => node.tagName === 'A');
    link.focus();
    env.say('staff', LIST(2, [ALERT(5, 'holds'), ALERT(6, 'happened'), ALERT(1, 'happened', { job_id: 812 })]));
    assert.equal(entries().length, 3);
    assert.equal(env.document.activeElement === link, true);
    env.say('staff', LIST(3, [ALERT(5, 'holds')]));
    assert.equal(env.document.activeElement === byId('alerts-title'), true);
  });

test('all that hold are shown; of the earlier ones five, the others at a press; and how many the server left out',
  async () => {
    const holding = Array.from({ length: 8 }, (_, k) => ALERT(k + 1, 'holds'));
    const earlier = Array.from({ length: 32 }, (_, k) => ALERT(k + 100, 'happened'));
    const env = await console_({ list: LIST(1, [...holding, ...earlier], { more: 12 }) });
    assert.equal(entries().length, 13);
    assert.equal(byId('alerts-earlier').textContent, 'Show 27 earlier alerts');
    assert.equal(byId('alerts-earlier').getAttribute('aria-expanded'), 'false');
    assert.match(byId('alerts-more').textContent, /^12 more /);
    byId('alerts-earlier').click();
    assert.equal(entries().length, 40);
    assert.equal(byId('alerts-earlier').getAttribute('aria-expanded'), 'true');
    env.say('staff', LIST(2, [...holding, ...earlier]));
    assert.equal(entries().length, 40);  // the choice stays when the list changes
    assert.equal(byId('alerts-more').hidden, true);
    byId('alerts-earlier').click();
    assert.equal(entries().length, 13);
    env.say('staff', LIST(3, holding));
    assert.equal(byId('alerts-earlier').hidden, true);
  });

test('the focus goes to the heading when the button for the earlier ones leaves', async () => {
  const earlier = Array.from({ length: 8 }, (_, k) => ALERT(k + 1, 'happened'));
  const env = await console_({ list: LIST(1, earlier) });
  byId('alerts-earlier').focus();
  env.say('staff', LIST(2, earlier.slice(0, 7)));
  assert.equal(env.document.activeElement === byId('alerts-earlier'), true);
  env.say('staff', LIST(3, earlier.slice(0, 2)));
  assert.equal(env.document.activeElement === byId('alerts-title'), true);
});

test('those that are not shown are never called past, and never stand under "no alerts"', async () => {
  const env = await console_({ list: LIST(1, [], { more: 3, started_at: AT(3 * 86400) }) });
  assert.equal(byId('alerts-quiet').hidden, true);
  assert.equal(byId('alerts-more').textContent, '3 more are not shown. They stand in server.log.');
  env.say('staff', LIST(2, [], { more: 1, started_at: AT(3 * 86400) }));
  assert.equal(byId('alerts-more').textContent, '1 more is not shown. It stands in server.log.');
});

test('a screen reader hears of a new alert that holds, once, and of none that were there', async () => {
  const env = await console_({ list: LIST(1, [ALERT(1, 'holds')]) });
  const heard = byId('heard');
  assert.equal(heard.textContent, '');
  env.say('staff', LIST(2, [ALERT(2, 'holds', { what: 'The database does not answer.' }), ALERT(1, 'holds')]));
  assert.equal(heard.textContent, 'New alert: The database does not answer.');
  const [node] = heard.childNodes;
  env.say('staff', LIST(3, [ALERT(2, 'holds', { what: 'The database does not answer.', times: 2 }), ALERT(1, 'holds'),
    ALERT(3, 'happened')]));
  assert.equal(heard.childNodes[0] === node, true);
  env.say('staff', LIST(4, [ALERT(4, 'holds'), ALERT(5, 'holds'), ALERT(2, 'over')]));
  assert.equal(heard.textContent, '2 new alerts.');
  const [told] = heard.childNodes;
  env.say('staff', LIST(5, [ALERT(6, 'holds'), ALERT(7, 'holds'), ALERT(4, 'over'), ALERT(5, 'over')]));
  assert.equal(heard.textContent, '2 new alerts.');
  assert.equal(heard.childNodes[0] === told, false);  // the same words once more are said once more
});

// --- 37: how long ago the server checked itself -----------------------------------------------------------------------

test('how long ago the server checked itself, red past 15 s', async () => {
  for (const [seconds, words, silent] of [[0.6, 'The server checked itself 1 s ago.', false],
    [15, 'The server checked itself 15 s ago.', false],
    [16, 'The server last checked itself 16 s ago. New problems may not show here.', true]]) {
    await console_({ watchdog: seconds });
    assert.equal(line().textContent, words);
    assert.equal(red(), silent, words);
  }
});

test('null says that the checks do not run', async () => {
  await console_({ watchdog: null });
  assert.equal(line().textContent, "The server's own checks do not run. New problems may not show here.");
  assert.equal(red(), true);
});

test('checks that do not run are said only while the server answers', async () => {
  const env = await console_({ watchdog: null });
  env.server.on('GET /api/admin/status', DOWN);
  await env.clock.advance(20000);
  assert.equal(line().textContent, UNANSWERED);
  env.gone = true;
  await env.clock.advance(60000);
  assert.equal(line().textContent, 'The server does not answer this page in time. New problems may not show here.');
});

test('a page that has heard nothing yet says that it asks', async () => {
  const env = await console_({ live: false });
  env.server.on('GET /api/admin/status', undefined);
  await start();
  await flush();
  assert.equal(line().textContent, 'Asking the server.');
  assert.equal(red(), false);
  await env.clock.advance(8000);
  assert.match(line().textContent, /not known/);
});

test('the age grows while the reads fail, and turns red by itself', async () => {
  const env = await console_({ watchdog: 1 });
  await env.clock.advance(4000);
  assert.equal(line().textContent, 'The server checked itself 1 s ago.');  // read again in a second: no counting up
  env.server.on('GET /api/admin/status', 'fail');
  await env.clock.advance(1000);
  assert.equal(line().textContent, 'The server checked itself 6 s ago.');
  await env.clock.advance(4000);
  assert.equal(line().textContent, 'The server checked itself 10 s ago.');
  await env.clock.advance(6000);
  assert.equal(line().textContent, UNANSWERED);
  assert.equal(red(), true);
  env.status(LIST(1, []), 0.4);
  await env.clock.advance(5000);
  assert.equal(line().textContent, 'The server checked itself 0 s ago.');
  assert.equal(red(), false);
});

test('the age grows too while a read gets no answer at all, as from a PC that is gone', async () => {
  const env = await console_({ watchdog: 1 });
  env.server.on('GET /api/admin/status', undefined);
  env.gone = true;
  await env.clock.advance(20000);
  assert.equal(red(), true);
  await env.clock.advance(6000);
  assert.equal(line().textContent, HEARD('27 s'));  // the live line is still open, but it brings nothing either
  assert.equal(byId('alerts-quiet').hidden, true);  // "No alerts" is more than this page knows
  await env.clock.advance(34000);  // by now the live line is given up too
  assert.equal(line().textContent, HEARD('1 min 1 s'));
  assert.equal(red(), true);
});

test('with the database gone the reads fail, but the live line still brings its alert, and the words say so', async () => {
  const env = await console_({ watchdog: 1 });
  env.server.on('GET /api/admin/status', DOWN);
  await env.clock.advance(30000);
  env.say('staff', LIST(2, [ALERT(1, 'holds', { what: 'The database does not answer.' })]));
  assert.equal(line().textContent, UNANSWERED);
  assert.equal(entries().length, 1);
  env.socket.serverClose(4409);
  await env.clock.advance(1000);
  assert.equal(line().textContent, HEARD('32 s'));
});

test('an answer that comes late counts from when it was asked for', async () => {
  const env = await console_({ watchdog: 1 });
  env.server.on('GET /api/admin/status', undefined);
  await env.clock.advance(5000);
  const [asked] = env.server.pending('GET /api/admin/status');
  await env.clock.advance(20000);
  asked.answer(200, STATUS(LIST(1, []), 1));
  await flush();
  assert.equal(red(), true);
  assert.equal(line().textContent, UNANSWERED);
});

test('a page whose reads fail from the start never says that nothing is known above a list', async () => {
  const env = await console_({ live: false });
  env.server.on('GET /api/admin/status', DOWN);
  await start();
  await flush();
  await env.connect();
  env.say('staff', LIST(1, [ALERT(1, 'holds')]));
  await env.clock.advance(1000);
  assert.equal(entries().length, 1);
  assert.equal(line().textContent, UNANSWERED);
  assert.equal(red(), true);
});

test('a page whose first read fails says that nothing is known', async () => {
  const env = await console_({ live: false });
  env.server.on('GET /api/admin/status', DOWN);
  await start();
  await flush();
  assert.match(line().textContent, /not known/);
  assert.equal(red(), true);
});

test('a page that comes back into view waits for its read before it calls the age old', async () => {
  const env = await console_({ watchdog: 1 });
  env.document.setVisibility('hidden');
  await env.clock.advance(600000);
  env.server.on('GET /api/admin/status', undefined);
  env.document.setVisibility('visible');
  await env.clock.advance(1000);
  assert.equal(red(), false);
  assert.equal(line().textContent, 'Asking the server again.');  // the age it knows is ten minutes old
  await env.clock.advance(9000);
  assert.equal(line().textContent, UNANSWERED);
  assert.equal(red(), true);
  env.socket.serverClose(4409);
  await env.clock.advance(1000);
  assert.equal(line().textContent, HEARD('10 min 12 s'));
});

// --- 38: the newer list -----------------------------------------------------------------------------------------------

test('the newer list wins, whichever way it came', async () => {
  const env = await console_({ list: LIST(4, [ALERT(1, 'holds')]) });
  env.say('staff', LIST(5, [ALERT(1, 'over')]));
  assert.match(texts('alert-when')[0], /^Over/);
  await env.clock.advance(5000);  // the status read still brings number 4
  assert.match(texts('alert-when')[0], /^Over/);
  env.status(LIST(6, [ALERT(2, 'holds')]));
  await env.clock.advance(5000);
  assert.match(texts('alert-when')[0], /^Holds/);
  env.say('staff', LIST(5, [ALERT(1, 'over')]));
  assert.match(texts('alert-when')[0], /^Holds/);
});

test('a server that started again begins its list anew, whatever its number', async () => {
  const env = await console_({ list: LIST(40, [ALERT(1, 'holds')]) });
  env.say('staff', LIST(1, [ALERT(1, 'happened', { what: 'The server program started again.' })], { started_at: AT(-5) }));
  assert.equal(entries().length, 1);
  assert.match(entries()[0].textContent, /started again/);
  assert.equal(entries()[0].classList.contains('holds'), false);
});

test('a page whose live line was taken by a newer page still shows a new alert within 5 s', async () => {
  const env = await console_();
  env.socket.serverClose(4409);
  assert.equal(entries().length, 0);
  env.status(LIST(2, [ALERT(1, 'holds')]));
  await env.clock.advance(5000);
  assert.equal(entries().length, 1);
  assert.equal(env.sockets.length, 1);
});

// --- 39: texts --------------------------------------------------------------------------------------------------------

test('markup is text, and a kind, a state or an entry nobody knows never stops the drawing', async () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const env = await console_({ list: LIST(1, [ALERT(1, 'holds', { what: hostile, do: hostile, detail: hostile,
    address: hostile, job_id: hostile }), null, 7, { id: 2, kind: 'brand_new', state: 'dormant', since: 'soon' },
  ALERT(3, 'happened', { what: 'The last one.' })]) });
  assert.equal(tagged(env.document.body, 'img').length, 0);
  assert.equal(tagged(byId('alerts-list'), 'a').some((link) => !link.hidden || link.href !== undefined), false);
  assert.equal(entries().length, 3);
  assert.equal(entries()[0].textContent.split(hostile).length - 1, 4);
  assert.match(entries()[1].textContent, /brand_new/);
  assert.match(entries()[2].textContent, /The last one\./);
  env.say('staff', { type: 'alerts', rev: 9, alerts: 'none' });  // no list at all: the one shown stays
  assert.equal(entries().length, 3);
});

// --- 40: delays -------------------------------------------------------------------------------------------------------

test("an event's delay is the same with this computer's clock an hour off either way, or set meanwhile", async () => {
  for (const serverAhead of [0, 3600, -3600]) {
    const env = await console_({ serverAhead });
    env.capacity({ agoS: 0.4 });
    assert.deepEqual(delays(), ['0.4 s'], String(serverAhead));
    env.clock.step = 1800 * 1000;
    env.capacity({ agoS: 0.7 });
    assert.deepEqual(delays(), ['0.7 s', '0.4 s'], String(serverAhead));
  }
});

test('a page that stays 3 s behind says 3 s for as long as it does, and late', async () => {
  const env = await console_({ visible: false });
  await env.clock.advance(5000);  // it was prompt at its hello, and fell behind since
  for (let n = 0; n < 200; n += 1) {
    env.capacity({ behindS: 3 });
    await env.clock.advance(1000);
  }
  assert.equal(delays().length, 50);
  assert.deepEqual([...new Set(delays())], ['3.0 s, late']);
});

test("the delays start anew after a step of the server's clock, back or forward", async () => {
  for (const step of [-600, 600]) {
    const env = await console_({ visible: false });
    env.capacity();
    await env.clock.advance(1000);
    env.serverStep = step * 1000;
    env.capacity();
    env.capacity({ agoS: 0.2 });
    assert.equal(delays()[0], '0.2 s', String(step));
  }
});

test("a step back too small for the live line to show is put right by the next status read", async () => {
  const env = await console_();
  await env.clock.advance(4000);
  env.serverStep = -3000;  // the next message is 4 s later and 3 s back: it still counts upward
  env.capacity({ agoS: 0.2 });
  assert.equal(delays()[0], '3.2 s, late');
  await env.clock.advance(5000);
  env.capacity({ agoS: 0.2 });
  assert.equal(delays()[0], '0.2 s');
});

test('a status read does not hide that the live line is behind', async () => {
  const env = await console_();
  await env.clock.advance(5000);
  for (let n = 0; n < 30; n += 1) {
    env.capacity({ behindS: 3 });
    await env.clock.advance(1000);
  }
  assert.deepEqual([...new Set(delays())], ['3.0 s, late']);
});

test('a new connection starts anew: its first message is the promptest it knows', async () => {
  const env = await console_({ visible: false });
  env.socket.serverClose(1006);
  await env.clock.advance(8000);
  env.serverStep = -3600 * 1000;  // the server came back with its clock behind
  await env.connect();
  env.capacity({ agoS: 0.1 });
  assert.equal(delays()[0], '0.1 s');
});

test('the events: the last 50, the newest first, with their time and names; the slowest named, the late ones counted',
  async () => {
    const env = await console_({ visible: false });
    assert.equal(byId('event-summary').textContent, 'No event since this page opened.');
    env.capacity({ agoS: 0.1 });
    assert.match(byId('event-summary').textContent, /^1 event since this page opened\./);
    await env.clock.advance(1000);
    const slow = env.stamp(2.5);
    env.say('system', { type: 'admission', paused: false, reason: null, policy: 'fcfs' }, { agoS: 2.5 });
    await env.clock.advance(3000);
    env.say('user:ADM001', { type: 'job_state', job_id: 7, state: 'running' }, { agoS: 0.3 });
    const rows = tagged(byId('event-rows'), 'tr').map((row) => row.children.map((cell) => cell.textContent));
    assert.deepEqual(rows.map((row) => row[1]), ['Job 7: running', 'Admission changed', 'Capacity changed']);
    assert.equal(rows[1][0], new Date(slow).toLocaleTimeString('en-GB'));
    assert.equal(rows[1][2], '2.5 s, late');
    assert.match(byId('event-summary').textContent,
      /^3 events since this page opened\. The slowest: Admission changed, 2\.5 s\. 1 came late, after more than 2 s\.$/);
    for (let n = 0; n < 60; n += 1) env.capacity({ agoS: 0.1 });
    assert.equal(tagged(byId('event-rows'), 'tr').length, 50);
    assert.match(byId('event-summary').textContent, /^The last 50 events\. The slowest: Capacity changed, 0\.1 s\.$/);
  });

test('the events say that they stopped with the live line, and that some are missing afterwards', async () => {
  const env = await console_();
  const summary = () => byId('event-summary').textContent;
  assert.equal(summary(), 'No event since this page opened.');
  env.socket.serverClose(4409);
  assert.equal(summary(), 'No event since this page opened. The live line is down, so none come now.');
  env.window.dispatchEvent(new FakeEvent('focus'));
  await env.connect();
  assert.equal(summary(), 'No event since this page opened. Those of the time without the live line are missing.');
  env.capacity({ agoS: 0.1 });
  assert.match(summary(), /^1 event since this page opened\..* Those of the time without the live line are missing\.$/);
});

test('a page whose live line never comes up says that no events come', async () => {
  const env = await console_({ live: false });
  assert.equal(byId('event-summary').textContent, 'No event since this page opened.');
  env.socket.serverClose(1006);
  assert.equal(byId('event-summary').textContent,
    'No event since this page opened. The live line is down, so none come now.');
});

test('an event after the page was left for the login stops nothing', async () => {
  const env = await console_();
  env.capacity({ agoS: 0.1 });
  env.document.body.replaceChildren();
  env.capacity({ agoS: 0.1 });
});

test('the list of alerts is no event, and an event without a time is left out', async () => {
  const env = await console_();
  env.say('staff', LIST(2, [ALERT(1, 'holds')]));
  env.say('system', { type: 'capacity', resources: [], at: 'soon' });
  assert.deepEqual(delays(), []);
});

// --- 41: quiet, and the title -----------------------------------------------------------------------------------------

test('no alert is one quiet line, and it claims no more than the list knows', async () => {
  const env = await console_();
  assert.equal(byId('alerts-quiet').textContent, `No alerts since the server started at ${HM(AT(7200))}.`);
  assert.equal(byId('alerts-quiet').hidden, false);
  env.say('staff', LIST(2, [ALERT(1, 'holds')]));
  assert.equal(byId('alerts-quiet').hidden, true);
  await console_({ list: LIST(1, [], { started_at: AT(3 * 86400) }) });
  assert.equal(byId('alerts-quiet').textContent, 'No alerts in the last 24 hours.');  // older ones have left the list
});

test("the tab's title counts the alerts that hold", async () => {
  const env = await console_();
  assert.equal(env.document.title, 'Console');
  env.say('staff', LIST(2, [ALERT(1, 'holds'), ALERT(2, 'holds'), ALERT(3, 'over')]));
  assert.equal(env.document.title, '(2) Console');
  env.document.setVisibility('hidden');
  env.say('staff', LIST(3, [ALERT(1, 'holds'), ALERT(2, 'over')]));
  assert.equal(env.document.title, '(1) Console');  // hidden, but the live line keeps it current
});

test("a hidden page whose server's PC is gone, or that the browser freezes, says paused", async () => {
  const env = await console_({ list: LIST(1, [ALERT(1, 'holds')]) });
  env.document.setVisibility('hidden');
  await env.clock.advance(300000);
  assert.equal(env.document.title, '(1) Console');  // the pings come
  env.document.dispatchEvent(new FakeEvent('freeze'));
  assert.equal(env.document.title, '(paused) Console');
  env.document.dispatchEvent(new FakeEvent('resume'));
  assert.equal(env.document.title, '(1) Console');
  env.gone = true;
  await env.clock.advance(60000);
  assert.equal(env.document.title, '(paused) Console');
});

test("the title says paused when nothing keeps it current: hidden and without the live line", async () => {
  const env = await console_({ list: LIST(1, [ALERT(1, 'holds')]) });
  env.socket.serverClose(4409);
  assert.equal(env.document.title, '(1) Console');  // visible: the reads go on
  env.document.setVisibility('hidden');
  assert.equal(env.document.title, '(paused) Console');
  env.document.setVisibility('visible');
  assert.equal(env.document.title, '(1) Console');
  await env.connect();
  env.document.setVisibility('hidden');
  assert.equal(env.document.title, '(1) Console');
  env.socket.serverClose(1006);
  assert.equal(env.document.title, '(paused) Console');
  await env.clock.advance(8000);
  await env.connect();
  assert.equal(env.document.title, '(1) Console');
});
