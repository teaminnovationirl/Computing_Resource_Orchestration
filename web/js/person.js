// One account (C-6; E4-10, D-374, D-380 to D-384): its state, its classes and the last 50 things that happened to it. A
// teacher reaches the students of their own classes, and the server leaves out what is another teacher's and where staff
// work from; the page says so instead of showing a gap. What ends something asks first, and a personal code is shown once
// (ask.js). A block and its end are an administrator's; one's own password is changed on the account's page.
import { api } from './api.js';
import { ask, askCode, asking, codeBox } from './ask.js';
import { append, el, put, setText } from './dom.js';
import { failed, fieldsOf } from './form.js';
import { STAFF, startPage } from './page.js';
import { drawRows, table } from './table.js';
import { ACCOUNTS, EVENTS, minutes, moment, nameOf, named, whoIs } from './words.js';

const EVENTS_SHOWN = 50;  // the server's (accounts.py)
const USER_ID = /^[A-Za-z0-9._-]{3,32}$/;
const HEADS = [['When'], ['What'], ['By'], ['From']];
const objects = (list) => (Array.isArray(list) ? list.filter((item) => item !== null && typeof item === 'object') : []);

export async function start() {
  const page = await startPage('person', STAFF);
  if (page === null) return null;
  const { me, main, status } = page;
  const id = new URLSearchParams(location.search).get('id') ?? '';
  const nothing = (words) => append(main, el('h1', {}, 'No account to show'), el('p', {}, words),
    el('p', {}, me.role === 'administrator' ? el('a', { href: '/people.html' }, 'Open the people') : el('a', { href: '/classes.html' }, 'Open your classes')));
  if (!USER_ID.test(id)) {
    nothing('This address has no user ID.');
    return page;
  }
  const done = await api(`/api/people/${id}`);
  if (done.status === 401) return page;
  if (done.status === 404) {
    nothing(me.role === 'administrator' ? `Nobody has the ID ${id}.` : `Nobody in your classes has the ID ${id}.`);
  } else if (done.status !== 200 || done.data === null || typeof done.data !== 'object') {
    main.append(el('h1', {}, id));
    status.set(failed(done, 'Reload the page to try again.'), 'error');
  } else build(page, done.data);
  return page;
}

