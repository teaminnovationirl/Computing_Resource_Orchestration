// The frame of every page after login (D-293): GET /api/me first (no token, no request: the login, D-294), then the
// header (the pages of the user's role, the user's name, which leads to the account, and role as text, Log out), the one
// polite live status line, and main. frame() is what the pages before a login have of it. Which pages a role sees is a convenience: the server's routes decide what it may read (PRODUCT_SPEC section 19).
import { api, dropToken, landing, runtime, toLogin, token } from './api.js';
import { el, put } from './dom.js';

export const ADMINISTRATORS = ['administrator'];
export const STAFF = ['faculty', 'administrator'];
const PAGES = [  // name, path, label, and the roles that have it in their menu: null is everyone (D-328)
  ['admin', '/admin.html', 'Console', ADMINISTRATORS], ['people', '/people.html', 'People', ADMINISTRATORS],
  ['classes', '/classes.html', 'Classes', STAFF], ['jobs', '/jobs.html', 'Job log', STAFF],
  ['playground', '/playground.html', 'Playground', null], ['system', '/system.html', 'System monitor', null]];
const TONES = ['live', 'wait', 'error', 'info'];
const LOGOUT_WAIT_S = 5;  // Log out's longest wait for its answer (a proposal); the login opens after it all the same

export function statusLine() {
  const node = el('p', { id: 'status', class: 'status tone-info', role: 'status',
    aria: { live: 'polite', atomic: 'true' } });
  return {
    node,
    set(text, tone = 'info') {
      put(node, text);
      for (const name of TONES) node.classList.toggle(`tone-${name}`, name === tone);
    },
  };
}

// The status line's words for connectLive's onStatus (D-296): [text, tone].
export function liveText(status, detail) {
  switch (status) {
    case 'live':
      return ['Live', 'live'];
    case 'reconnecting':
      return [`Live updates lost. Trying again in ${detail} s.`, 'wait'];
    case 'replaced':
      return ['Paused: this account opened a newer page. Come back to this one to resume.', 'wait'];
    case 'refused':
      return [`Live updates for ${detail} were refused.`, 'error'];
    case 'signed-out':
      return ['Signed out.', 'error'];
    default:
      return ['Connecting to live updates.', 'info'];
  }
}

// At Back a browser shows a page it kept in its memory as it was, its scripts not run again (D-310): when stale() says
// so, the page is emptied and loaded again.
export function reloadWhenRestored(stale) {
  window.addEventListener('pageshow', (event) => {
    if (!event.persisted || !stale()) return;
    document.body.replaceChildren();
    location.reload();
  });
}

// leave() when the page is left, before the browser may keep it in its memory: for what no page may hold there, a password
// or a code (D-310).
export function whenLeft(leave) {
  window.addEventListener('pagehide', leave);
}

// {main, status} of a page before any login: the header has the system's name alone.
export function frame(current) {
  const status = statusLine();
  const main = el('main', { id: 'main', class: `page page-${current}` });
  document.body.replaceChildren(el('header', { class: 'site' }, el('p', { class: 'wordmark' }, 'CROsystem')), status.node, main);
  return { main, status };
}

// {me, main, status} once GET /api/me answered, else null: no token or a 401 opened the login; any other answer is
// said in the status line; a user whose role is not in roles is told whom the page is for.
export async function startPage(current, roles = null) {
  const status = statusLine();
  const held = token();
  if (held === null) {
    toLogin();
    return null;
  }
  reloadWhenRestored(() => token() !== held);  // logged out since, or another login
  const me = await api('/api/me');
  if (me.status !== 200 || me.data === null || typeof me.data !== 'object') {
    if (me.status !== 401) {
      document.body.replaceChildren(status.node);
      status.set(me.status === 0 ? 'The server did not answer. Reload the page to try again.'
        : (typeof me.data?.error === 'string' ? me.data.error : `The server answered ${me.status}.`), 'error');
    }
    return null;
  }
  const main = el('main', { id: 'main', class: `page page-${current}` });
  document.body.replaceChildren(header(current, me.data), status.node, main);
  if (roles !== null && !roles.includes(me.data.role)) {
    const own = landing(me.data.role);
    main.append(
      el('h1', {}, `This page is for ${roles.includes('faculty') ? 'faculty and administrators' : 'administrators'}`),
      el('p', {}, `You are logged in as ${me.data.user_id}, ${me.data.role}.`),
      el('p', {}, el('a', { href: own }, `Go to ${PAGES.find(([, href]) => href === own)[2]}`)));
    return null;
  }
  return { me: me.data, main, status };
}

function header(current, me) {
  const logout = el('button', { type: 'button', id: 'logout', class: 'quiet' }, 'Log out');
  logout.addEventListener('click', async () => {
    logout.disabled = true;
    const late = new Promise((resolve) => { runtime.setTimeout(resolve, LOGOUT_WAIT_S * 1000); });
    const leaving = api('/api/auth/logout', { method: 'POST' });  // its header holds the token already
    dropToken();  // at once: what arrives from here on, a file being built included, belongs to no login (D-342)
    await Promise.race([leaving, late]);
    if (document.body.contains(logout)) toLogin();  // whatever the answer, or none, unless a 401 or 4401 has done it
  });
  const links = PAGES.filter(([, , , roles]) => roles === null || roles.includes(me.role))
    .map(([name, href, label]) => el('a', { href, aria: name === current ? { current: 'page' } : {} }, label));
  return el('header', { class: 'site' },
    el('p', { class: 'wordmark' }, 'CROsystem'),
    el('nav', { aria: { label: 'Pages' } }, ...links),
    el('p', { class: 'who' }, el('a', { class: 'who-user', href: '/account.html', text: me.name ?? me.user_id,
      aria: current === 'account' ? { current: 'page' } : {} }), ' ', el('span', { class: 'who-role', text: me.role })),
    logout);
}
