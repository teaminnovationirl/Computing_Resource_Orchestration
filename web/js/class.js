// One class (C-6; E4-10, D-380 to D-384). On top, for the projector, the class code across the panel over a bar that fills
// as students sign up; while it is open the page is read again every 5 s, and not otherwise. Under it who waits, to accept or
// refuse, and the students with their state and from where each opened the account: five from one PC are seen at a glance.
// Everything that ends something asks first (ask.js). A class code is meant for the whole room; a personal code is not, and
// the question before it says so while the class code is up.
import { api, runtime } from './api.js';
import { ask, askCode, asking, codeBox, serverAddress } from './ask.js';
import { append, attr, el, put, setText } from './dom.js';
import { failed, fieldsOf } from './form.js';
import { STAFF, startPage } from './page.js';
import { drawRows, table } from './table.js';
import { ACCOUNTS, minutes, moment, nameOf, named, number, waited, whoIs } from './words.js';

const POLL_S = 5;  // while the sign up is open
const ANSWER_S = 30;  // the longest wait for a read (a proposal, the console's)
const WAITING_MAX = 100;  // accounts that may wait for one class (accounts.py's)
const LIST_MAX_BYTES = 262144;  // a class list (classlist.py's)
const CLASS_ID = /^[1-9][0-9]{0,18}$/;
const HEADS = [['USN'], ['Name'], ['State'], ['Signed up'], ['From'], ['']];
const WAITING_HEADS = [['USN'], ['Name'], ['Signed up'], ['From'], ['']];

const many = (n, one, more) => `${number(n)} ${n === 1 ? one : more}`;
const objects = (list) => (Array.isArray(list) ? list.filter((item) => item !== null && typeof item === 'object') : []);
// Who has set a password, as classes.html counts them: a blocked account without a time was blocked before it had one.
const hasSignedUp = (row) => row.status !== 'new' && (row.status !== 'blocked' || row.at !== null);
const labelled = (cells, heads) => cells.map((cell, n) => ({ ...(typeof cell === 'object' ? cell : { text: cell }), label: heads[n][0] }));
const small = (text, id, press) => el('button', { type: 'button', class: 'quiet small', aria: { label: `${text}, ${id}` }, on: { click: press } }, text);

export async function start() {
  const page = await startPage('class', STAFF);
  if (page === null) return null;
  const id = new URLSearchParams(location.search).get('id') ?? '';
  const nothing = (words) => append(page.main, el('h1', {}, 'No class to show'), el('p', {}, words),
    el('p', {}, el('a', { href: '/classes.html' }, 'Open the classes')));
  if (!CLASS_ID.test(id)) {
    nothing('This address has no class number.');
    return page;
  }
  const done = await api(`/api/classes/${id}`);
  if (done.status === 401) return page;
  if (done.status === 404) nothing('You have no class with this number.');
  else if (done.status !== 200 || done.data === null || typeof done.data !== 'object') {
    page.main.append(el('h1', {}, 'Class'));
    page.status.set(failed(done, 'Reload the page to try again.'), 'error');
  } else build(page, `/api/classes/${id}`, done.data);
  return page;
}

