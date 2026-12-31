// The pages' one door to the server (D-294, D-295): every request goes through api(); the token lives in this tab's
// sessionStorage, written, read and cleared only here, and leaves the page only in the Authorization header (and in
// the hub's auth message, live.js); runtime holds the timers and the dice, which tests/web/js replaces.
import { saveFile } from './dom.js';

export const runtime = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id),
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: (id) => globalThis.clearInterval(id),
  now: () => Date.now(),
  steady: () => performance.now(),  // for measuring: nobody can set it, and it counts from a time of its own
  random: () => Math.random(),
};

const TOKEN = 'token';
const LOGIN = '/';
const SAVED_S = 60;  // a downloaded file's memory is kept this long for the browser to save it (a proposal)
const RETRY_JITTER_S = 0.5;  // every automatic retry waits Retry-After plus uniform(0, 0.5) s (D-295)
const SECONDS = /^[0-9]+$/;

export function token() {
  return sessionStorage.getItem(TOKEN);
}

export function keepToken(value) {
  sessionStorage.setItem(TOKEN, value);
}

export function dropToken() {
  sessionStorage.removeItem(TOKEN);
}

export function onLoginPage() {
  return location.pathname === LOGIN || location.pathname === '/index.html';
}

// The token cleared and the login opened, unless this is the login page. The page is emptied first: a browser keeps a
// page it left in its memory and shows it as it was at Back (D-310).
export function toLogin() {
  dropToken();
  if (onLoginPage()) return;
  document.body.replaceChildren();
  location.assign(LOGIN);
}

// After login: administrators the console, faculty the job log, students and any role to come the playground (D-328).
export function landing(role) {
  if (role === 'administrator') return '/admin.html';
  return role === 'faculty' ? '/jobs.html' : '/playground.html';
}

// Retry-After's whole seconds, or null when absent or unreadable (an HTTP date included).
export function retryAfter(value) {
  if (value === null || value === undefined) return null;
  const text = String(value).trim();
  if (!SECONDS.test(text)) return null;
  const seconds = Number(text);
  return Number.isSafeInteger(seconds) ? seconds : null;
}

export function retryWaitMs(seconds) {
  return Math.round((seconds + RETRY_JITTER_S * runtime.random()) * 1000);
}

// One request: {status, data, retryAfterS}. status 0 when the server did not answer; data null for a body that is
// not JSON, never shown as markup. A 401 clears the token and opens the login when the tab still holds what the request
// carried (D-310): no token at all included, but never a newer one than the answer is about.
// waitS: the longest wait for the whole answer; after it the request is broken off and is status 0. Without it a server
// whose PC is gone leaves a request open for as long as the browser likes.
export function api(path, { waitS = null, ...options } = {}) {
  if (waitS === null) return request(path, options);
  const end = new AbortController();
  return new Promise((resolve) => {
    const timer = runtime.setTimeout(() => {
      end.abort();
      resolve({ status: 0, data: null, retryAfterS: null });
    }, waitS * 1000);
    request(path, { ...options, signal: end.signal }).then((done) => {
      runtime.clearTimeout(timer);
      resolve(done);
    });
  });
}

// One file: the answer to GET path saved whole as name, data null; any other answer, and one that broke off, saves
// nothing and comes back as api()'s. The token goes in the header as always, never in a link's address (D-326). A file
// that arrives once the login that asked for it has ended is not saved, and is a 401 like any other: the PCs are shared.
export async function download(path, name) {
  const asker = token();
  const done = await request(path, { file: true });
  if (done.file === undefined) return done;
  if (token() !== asker) return { status: 401, data: null, retryAfterS: null };
  runtime.setTimeout(saveFile(done.file, name), SAVED_S * 1000);
  return { status: done.status, data: null, retryAfterS: done.retryAfterS };
}

async function request(path, { method = 'GET', json, form, raw, type, auth = true, file = false, signal }) {
  const headers = { Accept: 'application/json' };
  const held = auth ? token() : null;
  if (held !== null) headers.Authorization = `Bearer ${held}`;
  let body;
  if (json !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(json);
  } else if (form !== undefined) {
    body = form;  // the browser writes the multipart type and its boundary
  } else if (raw !== undefined) {
    headers['Content-Type'] = type;
    body = raw;  // a chosen file's bytes, sent as they are
  }
  let reply;
  try {
    reply = await fetch(path, { method, headers, body, cache: 'no-store', redirect: 'error', signal });
  } catch {
    return { status: 0, data: null, retryAfterS: null };
  }
  if (file && reply.status === 200) {
    try {
      return { status: 200, file: await reply.blob(), retryAfterS: null };
    } catch {
      return { status: 0, data: null, retryAfterS: null };  // broken off on the way: no part of a file is saved
    }
  }
  let data = null;
  try {
    const text = await reply.text();
    data = text === '' ? null : JSON.parse(text);
  } catch {
    data = null;
  }
  if (reply.status === 401 && auth && token() === held) toLogin();
  return { status: reply.status, data, retryAfterS: retryAfter(reply.headers.get('Retry-After')) };
}
