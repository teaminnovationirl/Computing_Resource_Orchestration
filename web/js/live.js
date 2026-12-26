// The page's live socket (D-296; SUMMARY's E4-4 notes, D-237, D-238): one socket at a time, on the page's own host;
// the auth message at open; at hello the retry count reset, each topic subscribed and onResync() called, since seq
// restarts at 1 on every socket; ping answered with pong; onResync() at a seq that is not the topic's last + 1.
// 4401 opens the login; 4409 (a newer page of the same user) waits until the user comes back to this page (D-310: it
// gets the focus, becomes visible, or is pressed or typed in, since the newer page may be on another device); every
// other close is retried after min(8, 0.5 x 2^n) x uniform(0.5, 1.0) s for retry n from 0 (the owner's Must 1).
// The server's now (C-1c) is told from sent_at, which every message has, against this page's steady clock: the message
// that came most promptly since the connection began is the nearest to the truth, so neither a wrong clock here nor a page
// that falls behind and stays there hides a delay. A sent_at behind the one before it is a step of the server's clock:
// the count starts anew. An answer over HTTP, which does not wait behind the live line's messages, sets a bound
// (notAfter): it takes back a smaller step and the slow drift between the two clocks.
// A server whose PC loses its power or its network sends no close, and the browser may take minutes to notice: SILENT_S
// without a message, while the hub pings every 20 s, is a close too.
import { runtime, toLogin, token } from './api.js';

export const BACKOFF_BASE_S = 0.5;
export const BACKOFF_CAP_S = 8;
const UNAUTHORIZED = 4401;
const REPLACED = 4409;
const SILENT = 0;  // no code of the hub's: closed() for a socket that says nothing
const CLOSING = 2;
const SILENT_S = 45;  // a proposal: two pings missed
const LOOK_S = 5;  // how often that is looked at
const STEP_MS = 500;  // a proposal: a smaller step back is left to notAfter()
const BACK = ['focus', 'pointerdown', 'keydown'];  // the window's events that bring a replaced page's user back

export function backoffMs(n, random) {
  return Math.round(Math.min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** n) * (0.5 + 0.5 * random) * 1000);
}

// An event's or a history row's `at` (Python's isoformat with an offset, up to 6 fraction digits) as microseconds
// since 1970, so two states compare to the microsecond (D-47); null when it is not one.
const AT = /^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})$/;

export function atMicros(at) {
  const parts = typeof at === 'string' ? AT.exec(at) : null;
  if (parts === null) return null;
  const ms = Date.parse(`${parts[1]}${parts[3]}`);
  return Number.isNaN(ms) ? null : ms * 1000 + Number((parts[2] ?? '').padEnd(6, '0'));
}

// onStatus(status, detail): 'connecting', 'live', 'reconnecting' (detail: seconds), 'replaced', 'refused' (detail:
// the topic) or 'signed-out'. Returns {close(), heardAgoS(), serverNow(), notAfter(at, asked)}: heardAgoS() is how long ago
// this connection brought its last message, or began, null without one; serverNow() is the server's time in
// ms since 1970, null before the first message; notAfter() takes a server time read at the earliest at asked, on
// runtime.steady().
export function connectLive({ topics = [], onEvent = () => {}, onResync = () => {}, onStatus = () => {} } = {}) {
  let socket = null;
  let timer = null;
  let watch = null;  // while there is a socket: looks for its silence
  let heardAt = 0;  // its last message, or its beginning, on runtime.steady()
  let retries = 0;
  let waiting = false;  // after 4409, until the user comes back
  let stopped = false;
  let last = new Map();  // topic: the last seq seen on this socket
  let ahead = null;  // the server's clock minus this page's steady one, in ms
  let sentAt = null;  // the last message's sent_at, in ms

  const back = () => {
    if (stopped || !waiting || document.visibilityState !== 'visible') return;
    waiting = false;
    connect();
  };

  function stop() {
    stopped = true;
    if (timer !== null) runtime.clearTimeout(timer);
    timer = null;
    unwatch();
    for (const type of BACK) window.removeEventListener(type, back);
    document.removeEventListener('visibilitychange', back);
    const ws = socket;
    socket = null;
    if (ws !== null && ws.readyState < CLOSING) ws.close(1000);
  }

  function unwatch() {
    if (watch !== null) runtime.clearInterval(watch);
    watch = null;
  }

  function connect() {
    if (stopped || socket !== null) return;
    const held = token();
    if (held === null) {
      stop();
      toLogin();
      return;
    }
    const scheme = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${scheme}//${location.host}/ws/events`);
    socket = ws;
    ahead = null;
    sentAt = null;
    heardAt = runtime.steady();
    watch = runtime.setInterval(() => {
      if (runtime.steady() - heardAt < SILENT_S * 1000) return;
      closed(SILENT);  // at once: the browser tells of a close() only once the other side has answered, or much later
      ws.close();
    }, LOOK_S * 1000);
    onStatus('connecting');
    ws.addEventListener('open', () => {
      if (socket === ws) ws.send(JSON.stringify({ type: 'auth', token: held }));
    });
    ws.addEventListener('message', (event) => {
      if (socket !== ws) return;
      heardAt = runtime.steady();
      receive(ws, event.data);
    });
    ws.addEventListener('close', (event) => {
      if (socket === ws) closed(event.code);
    });
  }

  function heard(at) {
    const micros = atMicros(at);
    if (micros === null) return;
    const ms = micros / 1000;
    const seen = ms - runtime.steady();
    if (ahead === null || ms < sentAt - STEP_MS || seen > ahead) ahead = seen;
    sentAt = ms;
  }

  function receive(ws, data) {
    let message;
    try {
      message = JSON.parse(data);
    } catch {
      return;
    }
    if (message === null || typeof message !== 'object') return;
    heard(message.sent_at);
    switch (message.type) {
      case 'hello':
        retries = 0;
        last = new Map();
        for (const topic of topics) ws.send(JSON.stringify({ type: 'subscribe', topic }));
        onStatus('live');
        onResync();
        return;
      case 'ping':
        ws.send(JSON.stringify({ type: 'pong' }));
        return;
      case 'subscribed':
        return;
      case 'refused':
        onStatus('refused', message.topic);
        return;
      default:
        if (typeof message.topic !== 'string' || !Number.isInteger(message.seq)) return;
    }
    const expected = (last.get(message.topic) ?? 0) + 1;
    last.set(message.topic, message.seq);
    if (message.seq !== expected) onResync();
    onEvent(message);
  }

  function closed(code) {
    socket = null;
    unwatch();
    if (stopped) return;
    if (code === UNAUTHORIZED) {
      stop();
      onStatus('signed-out');
      toLogin();
      return;
    }
    if (code === REPLACED) {
      waiting = true;
      onStatus('replaced');
      return;
    }
    const delay = backoffMs(retries, runtime.random());
    retries += 1;
    onStatus('reconnecting', Math.max(1, Math.ceil(delay / 1000)));
    timer = runtime.setTimeout(() => {
      timer = null;
      connect();
    }, delay);
  }

  for (const type of BACK) window.addEventListener(type, back);
  document.addEventListener('visibilitychange', back);
  connect();
  return {
    close: stop,
    heardAgoS: () => (socket === null ? null : (runtime.steady() - heardAt) / 1000),
    serverNow: () => (ahead === null ? null : runtime.steady() + ahead),
    notAfter(at, asked) {
      const micros = atMicros(at);
      if (micros !== null && ahead !== null) ahead = Math.min(ahead, micros / 1000 - asked);
    },
  };
}
