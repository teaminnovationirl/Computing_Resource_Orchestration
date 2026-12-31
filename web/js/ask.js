// The question before what cannot be taken back, or what needs a word more (C-6): ask() names whom it is about and what it
// ends, and sends nothing until its button is pressed; a refusal stands in it and it stays. codeBox() is the one place that
// shows a personal code, once: Done, leaving the page and so Back all empty it (D-310), and nothing else here keeps it.
// askCode() is the question before a new personal code, the same on every page.
import { api } from './api.js';
import { attr, el, setText } from './dom.js';
import { failed, refuse } from './form.js';
import { whenLeft } from './page.js';
import { minutes, whoIs } from './words.js';

const ANSWER_S = 30;  // the longest wait for an answer (a proposal, the console's)
const CODE_DAYS = 7;  // a personal code's (accounts.py's CODE_S)
const HERE = new Set(['localhost', '127.0.0.1', '[::1]']);

// What people type to reach this server: never the name this PC has for itself, which leads nowhere from another one.
export const serverAddress = () => (HERE.has(location.hostname) ? "this server's address" : location.host);

// One request whose answer ask() understands: what good(data) gives for a 2xx (null, or a function to run once the question
// is closed), {field, words} for a refusal, false when the login has ended and the page is gone.
export async function asking(path, options, good) {
  const done = await api(path, { waitS: ANSWER_S, ...options });
  if (done.status === 401) return false;
  if (done.status >= 200 && done.status < 300) return good(done.data);
  return { field: done.data?.field, words: failed(done) };
}

// words: a paragraph each. fields: fieldsOf()'s, or null. act() is run by the button yes, and answers as asking() does.
export function ask({ title, words = [], yes, fields = null, act }) {
  const { rows, inputs, errors } = fields ?? { rows: [], inputs: {}, errors: {} };
  const said = el('p', { id: 'ask-said', class: 'field-error', role: 'alert' });
  const button = el('button', { type: 'submit', id: 'ask-yes', class: 'primary' }, yes);
  const no = el('button', { type: 'button', id: 'ask-no', class: 'quiet' }, 'Cancel');
  const form = el('form', { id: 'ask-form', attrs: { novalidate: '' } }, ...rows, said,
    el('p', { class: 'actions' }, button, no));
  const box = el('dialog', { id: 'ask', class: 'ask', aria: { labelledby: 'ask-title', describedby: 'ask-words' } },
    el('h2', { id: 'ask-title' }, title), el('div', { id: 'ask-words' }, ...words.map((one) => el('p', {}, one))), form);
  let sending = false;
  no.addEventListener('click', () => box.close());
  box.addEventListener('close', () => box.remove());  // the browser gives the focus back to what had it
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (sending) return;
    sending = true;
    attr(button, 'aria-disabled', 'true');
    setText(said, '');
    refuse({ inputs, errors }, null);
    const answer = await act();
    sending = false;
    attr(button, 'aria-disabled', 'false');
    if (answer === false) return;
    if (answer === null || typeof answer === 'function') {
      box.close();
      answer?.();  // closed meanwhile or not: a code that was made is shown, since nobody can read it again
    } else if (Object.hasOwn(inputs, answer.field ?? '')) refuse({ inputs, errors }, answer.field, answer.words);
    else setText(said, answer.words);
  });
  document.body.append(box);
  box.showModal();
  (Object.values(inputs)[0] ?? no).focus();  // without a field on Cancel: a key pressed twice confirms nothing
}

const grouped = (code) => String(code).match(/.{1,4}/g)?.join(' ') ?? '';

// {node, show, empty}: show(made, name) shows the code of POST /api/people's answer; empty() says whether one stood there.
export function codeBox() {
  const node = el('section', { id: 'code-box', class: 'code-box', hidden: true, tabIndex: -1, aria: { labelledby: 'code-title' } });
  const empty = () => {
    const stood = !node.hidden;
    node.replaceChildren();
    node.hidden = true;
    return stood;
  };
  whenLeft(empty);
  return { node, empty,
    show(made, name) {
      const done = el('button', { type: 'button', id: 'code-done', class: 'primary' }, 'Done');
      done.addEventListener('click', empty);
      node.replaceChildren(el('h2', { id: 'code-title' }, `Personal code for ${whoIs(made.user_id, name)}`),
        el('p', { class: 'personal-code' }, grouped(made.code)),
        el('p', { class: 'words' }, `Give it to them now: it is shown this once, and works once, until ${minutes(made.expires_at)}.`),
        el('p', { class: 'words' }, `They open ${serverAddress()}, press Set your password, and type their ID, this code and a `
          + 'password of their own.'), done);
      node.hidden = false;
      node.focus();
    } };
}

// The question before a personal code for {user_id, name, status}. member: the student is in a class. onScreen: the page may
// be on a projector now. then: run once the code is made.
export function askCode({ user_id: id, name, status }, { box, student = true, member = false, onScreen = false, then }) {
  const whose = student ? "The student's password" : 'Their password';
  const where = student ? 'at once, in every class' : 'at once';
  ask({ title: `Make a personal code for ${whoIs(id, name)}?`, yes: 'Make the code',
    words: [
      status === 'new' ? `No password was set when this page was read. One that was set since stops working ${where}.`
        : `${whose} stops working ${where}, and they are logged out everywhere.`,
      ...(status === 'waiting' ? ['The class code no longer opens this USN. The account then waits for nobody and '
        + (member ? 'stays in the class it is in.' : 'is in no class until a teacher adds it to one.')] : []),
      `With the code they set a new password, once and within ${CODE_DAYS} days. A code made before this one ends.`,
      ...(onScreen ? ['The code is shown on this page. If the page is on the projector, everybody reads it: take it off first.']
        : [])],
    act: () => asking(`/api/people/${id}/code`, { method: 'POST' }, (made) => () => {
      box.show(made, name);
      then();
    }) });
}
