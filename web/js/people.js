// Every account, for administrators (C-6; E4-10): by ID, 50 a page. The address holds the filters, as the job log's does, so
// Back, a reload and a kept link give the same list. A new teacher or administrator has no password: a personal code to hand
// over is shown once (ask.js).
import { api } from './api.js';
import { ask, asking, codeBox } from './ask.js';
import { append, el, setText } from './dom.js';
import { failed, fieldsOf, refuse, textOf } from './form.js';
import { startPage } from './page.js';
import { drawRows, table } from './table.js';
import { ACCOUNTS, nameOf, named } from './words.js';

const PATH = '/people.html';
const ROLES = { student: 'student', faculty: 'faculty', administrator: 'administrator' };
const STAFF_ROLES = { faculty: 'faculty', administrator: 'administrator' };
const HEADS = [['ID'], ['Name'], ['Role'], ['State']];

const pathOf = (asked, path = PATH) => {
  const query = new URLSearchParams(Object.entries(asked).filter(([, value]) => value !== ''));
  return query.size === 0 ? path : `${path}?${query}`;
};

export async function start() {
  const page = await startPage('people', ['administrator']);
  if (page === null) return null;
  const { main, status } = page;
  const query = new URLSearchParams(location.search);
  const asked = Object.fromEntries(['q', 'role', 'status'].map((name) => [name, query.get(name) ?? '']));
  const after = query.get('after') ?? '';

  const box = codeBox();
  const make = el('button', { type: 'button', id: 'new-staff', class: 'primary' }, 'New teacher or administrator');
  const fields = fieldsOf([{ name: 'q', label: 'ID or name', value: asked.q },
    { name: 'role', label: 'Role', options: { '': 'Any', ...ROLES }, value: asked.role },
    { name: 'status', label: 'State', options: { '': 'Any', ...ACCOUNTS }, value: asked.status }], 'filter-');
  const form = el('form', { id: 'filters', class: 'filters', attrs: { novalidate: '' } }, ...fields.rows,
    el('p', { class: 'actions' }, el('button', { type: 'submit', class: 'primary' }, 'Show people'), el('a', { href: PATH }, 'Clear filters')));
  const summary = el('p', { id: 'people-summary', class: 'summary' });
  const wrap = table('people-rows', 'People table', HEADS);
  Object.assign(wrap, { id: 'people-table', hidden: true });
  wrap.classList.add('roll', 'people');
  const more = el('p', { id: 'more', class: 'actions' });
  append(main, el('div', { class: 'title-row' }, el('h1', {}, 'People'), make), box.node, form,
    el('div', { class: 'results' }, summary, wrap, more));

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    location.assign(pathOf(Object.fromEntries(Object.entries(fields.inputs).map(([name, input]) => [name, input.value.trim()]))));
  });

  make.addEventListener('click', () => {
    const typed = fieldsOf([{ name: 'user_id', label: 'ID', hint: 'What they log in with: 3 to 32 letters, digits, dots, dashes or underscores.' },
      { name: 'name', label: 'Name' }, { name: 'role', label: 'Role', options: STAFF_ROLES }], 'ask-');
    const { user_id: id, name, role } = typed.inputs;
    ask({ title: 'New teacher or administrator', yes: 'Make the account', fields: typed,
      words: ['The account has no password yet. You get a personal code to hand over, and with it they set one.'],
      act: () => asking('/api/people', { method: 'POST', json: { user_id: id.value, name: name.value, role: role.value } },
        (made) => () => {
          box.show(made, name.value.trim());
          read();
        }) });
  });

  async function read() {
    const done = await api(pathOf({ ...asked, after }, '/api/people'));
    if (done.status === 401) return;
    if (done.status !== 200 || !Array.isArray(done.data?.people)) {
      wrap.hidden = true;
      more.replaceChildren();
      if (done.status === 400 && Object.hasOwn(fields.inputs, done.data?.field ?? '')) {
        refuse(fields, done.data.field, textOf(done) ?? 'is not a filter');
        setText(summary, 'Correct the filter, then press Show people.');
      } else {
        setText(summary, '');
        status.set(failed(done, 'Reload the page to try again.'), 'error');
      }
      return;
    }
    status.set('', 'info');  // an earlier read may have failed
    const people = done.data.people.filter((one) => one !== null && typeof one === 'object');
    const { next } = done.data;
    drawRows(document.getElementById('people-rows'), people, (one) => one.user_id, (one) => [
      { class: 'id', text: one.user_id, href: `/person.html?id=${one.user_id}` }, { class: 'name', text: nameOf(one.name) },
      named(ROLES, one.role), { class: `account-${one.status}`, text: named(ACCOUNTS, one.status) }]
      .map((cell, n) => ({ ...(typeof cell === 'object' ? cell : { text: cell }), label: HEADS[n][0] })));
    wrap.hidden = people.length === 0;
    setText(summary, people.length === 0 ? (after === '' ? 'Nobody matches these filters.' : 'Nobody comes after this page.')
      : `${people.length} ${people.length === 1 ? 'account' : 'accounts'}${typeof next === 'string' || after !== '' ? ' on this page' : ''}, by ID.`);
    more.replaceChildren();
    append(more, typeof next === 'string' && el('a', { href: pathOf({ ...asked, after: next }) }, 'Next page'),
      after !== '' && el('a', { href: pathOf(asked) }, 'First page'));
  }

  await read();
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
