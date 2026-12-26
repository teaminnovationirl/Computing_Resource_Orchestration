// One's own account (C-6; E4-10): who is logged in, and a new password. It asks for the old one and ends the user's other
// logins, but not this one, which the page says: the lab's PCs are shared. No password stays in the page (D-310).
import { api } from './api.js';
import { el } from './dom.js';
import { NOT_THE_SAME, fieldsOf, sendingForm } from './form.js';
import { startPage, whenLeft } from './page.js';

export async function start() {
  const page = await startPage('account');
  if (page === null) return null;
  const { me, main, status } = page;
  const fields = fieldsOf([
    { name: 'old_password', label: 'Password now', type: 'password', autocomplete: 'current-password' },
    { name: 'password', label: 'New password', type: 'password', autocomplete: 'new-password', hint: '8 characters or more.' },
    { name: 'again', label: 'New password again', type: 'password', autocomplete: 'new-password' }]);
  const { old_password: old, password, again } = fields.inputs;
  const forget = () => { for (const input of [old, password, again]) input.value = ''; };
  const form = sendingForm({ id: 'password', label: 'Change password', fields, status,
    own: () => (password.value === again.value ? null : ['again', NOT_THE_SAME]),
    ask: () => api('/api/me/password', { method: 'PUT', json: { old_password: old.value, password: password.value } }),
    good(done) {
      if (done.status === 401) return true;  // the login has ended: api() has emptied the page and opened the login
      if (done.status !== 204) return false;
      forget();
      status.set('Password changed. Your other logins have ended; this one goes on.', 'live');
      return true;
    } });
  main.append(el('h1', {}, 'Your account'),
    el('dl', { id: 'facts', class: 'facts' }, el('dt', {}, 'Name'),
      el('dd', {}, me.name ?? `not given yet: ${me.role === 'student' ? 'your teacher' : 'an administrator'} can add it`),
      el('dt', {}, 'User ID'), el('dd', {}, me.user_id), el('dt', {}, 'Role'), el('dd', {}, me.role)),
    el('section', { class: 'part', aria: { labelledby: 'password-title' } }, el('h2', { id: 'password-title' }, 'Change your password'),
      el('p', { class: 'words' }, 'A new password ends your other logins, on every PC and phone. It does not end this one: on a '
        + 'shared PC, log out when you leave.'), form));
  whenLeft(forget);
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
