// live.js (D-296; the owner's Must 1 of E4-4 and D-238): the socket on the page's own host, the auth message at open,
// subscribe and onResync at hello, pong, a seq gap, the backoff's bounds and cap over 12 retries with its reset at
// hello, 4401 to the login, 4409 waiting for its user (D-310: a press or a key too), every other close retried, each
// status with its detail, and one socket at a time.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, FakeSocket, install } from './fakes.mjs';
import { token } from '../../../web/js/api.js';
import { backoffMs, connectLive } from '../../../web/js/live.js';

function start(topics = ['system']) {
  const seen = { events: [], resyncs: 0, statuses: [] };
  const live = connectLive({
    topics,
    onEvent: (event) => seen.events.push(event),
    onResync: () => { seen.resyncs += 1; },
    onStatus: (status, detail) => seen.statuses.push([status, detail]),
  });
  return { live, seen };
}

const open = (env) => env.sockets.filter((s) => s.readyState !== FakeSocket.CLOSED).length;
const event = (topic, seq, more = {}) => ({ topic, seq, sent_at: '2026-12-10T10:00:00+00:00', ...more });

test("the socket opens on the page's own host, wss: under https, and sends the auth message at open", async () => {
  const env = install({ path: '/system.html', token: 'tok' });
  start();
  assert.equal(env.sockets.length, 1);
  assert.equal(env.socket.url, 'ws://127.0.0.1:8000/ws/events');
  assert.deepEqual(env.socket.sent, []);
  env.socket.open();
  assert.deepEqual(env.socket.sent, [{ type: 'auth', token: 'tok' }]);
  const secure = install({ path: '/system.html', protocol: 'https:', token: 'tok' });
  start();
  assert.equal(secure.socket.url, 'wss://127.0.0.1:8000/ws/events');
});

test('at hello it subscribes each topic, says live and calls onResync', async () => {
  const env = install({ path: '/system.html', token: 'tok' });
  const { seen } = start(['system']);
  env.socket.open();
  env.socket.hello(['user:u1', 'staff'], 'administrator');
  assert.deepEqual(env.socket.sent.slice(1), [{ type: 'subscribe', topic: 'system' }]);
  assert.equal(seen.resyncs, 1);
  assert.deepEqual(seen.statuses.at(-1), ['live', undefined]);
  const none = install({ path: '/playground.html', token: 'tok' });
  start([]);
  none.socket.open();
  none.socket.hello();
  assert.deepEqual(none.socket.sent, [{ type: 'auth', token: 'tok' }]);
});

test('a ping is answered with a pong', async () => {
  const env = install({ path: '/playground.html', token: 'tok' });
  start([]);
  env.socket.open();
  env.socket.hello();
  env.socket.receive({ sent_at: '2026-12-10T10:00:00+00:00', type: 'ping' });
  assert.deepEqual(env.socket.sent.at(-1), { type: 'pong' });
});

test("events reach the page; a seq that is not the topic's last + 1 calls onResync, each topic apart", async () => {
  const env = install({ path: '/system.html', token: 'tok' });
  const { seen } = start(['system']);
  env.socket.open();
  env.socket.hello();
  env.socket.receive(event('system', 1, { type: 'capacity' }));
  env.socket.receive(event('system', 2, { type: 'admission' }));
  env.socket.receive(event('user:u1', 1, { type: 'job_state' }));
  assert.equal(seen.resyncs, 1);
  env.socket.receive(event('system', 4, { type: 'capacity' }));
  assert.equal(seen.resyncs, 2);
  env.socket.receive(event('system', 5, { type: 'capacity' }));
  env.socket.receive(event('user:u1', 3, { type: 'job_state' }));
  assert.equal(seen.resyncs, 3);
  assert.deepEqual(seen.events.map((e) => [e.topic, e.seq]),
    [['system', 1], ['system', 2], ['user:u1', 1], ['system', 4], ['system', 5], ['user:u1', 3]]);
  env.socket.receive('not json {');
  assert.equal(seen.events.length, 6);
});