function build({ me, main, status }, path, first) {
  let data = first;
  const box = codeBox();
  const title = el('h1', {});
  const rename = el('button', { type: 'button', id: 'rename', class: 'quiet small' }, 'Rename');

  const code = el('p', { id: 'class-code', class: 'class-code' });
  const panelTitle = el('h2', { id: 'signup-title' });
  const ends = el('p', { id: 'signup-ends', class: 'signup-ends' });
  const how = el('p', { class: 'words' });
  const figure = el('p', { id: 'signup-figure', class: 'meter-figure' });
  const fill = el('span', { class: 'bar-used' });
  const bar = el('div', { id: 'signup-bar', class: 'bar', role: 'img' }, fill);
  const meter = el('div', { class: 'meter' }, el('div', { class: 'meter-head' }, el('h3', { class: 'meter-name' }, 'Signed up'), figure), bar);
  const open = el('button', { type: 'button', id: 'open-signup', class: 'primary' }, 'Open the sign up');
  const close = el('button', { type: 'button', id: 'close-signup', class: 'quiet' }, 'End the sign up');
  const panel = el('section', { id: 'signup-panel', class: 'signup', aria: { labelledby: 'signup-title' } },
    el('div', { class: 'signup-head' }, panelTitle, ends), code, how, meter, el('p', { class: 'actions' }, open, close));

  const full = el('p', { id: 'waiting-full', class: 'note words' }, `${WAITING_MAX} sign ups wait, and no more can. Your students need `
    + 'no place here: add them to the class list, and their sign up works at once.');
  const waitingTitle = el('h2', { id: 'waiting-title' });
  const waitingWrap = table('waiting-rows', 'Waiting table', WAITING_HEADS);
  const waiting = el('section', { id: 'waiting', class: 'part', aria: { labelledby: 'waiting-title' } }, waitingTitle,
    el('p', { class: 'words' }, 'They used the class code, and their USN is not on the class list. They can do nothing until you accept them.'),
    full, waitingWrap);

  const summary = el('p', { id: 'student-summary', class: 'summary' });
  const addList = el('button', { type: 'button', id: 'add-list', class: 'primary' }, 'Add a class list');
  const addOne = el('button', { type: 'button', id: 'add-one', class: 'quiet' }, 'Add one student');
  const listSaid = el('div', { id: 'list-said', class: 'list-said', tabIndex: -1, hidden: true });
  const studentsWrap = table('student-rows', 'Students table', HEADS);
  studentsWrap.id = 'students-table';
  for (const wrap of [waitingWrap, studentsWrap]) wrap.classList.add('roll', 'people');
  append(main, el('div', { class: 'title-row' }, title, rename),
    me.role === 'administrator' && el('p', { class: 'summary' }, `The class of ${whoIs(first.faculty_id, first.faculty_name)}.`),
    box.node, panel, waiting, el('section', { class: 'part', aria: { labelledby: 'students-title' } },
      el('div', { class: 'title-row' }, el('h2', { id: 'students-title' }, 'Students'), el('p', { class: 'actions' }, addList, addOne)),
      summary, listSaid, studentsWrap));

  // --- drawing --------------------------------------------------------------------------------------------------------

  // The buttons of a row stay as long as the row does, so that a refresh takes no focus from them; they act on the row as it
  // was read last.
  const kept = new Map();
  function buttonsOf(list, row, make) {
    const key = `${list} ${row.user_id} ${row.status ?? ''}`;
    const held = kept.get(key) ?? { row };
    held.row = row;
    held.node ??= el('div', { class: 'row-actions' }, ...make(held));
    kept.set(key, held);
    return held.node;
  }

  const timeOf = (at) => moment(at, data.server_now);

  function drawPanel(members) {
    const { signup } = data;
    const isOpen = signup !== null && typeof signup === 'object';
    panel.classList.toggle('open', isOpen);
    put(panelTitle, isOpen ? 'Class code' : 'The sign up is closed');
    const text = isOpen ? String(signup.class_code) : '';
    if (code.textContent !== text) {
      code.replaceChildren(...(text.match(/.{1,4}/g) ?? []).map((group) => el('span', { class: 'code-group' },
        ...[...group].map((letter) => el('span', {}, letter)))));
    }
    code.hidden = !isOpen;
    put(ends, isOpen ? `Ends at ${minutes(signup.ends_at, data.server_now)}, in `
      + `${waited((Date.parse(signup.ends_at) - Date.parse(data.server_now)) / 1000)}` : '');
    put(how, isOpen ? `Open ${serverAddress()} and press Set your password. Type your USN, this code and a password of your own.`
      : 'Open it to show a class code for 2 hours. With it your students set their first password.');
    const signedUp = members.filter(hasSignedUp).length;
    const words = `${number(signedUp)} of ${number(members.length)}`;
    put(figure, words);
    fill.style.width = `${members.length === 0 ? 0 : (signedUp * 100) / members.length}%`;
    const step = members.length <= 30 ? 1 : members.length <= 300 ? 10 : 50;  // a tick for each student, or each 10 or 50
    bar.style.setProperty('--tick', `${members.length === 0 ? 100 : (step * 100) / members.length}%`);
    attr(bar, 'aria-label', `${words} students have signed up`);
    meter.hidden = members.length === 0;
    open.hidden = isOpen;
    close.hidden = !isOpen;
  }

  function drawWaiting(rows) {
    waiting.hidden = rows.length === 0;
    put(waitingTitle, `${number(rows.length)} waiting for you`);
    full.hidden = rows.length < WAITING_MAX;
    drawRows(document.getElementById('waiting-rows'), rows, (row) => row.user_id, (row) => labelled([
      { class: 'id', text: row.user_id }, { class: 'name', text: nameOf(row.name) }, timeOf(row.at), row.address,
      { class: 'acts', node: buttonsOf('waiting', row, (held) => [
        small('Accept', row.user_id, () => askAccept(held.row)), small('Refuse', row.user_id, () => askRefuse(held.row)),
        small('Personal code', row.user_id, () => makeCode({ ...held.row, status: 'waiting' }))]) }], WAITING_HEADS));
  }

  function drawStudents(members, here) {
    const signedUp = members.filter(hasSignedUp).length;
    put(summary, members.length === 0 ? 'Nobody is in this class yet. Add its class list: a CSV file with the USN and the name of each student.'
      : `${many(members.length, 'student', 'students')}, ${number(signedUp)} signed up.`);
    studentsWrap.hidden = members.length === 0;
    drawRows(document.getElementById('student-rows'), members, (row) => row.user_id, (row) => labelled([
      { class: 'id', text: row.user_id, href: `/person.html?id=${row.user_id}` }, { class: 'name', text: nameOf(row.name) },
      row.status === 'waiting' && !here.has(row.user_id)
        ? { class: 'account-waiting', node: el('div', {}, ACCOUNTS.waiting, el('span', { class: 'state-note' },
          "with another class's code: a personal code gives the account back")) }
        : { class: `account-${row.status}`, text: named(ACCOUNTS, row.status) },
      timeOf(row.at), row.address ?? '',
      { class: 'acts', node: buttonsOf('student', row, (held) => [
        ...(row.status === 'blocked' ? [] : [small('Personal code', row.user_id, () => makeCode(held.row))]),
        small('Take out', row.user_id, () => askTakeOut(held.row))]) }], HEADS));
  }

  function draw() {
    const members = objects(data.members);
    const waits = objects(data.waiting);
    put(title, data.name);
    document.title = String(data.name);
    drawPanel(members);
    drawWaiting(waits);
    drawStudents(members, new Set(waits.map((row) => row.user_id)));
  }

  // --- reading --------------------------------------------------------------------------------------------------------

  let newest = 0;
  let timer = null;
  let lost = false;  // the status line says that a read failed

  function again() {
    if (timer !== null) runtime.clearTimeout(timer);
    timer = data.signup === null ? null : runtime.setTimeout(read, POLL_S * 1000);
  }

  async function read() {
    newest += 1;
    const ask = newest;
    if (timer !== null) runtime.clearTimeout(timer);
    timer = null;
    const done = await api(path, { waitS: ANSWER_S });
    if (done.status === 401 || ask !== newest) return;
    if (done.status === 200 && done.data !== null && typeof done.data === 'object') {
      data = done.data;
      draw();
      if (lost) status.set('', 'info');
      lost = false;
    } else {
      lost = true;
      status.set(failed(done, data.signup === null ? 'Reload the page to try again.' : `Trying again in ${POLL_S} s.`), 'error');
    }
    again();
  }

  // What an action says, or '' for one whose own words stand elsewhere: the words of an earlier one may be untrue by now.
  function say(words) {
    lost = false;
    status.set(words, 'info');
  }

  function finish(words) {
    say(words);
    read();
  }

  // --- acting ---------------------------------------------------------------------------------------------------------

  async function switchSignup(button, method, other) {
    if (button.getAttribute('aria-disabled') === 'true') return;
    attr(button, 'aria-disabled', 'true');
    say('');
    const answer = await asking(`${path}/signup`, { method }, () => null);
    if (answer === null) {
      if (button === open && box.empty()) {
        say('The personal code was taken off this page, which is for the projector now. If nobody noted it, make a new one.');
      }
      await read();
      if (!other.hidden) other.focus();  // the pressed button is gone
    } else if (answer !== false) status.set(answer.words, 'error');
    attr(button, 'aria-disabled', 'false');
  }
  open.addEventListener('click', () => switchSignup(open, 'POST', close));
  close.addEventListener('click', () => switchSignup(close, 'DELETE', open));

  function askAccept({ user_id: id, name, at, address }) {
    const fields = fieldsOf([{ name: 'name', label: 'Name', value: name ?? '' }], 'ask-');
    ask({ title: `Accept ${id}?`, yes: 'Accept', fields,
      words: [`Somebody signed up with this USN at ${timeOf(at)} from ${address}. Accept them only if that was your student: `
        + 'they join the class and work at once, with the password they chose.'],
      act: () => asking(`/api/people/${id}/accept`, { method: 'POST', json: { name: fields.inputs.name.value } },
        (made) => () => finish(`${whoIs(id, made?.name)} is accepted and in the class.`)) });
  }

  function askRefuse({ user_id: id, at, address }) {
    ask({ title: `Refuse ${id}?`, yes: 'Refuse',
      words: [`The password that was chosen at ${timeOf(at)} from ${address} stops working. Nothing else is lost.`,
        'The class code then opens this USN again, for anybody. If somebody took it from your student, make a personal code instead.'],
      act: () => asking(`/api/people/${id}/refuse`, { method: 'POST' }, () => () => finish(`${id} is refused.`)) });
  }

  function askTakeOut({ user_id: id, name }) {
    ask({ title: `Take ${whoIs(id, name)} out of ${data.name}?`, yes: 'Take out',
      words: [`The account, its password and its jobs stay.${me.role === 'administrator' ? ''
        : ' You no longer see the account unless it is in another class of yours.'}`, 'You can add the student again at any time.'],
      act: () => asking(`${path}/members/${id}`, { method: 'DELETE' }, () => () => finish(`${whoIs(id, name)} is out of the class.`)) });
  }

  const makeCode = (row) => askCode(row, { box, onScreen: data.signup !== null, then: () => finish(''),
    member: objects(data.members).some((one) => one.user_id === row.user_id) });

  rename.addEventListener('click', () => {
    const fields = fieldsOf([{ name: 'name', label: 'Name of the class', value: String(data.name) }], 'ask-');
    ask({ title: `Rename ${data.name}`, yes: 'Save the name', fields,
      act: () => asking(path, { method: 'PUT', json: { name: fields.inputs.name.value } }, () => () => finish('')) });
  });

  addOne.addEventListener('click', () => {
    const fields = fieldsOf([{ name: 'user_id', label: 'USN' }, { name: 'name', label: 'Name' }], 'ask-');
    ask({ title: `Add one student to ${data.name}`, yes: 'Add the student', fields,
      act: () => asking(`${path}/members`, { method: 'POST', json: { user_id: fields.inputs.user_id.value, name: fields.inputs.name.value } },
        (answer) => () => tellAdded(answer)) });
  });

  addList.addEventListener('click', () => {
    const fields = fieldsOf([{ name: 'file', label: 'The file', type: 'file',
      hint: 'In Excel: Save As, CSV UTF-8. It needs the headings USN and Name; other columns do not matter.' }], 'ask-');
    ask({ title: `Add a class list to ${data.name}`, yes: 'Add the list', fields,
      words: ['Everybody on it joins the class. Nobody is taken out, and who has an account already keeps the password and the name.'],
      act: async () => {
        const [file] = fields.inputs.file.files ?? [];
        if (file === undefined) return { field: 'file', words: 'choose the file first' };
        if (file.size > LIST_MAX_BYTES) return { field: 'file', words: `is larger than ${LIST_MAX_BYTES / 1024} KiB, which no class list is` };
        let bytes;
        try {
          bytes = await file.arrayBuffer();
        } catch {  // the browser reads a file no more once it was saved again, and a request with it would look like no answer
          return { field: 'file', words: 'was changed or moved since you chose it: choose it again' };
        }
        return asking(`${path}/list`, { method: 'POST', raw: bytes, type: 'text/csv' }, (answer) => () => tellAdded(answer));
      } });
  });

  function tellAdded(answer) {
    const kept = objects(answer?.names_kept);
    const missing = objects(answer?.not_in_file);
    const accepted = Array.isArray(answer?.accepted) ? answer.accepted : [];
    const { added = 0, already = 0, new_accounts: made = 0, read_as: readAs = 'UTF-8' } = answer ?? {};
    const lines = (list, line) => el('ul', {}, ...list.map((one) => el('li', {}, line(one))));
    listSaid.replaceChildren(el('p', {}, el('strong', {}, `${many(added, 'student', 'students')} joined the class.`),
      already > 0 ? ` ${many(already, 'was', 'were')} in it already.` : '',
      made > 0 ? ` ${many(made, 'account is', 'accounts are')} new, and the class code opens ${made === 1 ? 'it' : 'them'}.` : ''));
    append(listSaid,
      readAs !== 'UTF-8' && el('p', { class: 'note' }, `The file was read as ${readAs}: check the names with special letters. `
        + 'If they are wrong, save it as CSV UTF-8 and add it again.'),
      accepted.length > 0 && el('p', {}, `They waited for this class and are accepted now: ${accepted.join(', ')}.`),
      kept.length > 0 && el('p', {}, 'These keep the name they have here, which is not the one you gave:'),
      kept.length > 0 && lines(kept, (one) => `${one.user_id}: ${one.name} here, ${one.in_file} in yours`),
      missing.length > 0 && el('p', {}, 'These are in the class but not in the file. Nobody was taken out:'),
      missing.length > 0 && lines(missing, (one) => whoIs(one.user_id, one.name)));
    listSaid.hidden = false;
    listSaid.focus();
    finish('');
  }

  draw();
  again();
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
