// The classes (C-6; E4-10): a teacher's own, an administrator's all, each with how many of its students have a password, who
// waits and how long its sign up is open. A new class opens its page, where its list is added.
import { api } from './api.js';
import { ask, asking } from './ask.js';
import { append, el, setText } from './dom.js';
import { failed, fieldsOf } from './form.js';
import { STAFF, startPage } from './page.js';
import { drawRows, table } from './table.js';
import { minutes, number } from './words.js';

export async function start() {
  const page = await startPage('classes', STAFF);
  if (page === null) return null;
  const { me, main, status } = page;
  const all = me.role === 'administrator';  // a class is a teacher's: an administrator makes none
  const heads = [['Class'], ...(all ? [['Teacher']] : []), ['Students', 'num'], ['Signed up', 'num'], ['Waiting', 'num'], ['Sign up']];
  const summary = el('p', { id: 'class-summary', class: 'summary' });
  const wrap = table('class-rows', 'Classes table', heads);
  Object.assign(wrap, { id: 'classes-table', hidden: true });
  wrap.classList.add('roll');
  const make = all ? null : el('button', { type: 'button', id: 'new-class', class: 'primary' }, 'New class');
  append(main, el('div', { class: 'title-row' }, el('h1', {}, 'Classes'), make), summary, wrap);
  make?.addEventListener('click', () => {
    const fields = fieldsOf([{ name: 'name', label: 'Name of the class', hint: 'As your students know it, such as 5A Algorithms.' }], 'ask-');
    ask({ title: 'New class', yes: 'Make the class', fields,
      act: () => asking('/api/classes', { method: 'POST', json: { name: fields.inputs.name.value } },
        (made) => () => location.assign(`/class.html?id=${made.class_id}`)) });
  });

  const done = await api('/api/classes');
  if (done.status === 401) return page;
  if (done.status !== 200 || !Array.isArray(done.data)) {
    status.set(failed(done, 'Reload the page to try again.'), 'error');
    return page;
  }
  const list = done.data.filter((one) => one !== null && typeof one === 'object');
  setText(summary, list.length > 0 ? `${number(list.length)} ${list.length === 1 ? 'class' : 'classes'}.`
    : all ? 'No class yet. Teachers make their own.' : 'No class yet. Make one, then add its class list.');
  wrap.hidden = list.length === 0;
  const num = (n) => ({ class: 'num', text: number(n) });
  drawRows(document.getElementById('class-rows'), list, (one) => one.class_id, (one) => [
    { class: 'name', text: one.name, href: `/class.html?id=${one.class_id}` },
    ...(all ? [{ class: 'name', text: one.faculty_name ?? one.faculty_id }] : []),
    num(one.students), num(one.signed_up), { class: one.waiting > 0 ? 'num waits' : 'num', text: number(one.waiting) },
    one.signup_ends_at === null ? 'closed' : `open until ${minutes(one.signup_ends_at, me.server_now)}`]
    .map((cell, n) => ({ ...(typeof cell === 'object' ? cell : { text: cell }), label: heads[n][0] })));
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
