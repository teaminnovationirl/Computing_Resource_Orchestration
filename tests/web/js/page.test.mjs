// dom.js and page.js (D-292, D-293, D-294, D-310): the one element builder makes text only and refuses on*, style,
// every attribute that loads or opens something and any href but a same-site path; the page's header names the user
// and role as text and marks the current page; one polite live status line; Log out posts, then clears the token
// whatever the answer, or with none after 5 s; a page the browser restores from its memory for another login is
// loaded again; no token, no request; the menu by role, and a page for other roles.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, find, flush, install, tagged } from './fakes.mjs';
import { api, dropToken, keepToken, token } from '../../../web/js/api.js';
import { attr, el, setText } from '../../../web/js/dom.js';
import { liveText, startPage, statusLine, whenLeft } from '../../../web/js/page.js';

const ME = { sitting: null, server_now: '2026-12-10T10:00:00+00:00' };

test('el makes text children only, even of text that looks like markup', () => {
  const env = install();
  const hostile = '<img src=x onerror=alert(1)>';
  const before = env.document.created;
  const node = el('p', { class: 'x', id: 'p1' }, hostile, el('span', { text: hostile }), null, false);
  assert.equal(env.document.created - before, 2);
  assert.equal(node.textContent, hostile + hostile);
  assert.equal(node.children.length, 1);
  assert.equal(node.className, 'x');
  assert.equal(node.id, 'p1');
  setText(node, '</p><b>bold</b>');
  assert.equal(node.textContent, '</p><b>bold</b>');
  assert.equal(node.children.length, 0);
  setText(node, null);
  assert.equal(node.textContent, '');
});

test('el and attr refuse on* and style, and any href but a path of this site', () => {
  install();
  assert.throws(() => el('p', { onclick: 'alert(1)' }));
  assert.throws(() => el('p', { style: 'color: red' }));
  assert.throws(() => el('p', { unknown: 'x' }));
  assert.throws(() => attr(el('p'), 'onerror', 'alert(1)'));
  assert.throws(() => attr(el('p'), 'OnLoad', 'alert(1)'));
  assert.throws(() => attr(el('p'), 'style', 'color: red'));
  for (const name of ['href', 'SRC', 'srcdoc', 'srcset', 'action', 'formaction', 'data', 'xlink:href']) {
    assert.throws(() => attr(el('p'), name, '/system.html'), name);
    assert.throws(() => el('p', { attrs: { [name]: '/system.html' } }), name);
  }
  for (const href of ['javascript:alert(1)', 'https://example.com/', '//example.com/x', 'data:text/html,x']) {
    assert.throws(() => el('a', { href }), href);
  }
  const link = el('a', { href: '/system.html', aria: { current: 'page' } });
  assert.equal(link.href, '/system.html');
  assert.equal(link.getAttribute('aria-current'), 'page');
  let clicked = 0;
  const button = el('button', { type: 'button', on: { click: () => { clicked += 1; } } }, 'Go');
  button.click();
  assert.equal(clicked, 1);
});

test('the status line is one polite live region whose text and tone change', () => {
  install();
  const status = statusLine();
  assert.equal(status.node.id, 'status');
  assert.equal(status.node.getAttribute('role'), 'status');
  assert.equal(status.node.getAttribute('aria-live'), 'polite');
  status.set('Live', 'live');
  assert.equal(status.node.textContent, 'Live');
  assert.ok(status.node.classList.contains('tone-live'));
  status.set('<b>x</b>', 'error');
  assert.equal(status.node.textContent, '<b>x</b>');
  assert.ok(status.node.classList.contains('tone-error') && !status.node.classList.contains('tone-live'));
});

test("the live socket's words: live, reconnecting with its seconds, replaced waiting for the user, refused", () => {
  assert.deepEqual(liveText('live'), ['Live', 'live']);
  assert.equal(liveText('connecting')[1], 'info');
  assert.match(liveText('reconnecting', 4)[0], /4 s/);
  assert.equal(liveText('reconnecting', 4)[1], 'wait');
  assert.match(liveText('replaced')[0], /come back/i);
  assert.equal(liveText('replaced')[1], 'wait');
  assert.match(liveText('refused', '<b>system</b>')[0], /<b>system<\/b>/);
  assert.equal(liveText('refused', 'system')[1], 'error');
  assert.equal(liveText('signed-out')[1], 'error');
});

