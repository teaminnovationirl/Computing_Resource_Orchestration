// The forms that set or ask for a password (D-297; D-226; C-6), and any other that a busy server may put off: a label over
// every field and its error under it; a 429 sent again after its Retry-After, with the seconds left shown, until the user
// types or presses the button; a 400 beside its field; any other refusal in the status line, as the server words it.
import { retryWaitMs, runtime } from './api.js';
import { append, attr, el, setText } from './dom.js';

export const NOT_THE_SAME = 'is not the same as the one above';

// specs: {name, label, type, autocomplete, hint, value, options} each, options ({value: words}) for a choice.
// {rows, inputs, errors}, the last two by name; prefix stands before each id.
export function fieldsOf(specs, prefix = '') {
  const inputs = {};
  const errors = {};
  const rows = specs.map(({ name, label, type = 'text', autocomplete = 'off', hint = null, value, options = null }) => {
    const id = `${prefix}${name}`;
    const said = { describedby: `${hint === null ? '' : `${id}-hint `}${id}-error` };
    inputs[name] = options === null
      ? el('input', { id, name, type, autocomplete, spellcheck: false, value, aria: said })
      : el('select', { id, name, aria: said },
        ...Object.entries(options).map(([choice, words]) => el('option', { value: choice }, words)));
    if (options !== null) inputs[name].value = value ?? Object.keys(options)[0];
    errors[name] = el('p', { id: `${id}-error`, class: 'field-error' });
    return el('div', { class: 'field' }, el('label', { for: id }, label),
      hint !== null && el('p', { id: `${id}-hint`, class: 'hint' }, hint), inputs[name], errors[name]);
  });
  return { rows, inputs, errors };
}

// Words beside the field name, which gets the focus; '' for none of them.
export function refuse({ inputs, errors }, name, words) {
  for (const [field, input] of Object.entries(inputs)) {
    setText(errors[field], field === name ? words : '');
    if (field === name) attr(input, 'aria-invalid', 'true');
    else input.removeAttribute('aria-invalid');
  }
  inputs[name]?.focus();
}

export function textOf(done) {
  return typeof done.data?.error === 'string' ? done.data.error : null;
}

// Why an answer is none, where nothing sends it again by itself.
export function failed(done, again = 'Try again.') {
  if (done.status === 0) return `The server did not answer. ${again}`;
  if (done.status === 404) return 'It is not there any more. Load the page again.';
  return textOf(done) ?? `The server answered ${done.status}. ${again}`;
}

// The form with its button (label), which sends ask() at each submit. own() is what this page refuses itself, [field,
// words] or null, before anything is sent; good(done) takes the answer and says whether it was one; fields renames the
// server's fields to the page's.
export function sendingForm({ id, label, fields, status, ask, good, own = () => null, renamed = {} }) {
  const button = el('button', { type: 'submit', id: `${id}-button`, class: 'primary' }, label);
  const form = append(el('form', { id: `${id}-form`, class: fields.rows.length > 2 ? 'tight' : '', attrs: { novalidate: '' } }), ...fields.rows, button);
  let retry = null;
  let sending = false;
  let edited = false;  // the user typed since the last request left

  function cancelRetry() {
    if (retry === null) return;
    runtime.clearTimeout(retry.timer);
    runtime.clearInterval(retry.ticker);
    retry = null;
    status.set('', 'info');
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
    refuse(fields, null);
    const wrong = own();
    if (wrong !== null) {
      status.set('', 'info');
      refuse(fields, ...wrong);
      return;
    }
    sending = true;
    edited = false;
    attr(button, 'aria-disabled', 'true');  // not disabled: the pressed button keeps the focus
    const done = await ask();
    sending = false;
    attr(button, 'aria-disabled', 'false');
    if (good(done)) return;
    const text = textOf(done);
    const field = renamed[done.data?.field] ?? done.data?.field ?? '';
    if (done.status === 429) {
      const busy = text ?? 'the server is busy';
      if (edited) status.set(`${busy}.`, 'wait');  // typing cancels the retry, before its 429 came too
      else waitAndRetry(busy, done.retryAfterS ?? 1);
    } else if (Object.hasOwn(fields.inputs, field)) {
      refuse(fields, field, text ?? 'is not valid');
      status.set('', 'info');
    } else if (done.status === 0) {
      status.set(`The server did not answer. Check the network, then press ${label} again.`, 'error');
    } else {
      status.set(text ?? `The server answered ${done.status}.`, 'error');
    }
  }

  for (const input of Object.values(fields.inputs)) {
    input.addEventListener('input', () => {
      edited = true;
      cancelRetry();
    });
  }
  form.addEventListener('submit', (event) => {
    event.preventDefault();
    cancelRetry();
    send();
  });
  return form;
}