test("a new socket starts each topic's seq again: its first event is no gap", async () => {
  const env = install({ path: '/system.html', token: 'tok', random: 0 });
  const { seen } = start(['system']);
  env.socket.open();
  env.socket.hello();
  for (const seq of [1, 2, 3]) env.socket.receive(event('system', seq));
  assert.equal(seen.resyncs, 1);
  env.socket.serverClose(1006);
  await env.clock.advance(250);
  env.socket.open();
  env.socket.hello();
  env.socket.receive(event('system', 1));
  assert.equal(seen.resyncs, 2);  // at hello, and not again
});

test('a refused topic is told to the page by its name', () => {
  const env = install({ path: '/system.html', token: 'tok' });
  const { seen } = start(['system']);
  env.socket.open();
  env.socket.hello();
  env.socket.receive({ sent_at: '2026-12-10T10:00:00+00:00', type: 'refused', topic: 'system', id: null });
  assert.deepEqual(seen.statuses.at(-1), ['refused', 'system']);
  assert.equal(seen.events.length, 0);
});

test('every retry waits min(8, 0.5 x 2^n) x uniform(0.5, 1.0) s, the cap holds over 12 retries, hello resets n',
  async () => {
    for (const random of [0, 0.999999]) {
      const env = install({ path: '/system.html', token: 'tok', random });
      const { seen } = start();
      for (let n = 0; n < 12; n += 1) {
        env.socket.serverClose(1006);
        const cap = Math.min(8, 0.5 * 2 ** n) * 1000;
        const delay = env.clock.delays.at(-1);
        assert.ok(delay >= cap * 0.5 && delay <= cap, `retry ${n}: ${delay} ms outside [${cap * 0.5}, ${cap}]`);
        assert.equal(delay, backoffMs(n, random));
        assert.deepEqual(seen.statuses.at(-1), ['reconnecting', Math.max(1, Math.ceil(delay / 1000))]);
        assert.equal(env.sockets.length, n + 1);
        await env.clock.advance(delay - 1);
        assert.equal(env.sockets.length, n + 1, `retry ${n} came early`);
        await env.clock.advance(1);
        assert.equal(env.sockets.length, n + 2);
      }
      assert.equal(env.clock.delays.at(-1), backoffMs(11, random));
      assert.ok(env.clock.delays.at(-1) <= 8000);
      env.socket.open();
      env.socket.hello();
      env.socket.serverClose(1011);
      assert.equal(env.clock.delays.at(-1), backoffMs(0, random));
    }
    assert.equal(backoffMs(0, 0), 250);
    assert.equal(backoffMs(4, 0), 4000);
    assert.equal(backoffMs(5, 0), 4000);
    assert.equal(backoffMs(20, 1), 8000);
  });

test('4401 clears the token and opens the login, and nothing retries', async () => {
  const env = install({ path: '/system.html', token: 'tok' });
  start();
  env.socket.open();
  env.socket.serverClose(4401);
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, ['/']);
  await env.clock.advance(60000);
  assert.equal(env.sockets.length, 1);
});

test('4409 waits for its user: no retry by time; focus or the page becoming visible reconnects once', async () => {
  const env = install({ path: '/system.html', token: 'tok' });
  const { seen } = start();
  env.socket.open();
  env.socket.hello();
  env.socket.serverClose(4409);
  assert.equal(seen.statuses.at(-1)[0], 'replaced');
  await env.clock.advance(60000);
  assert.equal(env.sockets.length, 1);
  env.window.dispatchEvent(new FakeEvent('focus'));
  env.window.dispatchEvent(new FakeEvent('focus'));
  assert.equal(env.sockets.length, 2);
  env.socket.open();
  env.socket.hello();
  assert.equal(seen.resyncs, 2);
  env.socket.serverClose(4409);
  env.document.setVisibility('hidden');
  assert.equal(env.sockets.length, 2);
  env.document.setVisibility('visible');
  assert.equal(env.sockets.length, 3);
  env.window.dispatchEvent(new FakeEvent('focus'));
  assert.equal(env.sockets.length, 3);
});

