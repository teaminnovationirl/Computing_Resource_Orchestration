// The login page (D-293, D-294, D-297; D-226): a token the server still takes goes straight to the landing page; a
// login keeps the token in this tab and lands by role; a 401 is said as the server words it, a 400 beside its field;
// a 429 is retried after its Retry-After with the seconds left shown, until the user types or presses Log in.
import { api, keepToken, landing, retryWaitMs, runtime, token } from './api.js';
import { attr, el, setText } from './dom.js';
import { statusLine } from './page.js';

const FIELDS = [['user_id', 'User ID', 'text', 'username'], ['password', 'Password', 'password', 'current-password']];

export async function start() {
  const status = statusLine();
  const inputs = {};
  const errors = {};
  const rows = FIELDS.map(([name, label, type, autocomplete]) => {
    inputs[name] = el('input', { id: name, name, type, autocomplete, spellcheck: false,
      aria: { describedby: `${name}-error` } });
    errors[name] = el('p', { id: `${name}-error`, class: 'field-error' });
    return el('div', { class: 'field' }, el('label', { for: name }, label), inputs[name], errors[name]);
  });
  const button = el('button', { type: 'submit', id: 'login-button', class: 'primary' }, 'Log in');
  const form = el('form', { id: 'login-form', attrs: { novalidate: '' } }, ...rows, button);
  document.body.replaceChildren(
    el('header', { class: 'site' }, el('p', { class: 'wordmark' }, 'CROsystem')),
    status.node,
    el('main', { id: 'main', class: 'page page-login' }, el('h1', {}, 'Log in'),
      el('p', { class: 'lead' }, 'Concurrent resource orchestration with an online judge'), form));

  let retry = null;
  let sending = false;

  function cancelRetry() {
    if (retry === null) return;
    runtime.clearTimeout(retry.timer);
    runtime.clearInterval(retry.ticker);
    retry = null;
    status.set('', 'info');
  }

  function clearErrors() {
    for (const name of Object.keys(inputs)) {
      setText(errors[name], '');
      inputs[name].removeAttribute('aria-invalid');
    }
  }

  function waitAndRetry(text, seconds) {
    const due = runtime.now() + retryWaitMs(seconds);
    const show = () => status.set(
      `${text}. Trying again in ${Math.max(1, Math.ceil((due - runtime.now()) / 1000))} s.`, 'wait');
    show();
    retry = {
      timer: runtime.setTimeout(() => {
        cancelRetry();
        send();
      }, due - runtime.now()),
      ticker: runtime.setInterval(show, 1000),
    };
  }

  async function send() {
    if (sending) return;
    sending = true;
    button.disabled = true;
    clearErrors();
    const done = await api('/api/auth/login', { method: 'POST', auth: false,
      json: { user_id: inputs.user_id.value, password: inputs.password.value } });
    sending = false;
    button.disabled = false;
    if (done.status === 200 && typeof done.data?.token === 'string') {
      keepToken(done.data.token);
      location.assign(landing(done.data.role));
      return;
    }
    const text = typeof done.data?.error === 'string' ? done.data.error : null;
    if (done.status === 429) {
      waitAndRetry(text ?? 'too many logins at once', done.retryAfterS ?? 1);
    } else if (done.status === 400 && Object.hasOwn(inputs, done.data?.field ?? '')) {
      setText(errors[done.data.field], text ?? 'is not valid');
      attr(inputs[done.data.field], 'aria-invalid', 'true');
      inputs[done.data.field].focus();
      status.set('', 'info');
    } else if (done.status === 0) {
      status.set('The server did not answer. Check the network, then press Log in again.', 'error');
    } else {
      status.set(text ?? `The server answered ${done.status}.`, 'error');
    }
  }

  for (const input of Object.values(inputs)) input.addEventListener('input', cancelRetry);
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    cancelRetry();
    send();
  });

  if (token() !== null) {
    const me = await api('/api/me');  // a 401 clears the token here and the form stays
    if (me.status === 200 && typeof me.data?.role === 'string') location.assign(landing(me.data.role));
  }
  inputs.user_id.focus();
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
