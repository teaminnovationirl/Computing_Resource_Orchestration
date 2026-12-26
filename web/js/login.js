// The login page (D-293, D-294, D-297; D-226): a token the server still takes goes straight to the landing page; a
// login keeps the token in this tab and lands by role; a 401 is said as the server words it, a 400 beside its field;
// form.js sends again what a busy server put off. Under the form the way to a first password, and to the setup while the
// server has no administrator (C-6). A browser keeps this page in its memory for Back (D-310): a good login empties the
// password, and a page shown again from there is loaded again.
import { api, keepToken, landing, token } from './api.js';
import { el } from './dom.js';
import { fieldsOf, sendingForm } from './form.js';
import { frame, reloadWhenRestored } from './page.js';

export async function start() {
  const { main, status } = frame('login');
  const fields = fieldsOf([{ name: 'user_id', label: 'User ID', autocomplete: 'username' },
    { name: 'password', label: 'Password', type: 'password', autocomplete: 'current-password' }]);
  const { user_id: user, password } = fields.inputs;
  const form = sendingForm({ id: 'login', label: 'Log in', fields, status,
    ask: () => api('/api/auth/login', { method: 'POST', auth: false,
      json: { user_id: user.value, password: password.value } }),
    good(done) {
      if (done.status !== 200 || typeof done.data?.token !== 'string') return false;
      keepToken(done.data.token);
      password.value = '';
      location.assign(landing(done.data.role));
      return true;
    } });
  const setup = el('p', { hidden: true }, 'This server has no administrator yet. ',
    el('a', { href: '/setup.html' }, 'Set it up'));
  main.append(el('h1', {}, 'Log in'), el('p', { class: 'lead' }, 'Concurrent resource orchestration with an online judge'),
    form, el('div', { class: 'beside' }, el('p', {}, 'First time here? ',
      el('a', { href: '/signup.html' }, 'Set your password')), setup));

  reloadWhenRestored(() => true);
  user.focus();  // before the waits below, never while the user types
  api('/api/setup', { auth: false }).then((done) => { setup.hidden = done.data?.needed !== true; });
  if (token() !== null) {
    const me = await api('/api/me');  // a 401 clears the token here and the form stays
    if (me.status === 200 && typeof me.data?.role === 'string') location.assign(landing(me.data.role));
  }
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