test('a replaced page that kept the focus resumes at its next press or key, once', async () => {
  for (const type of ['pointerdown', 'keydown']) {  // the fourth page opened on a phone: no focus event comes
    const env = install({ path: '/system.html', token: 'tok' });
    start();
    env.socket.open();
    env.socket.hello();
    env.window.dispatchEvent(new FakeEvent(type));
    assert.equal(env.sockets.length, 1, `${type} on a live page`);
    env.socket.serverClose(4409);
    await env.clock.advance(60000);
    assert.equal(env.sockets.length, 1, type);
    env.window.dispatchEvent(new FakeEvent(type));
    env.window.dispatchEvent(new FakeEvent(type));
    assert.equal(env.sockets.length, 2, type);
  }
});

test('every other close is retried with backoff', async () => {
  for (const code of [4408, 4429, 1001, 1011, 1013, 1006, 1008, 1009]) {
    const env = install({ path: '/system.html', token: 'tok' });
    const { seen } = start();
    env.socket.open();
    env.socket.hello();
    env.socket.serverClose(code);
    assert.equal(env.clock.pending, 1, String(code));
    assert.equal(seen.statuses.at(-1)[0], 'reconnecting', String(code));
    await env.clock.advance(8000);
    assert.equal(env.sockets.length, 2, String(code));
  }
});

test('a socket without a message for 45 s is given up: a server whose PC is gone sends no close', async () => {
  const env = install({ path: '/system.html', token: 't' });
  const { seen } = start();
  env.socket.open();
  env.socket.hello();
  for (let n = 0; n < 10; n += 1) {  // the hub pings every 20 s, and that is enough
    await env.clock.advance(20000);
    env.socket.receive({ type: 'ping' });
  }
  assert.equal(env.sockets.length, 1);
  await env.clock.advance(44000);
  assert.equal(env.sockets.length, 1);
  await env.clock.advance(6000);
  assert.equal(seen.statuses.some(([status]) => status === 'reconnecting'), true);
  assert.equal(env.sockets[0].closedBy, 'page');
  await env.clock.advance(1000);
  assert.equal(env.sockets.length, 2);
  await env.clock.advance(120000);  // each new one that gets no answer is given up as well, one at a time
  assert.equal(open(env) <= 1, true);
  assert.equal(env.sockets.length >= 3, true);
});

test('100 failures make 101 sockets, never two open at once', async () => {
  const env = install({ path: '/system.html', token: 'tok', random: 0.999999 });
  start();
  for (let i = 0; i < 100; i += 1) {
    assert.ok(open(env) <= 1);
    env.socket.serverClose(1006);
    assert.equal(open(env), 0);
    await env.clock.advance(8000);
    assert.ok(open(env) <= 1);
  }
  assert.equal(env.sockets.length, 101);
});

test('close() ends it: the socket closes and nothing reconnects, not even a 4409 wait', async () => {
  const env = install({ path: '/system.html', token: 'tok' });
  const { live } = start();
  env.socket.open();
  env.socket.hello();
  env.socket.serverClose(4409);
  live.close();
  for (const type of ['focus', 'pointerdown', 'keydown']) env.window.dispatchEvent(new FakeEvent(type));
  await env.clock.advance(60000);
  assert.equal(env.sockets.length, 1);
  const again = install({ path: '/system.html', token: 'tok' });
  const second = start();
  again.socket.open();
  second.live.close();
  await again.clock.advance(60000);
  assert.equal(again.sockets.length, 1);
  assert.equal(again.socket.closedBy, 'page');
});

test('a page without a token goes to the login and opens no socket', () => {
  const env = install({ path: '/system.html' });
  start();
  assert.equal(env.sockets.length, 0);
  assert.deepEqual(env.location.visits, ['/']);
});