test('a page without a token goes to the login without asking the server', async () => {
  const env = install({ path: '/system.html' });
  assert.equal(await startPage('system'), null);
  assert.deepEqual(env.location.visits, ['/']);
  assert.equal(env.server.requests.length, 0);
});

test('the header names the user and role as text, marks the current page and offers Log out', async () => {
  const env = install({ path: '/playground.html', token: 't' });
  const hostile = '<img src=x onerror=alert(1)>';
  env.server.on('GET /api/me', [200, { user_id: hostile, role: 'student', ...ME }]);
  const page = await startPage('playground');
  assert.equal(page.me.user_id, hostile);
  assert.equal(page.me.role, 'student');
  const header = tagged(env.document.body, 'header')[0];
  assert.match(header.textContent, /<img src=x onerror=alert\(1\)>/);
  assert.match(header.textContent, /student/);
  assert.equal(tagged(env.document.body, 'img').length, 0);
  const links = tagged(header, 'a');
  assert.deepEqual(links.map((a) => [a.href, a.textContent, a.getAttribute('aria-current')]),
    [['/playground.html', 'Playground', 'page'], ['/system.html', 'System monitor', null],
      ['/account.html', hostile, null]]);
  assert.ok(byId('logout') && byId('status'));
  assert.ok(env.document.body.contains(page.main));
  assert.equal(page.main.tagName, 'MAIN');
});

test("the header has the user's name, the user ID where there is none, and leads to the account", async () => {
  for (const [name, shown] of [['Asha Rao', 'Asha Rao'], [null, '01FE24BCS034'], [undefined, '01FE24BCS034']]) {
    const env = install({ path: '/account.html', token: 't' });
    env.server.on('GET /api/me', [200, { user_id: '01FE24BCS034', name, role: 'student', ...ME }]);
    await startPage('account');
    const link = tagged(tagged(env.document.body, 'header')[0], 'a').at(-1);
    assert.deepEqual([link.textContent, link.href, link.getAttribute('aria-current')], [shown, '/account.html', 'page']);
  }
});

test('a page that holds a secret forgets it when it is left', async () => {
  const env = install({ path: '/account.html', token: 't' });
  let left = 0;
  whenLeft(() => { left += 1; });
  assert.equal(left, 0);
  env.window.dispatchEvent(new FakeEvent('pagehide', { persisted: true }));
  assert.equal(left, 1);
});

const menu = (env) => tagged(tagged(env.document.body, 'nav')[0], 'a').map((a) => [a.textContent, a.href]);
const EVERYONE = [['Playground', '/playground.html'], ['System monitor', '/system.html']];
const STAFF = [['Classes', '/classes.html'], ['Job log', '/jobs.html'], ...EVERYONE];
const MENUS = { student: EVERYONE, faculty: STAFF,
  administrator: [['Console', '/admin.html'], ['People', '/people.html'], ...STAFF],
  'a role to come': EVERYONE };

test("each role's menu has the pages it may use", async () => {
  for (const [role, wanted] of Object.entries(MENUS)) {
    const env = install({ path: '/system.html', token: 't' });
    env.server.on('GET /api/me', [200, { user_id: 'u', role, ...ME }]);
    assert.equal((await startPage('system')) === null, false, role);
    assert.deepEqual(menu(env), wanted, role);
  }
});

test("a page for other roles says whom it is for, with a link to the user's own, and asks nothing more", async () => {
  for (const [role, name, roles, whom, href, label] of [
    ['student', 'jobs', ['faculty', 'administrator'], 'faculty and administrators', '/playground.html', 'Playground'],
    ['student', 'admin', ['administrator'], 'administrators', '/playground.html', 'Playground'],
    ['faculty', 'admin', ['administrator'], 'administrators', '/jobs.html', 'Job log']]) {
    const env = install({ path: `/${name}.html`, token: 't' });
    env.server.on('GET /api/me', [200, { user_id: 'u1', role, ...ME }]);
    assert.equal(await startPage(name, roles), null);
    const main = tagged(env.document.body, 'main')[0];
    assert.match(main.textContent, new RegExp(`This page is for ${whom}`), role);
    assert.match(main.textContent, new RegExp(`u1, ${role}`), role);
    assert.deepEqual(tagged(main, 'a').map((a) => [a.href, a.textContent]), [[href, `Go to ${label}`]], role);
    assert.deepEqual(menu(env), MENUS[role], role);
    assert.equal(env.server.requests.length, 1);
    assert.deepEqual(env.location.visits, []);
  }
});