function build({ me, main, status }, first) {
  let person = first;
  const path = `/api/people/${first.user_id}`;
  const admin = me.role === 'administrator';
  const student = first.role === 'student';
  const self = first.user_id === me.user_id;
  const box = codeBox();
  const title = el('h1', {});
  const facts = el('dl', { id: 'facts', class: 'facts' });
  const waits = el('p', { id: 'person-waits', class: 'note words' });
  const button = (key, words, press) => el('button', { type: 'button', id: key, class: 'quiet', on: { click: press } }, words);
  const rename = button('change-name', 'Change name', askName);
  const code = button('make-code', 'Personal code', () => askCode(person, { box, student,
    member: objects(person.classes).length > 0, then: after('') }));
  const block = button('block', 'Block', askBlock);
  const unblock = button('unblock', 'Unblock', askUnblock);
  const classes = el('ul', { class: 'plain-list' });
  const noClass = el('p', { class: 'summary' });
  const summary = el('p', { id: 'event-summary', class: 'summary' });
  const wrap = table('event-rows', 'History table', HEADS);
  wrap.classList.add('roll', 'people');
  append(main, title, box.node, facts, waits, el('p', { id: 'person-actions', class: 'actions' }, rename, code, block, unblock),
    el('section', { id: 'person-classes', class: 'part', hidden: !student, aria: { labelledby: 'classes-title' } },
      el('h2', { id: 'classes-title' }, 'Classes'), noClass, classes),
    el('section', { class: 'part', aria: { labelledby: 'history-title' } }, el('h2', { id: 'history-title' }, 'History'), summary, wrap));

  function whatOf(one) {
    const what = named(EVENTS, one.kind);
    if (one.kind === 'signed_up') return one.class_name === null ? `${what} with the code of another class` : `${what} with the code of ${one.class_name}`;
    return one.kind === 'joined' || one.kind === 'left' ? `${what} ${one.class_name}` : what;
  }

  function byOf(one) {
    if (one.actor_id === null) return 'a script on the server';
    if (one.actor_id === me.user_id) return 'you';
    return one.actor_id === person.user_id ? 'themselves' : whoIs(one.actor_id, one.actor_name);
  }

  function draw() {
    const events = objects(person.events);
    const own = objects(person.classes);
    const blocked = person.status === 'blocked';
    const waiting = person.status === 'waiting';
    put(title, nameOf(person.name) === person.name ? person.name : `${person.user_id}, no name yet`);
    document.title = whoIs(person.user_id, person.name);
    facts.replaceChildren(...[['ID', person.user_id], ['Role', person.role], ['State', named(ACCOUNTS, person.status)],
      ['Personal code', person.code_expires_at === null ? 'none open' : `one is open until ${minutes(person.code_expires_at)}`]]
      .flatMap(([name, value]) => [el('dt', {}, name), el('dd', {}, value)]));
    code.hidden = self || blocked;
    block.hidden = !admin || self || blocked || waiting;  // the server blocks none that waits: it is refused instead
    unblock.hidden = !admin || !blocked;
    const asked = waiting ? events.find((one) => one.kind === 'signed_up') : undefined;
    waits.hidden = !waiting;
    waits.replaceChildren(...(asked?.class_name ? ['Waits for its teacher. Accept or refuse it on the page of the class whose code it used: ',
      el('a', { href: `/class.html?id=${asked.class_id}` }, asked.class_name), '.']
      : ['Waits for the teacher of another class, whose code it used.']));
    put(noClass, own.length === 0 ? 'In no class.' : '');
    noClass.hidden = own.length > 0;
    classes.replaceChildren(...own.map((one) => el('li', {}, el('a', { href: `/class.html?id=${one.class_id}` }, one.name),
      admin && `, ${whoIs(one.faculty_id, one.faculty_name)}`)));
    setText(summary, events.length === 0 ? 'Nothing has happened to this account since it was made.'
      : events.length >= EVENTS_SHOWN ? `The last ${EVENTS_SHOWN}, the latest first.` : 'The latest first.');
    wrap.hidden = events.length === 0;
    let n = events.length;  // the events have no number of their own here
    drawRows(document.getElementById('event-rows'), events, () => { n -= 1; return n; }, (one) => [
      moment(one.at), { class: 'name', text: whatOf(one) }, byOf(one),
      one.address === null ? 'not shown' : one.address === 'server' ? 'the server' : one.address]
      .map((cell, at) => ({ ...(typeof cell === 'object' ? cell : { text: cell }), label: HEADS[at][0] })));
  }

  async function read() {
    const done = await api(path);
    if (done.status === 401) return;
    if (done.status === 200 && done.data !== null && typeof done.data === 'object') {
      person = done.data;
      draw();
    } else status.set(failed(done, 'Reload the page to try again.'), 'error');
  }

  const after = (words) => () => {
    status.set(words, 'info');
    read();
  };

  function askName() {
    const fields = fieldsOf([{ name: 'name', label: 'Name', value: person.name ?? '' }], 'ask-');
    ask({ title: `Change the name of ${whoIs(person.user_id, person.name)}`, yes: 'Save the name', fields,
      act: () => asking(path, { method: 'PUT', json: { name: fields.inputs.name.value } }, () => after('')) });
  }

  function askBlock() {
    const who = whoIs(person.user_id, person.name);
    ask({ title: `Block ${who}?`, yes: 'Block',
      words: ['They are logged out everywhere at once and cannot log in. A personal code that is open ends.',
        ...(person.role === 'faculty' ? ['The sign ups that are open for their classes end too, and an unblock does not open them again.'] : []),
        'Their jobs, marks and classes stay.'],
      act: () => asking(`${path}/block`, { method: 'POST' }, () => after(`${who} is blocked.`)) });
  }

  function askUnblock() {
    const who = whoIs(person.user_id, person.name);
    ask({ title: `Unblock ${who}?`, yes: 'Unblock',
      words: ['They can log in again with the password they had. Who had none needs a personal code from you.'],
      act: () => asking(`${path}/unblock`, { method: 'POST' }, () => after(`${who} is unblocked.`)) });
  }

  draw();
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
