// The pages' one door to the server (D-294, D-295): every request goes through api(); the token lives in this tab's
// sessionStorage, written, read and cleared only here, and leaves the page only in the Authorization header (and in
// the hub's auth message, live.js); runtime holds the timers and the dice, which tests/web/js replaces.

export const runtime = {
  setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
  clearTimeout: (id) => globalThis.clearTimeout(id),
  setInterval: (fn, ms) => globalThis.setInterval(fn, ms),
  clearInterval: (id) => globalThis.clearInterval(id),
  now: () => Date.now(),
  random: () => Math.random(),
};

const TOKEN = 'token';
const LOGIN = '/';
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

// After login: students the playground, faculty and administrators the monitor (D-293).
export function landing(role) {
  return role === 'student' ? '/playground.html' : '/system.html';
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
export async function api(path, { method = 'GET', json, form, auth = true } = {}) {
  const headers = { Accept: 'application/json' };
  const held = auth ? token() : null;
  if (held !== null) headers.Authorization = `Bearer ${held}`;
  let body;
  if (json !== undefined) {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(json);
  } else if (form !== undefined) {
    body = form;  // the browser writes the multipart type and its boundary
  }
  let reply;
  try {
    reply = await fetch(path, { method, headers, body, cache: 'no-store', redirect: 'error' });
  } catch {
    return { status: 0, data: null, retryAfterS: null };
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
