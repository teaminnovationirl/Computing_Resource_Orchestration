// The frame of every page after login (D-293): GET /api/me first (no token, no request: the login, D-294), then the
// header (the pages, the user and role as text, Log out), the one polite live status line, and main.
import { api, toLogin, token } from './api.js';
import { el, setText } from './dom.js';

const PAGES = [['playground', '/playground.html', 'Playground'], ['system', '/system.html', 'System monitor']];
const TONES = ['live', 'wait', 'error', 'info'];

export function statusLine() {
  const node = el('p', { id: 'status', class: 'status tone-info', role: 'status',
    aria: { live: 'polite', atomic: 'true' } });
  return {
    node,
    set(text, tone = 'info') {
      setText(node, text);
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

// {me, main, status} once GET /api/me answered, else null: no token or a 401 opened the login; any other answer is
// said in the status line.
export async function startPage(current) {
  const status = statusLine();
  if (token() === null) {
    toLogin();
    return null;
  }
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
  return { me: me.data, main, status };
}

function header(current, me) {
  const logout = el('button', { type: 'button', id: 'logout', class: 'quiet' }, 'Log out');
  logout.addEventListener('click', async () => {
    logout.disabled = true;
    const done = await api('/api/auth/logout', { method: 'POST' });
    if (done.status !== 401) toLogin();  // a 401 has done it already; any other answer: cleared all the same
  });
  const links = PAGES.map(([name, href, label]) => el('a', { href, aria: name === current ? { current: 'page' } : {} },
    label));
  return el('header', { class: 'site' },
    el('p', { class: 'wordmark' }, 'CROsystem'),
    el('nav', { aria: { label: 'Pages' } }, ...links),
    el('p', { class: 'who' }, el('span', { class: 'who-user', text: me.user_id }), ' ',
      el('span', { class: 'who-role', text: me.role })),
    logout);
}