test('a page for its roles starts for each of them', async () => {
  for (const role of ['faculty', 'administrator']) {
    const env = install({ path: '/jobs.html', token: 't' });
    env.server.on('GET /api/me', [200, { user_id: 'u1', role, ...ME }]);
    const page = await startPage('jobs', ['faculty', 'administrator']);
    assert.equal(page.me.role, role);
    assert.equal(find(env.document.body, (n) => n.getAttribute('aria-current') === 'page').textContent, 'Job log');
  }
});

test('Log out posts, then clears the token whatever the answer and opens the login', async () => {
  for (const answer of [[204, ''], [500, { error: 'internal error' }], 'fail', [401, { error: 'login required' }]]) {
    const env = install({ path: '/system.html', token: 't' });
    env.server.on('GET /api/me', [200, { user_id: 'ADM001', role: 'administrator', ...ME }]);
    env.server.on('POST /api/auth/logout', answer);
    await startPage('system');
    byId('logout').click();
    await flush();
    const [sent] = env.server.sent('POST /api/auth/logout');
    assert.equal(sent.headers.authorization, 'Bearer t', String(answer));
    assert.equal(token(), null, String(answer));
    assert.deepEqual(env.location.visits, ['/'], String(answer));
    assert.equal(env.document.body.textContent, '', String(answer));
  }
});

test('Log out with no answer opens the login after 5 s, and a late answer changes nothing', async () => {
  const env = install({ path: '/system.html', token: 't' });
  env.server.on('GET /api/me', [200, { user_id: 'ADM001', role: 'administrator', ...ME }]);
  await startPage('system');
  byId('logout').click();
  assert.equal(token(), null);  // at once: what arrives from here on belongs to no login
  await env.clock.advance(4999);
  assert.deepEqual(env.location.visits, []);
  await env.clock.advance(1);
  assert.equal(token(), null);
  assert.deepEqual(env.location.visits, ['/']);
  env.server.pending('POST /api/auth/logout')[0].answer(401, { error: 'login required' });
  await flush();
  assert.deepEqual(env.location.visits, ['/']);
});

test('a read refused while Log out waits opens the login once', async () => {
  const env = install({ path: '/system.html', token: 't' });
  env.server.on('GET /api/me', [200, { user_id: 'ADM001', role: 'administrator', ...ME }]);
  env.server.on('GET /api/queue', [401, { error: 'login required' }]);
  await startPage('system');
  byId('logout').click();
  await api('/api/queue');
  assert.deepEqual(env.location.visits, ['/']);
  env.server.pending('POST /api/auth/logout')[0].answer(204, '');
  await flush();
  assert.deepEqual(env.location.visits, ['/']);
});

test("a page the browser restores from its memory is loaded again when the tab's login is another or gone",
  async () => {
    for (const change of [dropToken, () => keepToken('another')]) {
      const env = install({ path: '/system.html', token: 't' });
      env.server.on('GET /api/me', [200, { user_id: 'ADM001', role: 'administrator', ...ME }]);
      await startPage('system');
      env.window.dispatchEvent(new FakeEvent('pageshow', { persisted: false }));  // its first show
      env.window.dispatchEvent(new FakeEvent('pageshow', { persisted: true }));  // Back within one login: kept
      assert.equal(env.location.reloads, 0);
      assert.match(env.document.body.textContent, /ADM001/);
      change();
      env.window.dispatchEvent(new FakeEvent('pageshow', { persisted: true }));
      assert.equal(env.location.reloads, 1);
      assert.equal(env.document.body.textContent, '');
    }
  });

test('a /api/me the server does not answer is said in the status line', async () => {
  const env = install({ path: '/system.html', token: 't' });
  env.server.on('GET /api/me', 'fail');
  assert.equal(await startPage('system'), null);
  assert.match(byId('status').textContent, /did not answer/);
  assert.deepEqual(env.location.visits, []);
  assert.equal(token(), 't');
  assert.equal(find(env.document.body, (n) => n.tagName === 'HEADER') === null, true);
});
