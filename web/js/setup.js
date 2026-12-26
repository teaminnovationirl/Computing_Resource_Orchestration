// The setup of a new server (C-6; E4-10, D-377): the code from the server's own window makes its first administrator. A
// server that has one says so. Nothing that was typed stays in the page once it is used or the page is left (D-310).
import { api, keepToken, landing } from './api.js';
import { el } from './dom.js';
import { NOT_THE_SAME, fieldsOf, sendingForm } from './form.js';
import { frame, reloadWhenRestored, whenLeft } from './page.js';

export async function start() {
  const { main, status } = frame('login');
  reloadWhenRestored(() => true);
  const asked = await api('/api/setup', { auth: false });
  if (typeof asked.data?.needed !== 'boolean') {
    main.append(el('h1', {}, 'Set up this server'));
    status.set(asked.status === 0 ? 'The server did not answer. Reload the page to try again.'
      : `The server answered ${asked.status}. Reload the page to try again.`, 'error');
    return;
  }
  if (!asked.data.needed) {
    main.append(el('h1', {}, 'This server is set up'),
      el('p', {}, 'It has an administrator already. Ask them for an account, or log in with yours.'),
      el('p', {}, el('a', { href: '/' }, 'Go to Log in')));
    return;
  }
  const fields = fieldsOf([
    { name: 'code', label: 'Setup code', hint: "It is in the server's own window, and new each time the server starts." },
    { name: 'user_id', label: 'Your user ID', autocomplete: 'username', hint: 'You log in with it. It cannot be changed later.' },
    { name: 'name', label: 'Your name', autocomplete: 'name' },
    { name: 'password', label: 'Password', type: 'password', autocomplete: 'new-password', hint: '8 characters or more.' },
    { name: 'again', label: 'Password again', type: 'password', autocomplete: 'new-password' }]);
  const { code, user_id: user, name, password, again } = fields.inputs;
  const forget = () => { for (const input of [code, password, again]) input.value = ''; };
  const form = sendingForm({ id: 'setup', label: 'Set up the server', fields, status,
    own: () => (password.value === again.value ? null : ['again', NOT_THE_SAME]),
    ask: () => api('/api/setup', { method: 'POST', auth: false,
      json: { code: code.value, user_id: user.value, name: name.value, password: password.value } }),
    good(done) {
      if (done.status !== 201 || typeof done.data?.token !== 'string') return false;
      keepToken(done.data.token);
      forget();
      location.assign(landing(done.data.role));
      return true;
    } });
  main.append(el('h1', {}, 'Set up this server'),
    el('p', { class: 'lead' }, 'It has no administrator yet. You become the first one, and make the other accounts.'), form);
  whenLeft(forget);
  code.focus();
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
