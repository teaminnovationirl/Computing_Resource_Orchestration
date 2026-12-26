// The first password (C-6; E4-10, D-357, D-377): a USN, a code and a password of one's own. One field takes both codes: a
// class code has 8 characters and signs up, a personal code 12 and sets the password of the account it was made for. Who
// is on the class's list is logged in at once; anybody else waits for the teacher, and is told so. Nothing that was typed
// stays in the page once it is used or the page is left (D-310).
import { api, keepToken, landing } from './api.js';
import { el } from './dom.js';
import { NOT_THE_SAME, fieldsOf, sendingForm } from './form.js';
import { frame, reloadWhenRestored, whenLeft } from './page.js';

const CLASS_CODE = 8;
const PERSONAL_CODE = 12;
const WRONG_LENGTH = `a class code has ${CLASS_CODE} letters and digits, a personal code ${PERSONAL_CODE}`;

export async function start() {
  const { main, status } = frame('login');
  const fields = fieldsOf([
    { name: 'user_id', label: 'USN', autocomplete: 'username', hint: 'Teachers and administrators: your user ID.' },
    { name: 'code', label: 'Code', hint: 'The class code from the screen in your lab, or the personal code you were given.' },
    { name: 'password', label: 'New password', type: 'password', autocomplete: 'new-password', hint: '8 characters or more.' },
    { name: 'again', label: 'New password again', type: 'password', autocomplete: 'new-password' }]);
  const { user_id: user, code, password, again } = fields.inputs;
  const length = () => code.value.replace(/[-\s]/g, '').length;
  const forget = () => { for (const input of [code, password, again]) input.value = ''; };

  const form = sendingForm({ id: 'signup', label: 'Set password', fields, status, renamed: { class_code: 'code' },
    own() {
      if (length() !== CLASS_CODE && length() !== PERSONAL_CODE) return ['code', WRONG_LENGTH];
      return password.value === again.value ? null : ['again', NOT_THE_SAME];
    },
    ask: () => (length() === PERSONAL_CODE
      ? api('/api/auth/code', { method: 'POST', auth: false,
        json: { user_id: user.value, code: code.value, password: password.value } })
      : api('/api/auth/signup', { method: 'POST', auth: false,
        json: { user_id: user.value, class_code: code.value, password: password.value } })),
    good(done) {
      if (done.status !== 200 && done.status !== 201) return false;
      if (typeof done.data?.token === 'string') {
        keepToken(done.data.token);
        forget();
        location.assign(landing(done.data.role));
        return true;
      }
      if (done.data?.status !== 'waiting') return false;
      forget();
      const title = el('h1', { tabIndex: -1 }, 'Your teacher has to accept this account');
      main.replaceChildren(title,
        el('p', {}, `${done.data.user_id} is not on the class's list. Tell your teacher that you signed up.`),
        el('p', {}, 'Once you are accepted, log in with the password you just chose.'),
        el('p', {}, el('a', { href: '/' }, 'Go to Log in')));
      status.set('', 'info');
      title.focus();
      return true;
    } });
  main.append(el('h1', {}, 'Set your password'),
    el('p', { class: 'lead' }, 'For your first time here, or with a personal code after a forgotten password.'), form,
    el('div', { class: 'beside' }, el('p', {}, 'You have a password already? ', el('a', { href: '/' }, 'Log in'))));
  reloadWhenRestored(() => true);
  whenLeft(forget);
  user.focus();
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
