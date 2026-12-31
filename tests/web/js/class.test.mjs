// class.js (C-6; E4-10, D-380 to D-384): the class code in two groups of four over a bar of who has signed up, read again
// every 5 s while it is open and not otherwise; accept, refuse, take out and a personal code each ask first, naming the
// student and what it ends; a personal code is shown once and gone with Done, with the page and with Back; the class list's
// answer in words; a refresh keeps the focus and an open question; no name is ever "null"; every server text is text.
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { FakeEvent, byId, flush, install, submit, tagged, type, unlabelled } from './fakes.mjs';
import { start } from '../../../web/js/class.js';

const NOW = '2026-12-10T10:00:00+00:00';
const CLASS = { class_id: 7, name: '5A', faculty_id: 'FAC001', faculty_name: 'Dr. Rao', signup: null, members: [], waiting: [],
  server_now: NOW };
const OPEN = { class_code: 'ABCD2345', ends_at: '2026-12-10T11:12:00+00:00' };
const student = (user_id, more = {}) => ({ user_id, name: 'Asha Rao', status: 'active', at: '2026-12-10T09:58:00+00:00',
  address: '10.0.0.7', ...more });
const waits = (user_id, more = {}) => ({ user_id, name: null, at: '2026-12-10T09:59:00+00:00', address: '10.0.0.9', ...more });
const READ = 'GET /api/classes/7';

async function classPage(data = {}, { role = 'faculty', search = '?id=7', reply = null, host = null } = {}) {
  const env = install({ path: `/class.html${search}`, token: 't' });
  if (host !== null) Object.assign(env.location, { host, hostname: host.split(':')[0] });
  env.clock.t = Date.parse(NOW);
  env.data = { ...CLASS, ...data };
  env.server.on('GET /api/me', [200, { user_id: 'FAC001', name: 'Dr. Rao', role, sitting: null, server_now: NOW }]);
  env.server.on(READ, reply ?? (() => [200, env.data]));
  await start();
  await flush();
  return env;
}

const rows = (id) => tagged(byId(id), 'tr').map((row) => row.children.map((cell) => cell.textContent));
const button = (root, text) => tagged(root, 'button').find((node) => node.textContent === text);
const row = (id, n = 0) => tagged(byId(id), 'tr')[n];
const says = () => byId('status').textContent;
const question = () => byId('ask');

async function press(node) {
  node.click();
  await flush();
}

async function yes() {
  submit(byId('ask-form'));
  await flush();
}

// --- the sign up's panel ----------------------------------------------------------------------------------------------

test('a closed sign up is not read again, and opening it shows the code in two groups of four', async () => {
  const env = await classPage({ members: [student('01FE24BCS034'), student('01FE24BCS035', { status: 'new', at: null, address: null })] });
  assert.equal(byId('class-code').textContent, '');
  await env.clock.advance(60000);
  assert.equal(env.server.sent(READ).length, 1);
  env.server.on('POST /api/classes/7/signup', () => {
    env.data = { ...env.data, signup: OPEN };
    return [200, OPEN];
  });
  await press(byId('open-signup'));
  const groups = byId('class-code').children.map((group) => group.textContent);
  assert.deepEqual(groups, ['ABCD', '2345']);
  assert.match(byId('signup-ends').textContent, /16:42.*1 h 12 min/);  // the server's time in the browser's zone
  assert.equal(byId('open-signup').hidden, true);
  assert.equal(byId('close-signup').hidden, false);
  assert.equal(env.document.activeElement.id, 'close-signup');  // the pressed button is hidden now
});

test('the bar fills with who has signed up', async () => {
  const members = [student('1A1'), student('1A2', { status: 'blocked' }), student('1A3', { status: 'new', at: null }), student('1A4', { status: 'new', at: null })];
  await classPage({ signup: OPEN, members });
  assert.match(byId('signup-figure').textContent, /2 of 4/);
  assert.equal(byId('signup-bar').children[0].style.width, '50%');
  assert.match(byId('signup-bar').getAttribute('aria-label'), /2 of 4/);
});

test('an account that was blocked before it had a password has not signed up', async () => {
  await classPage({ signup: OPEN, members: [student('1A1'), student('1A2', { status: 'blocked', at: null, address: null }),
    student('1A3', { at: null, address: null })] });  // active without a time: a script on the server set the password
  assert.equal(byId('signup-figure').textContent, '2 of 3');
  assert.match(byId('student-summary').textContent, /3 students, 2 signed up/);
});

test('an open sign up is read again every 5 s, until it ends', async () => {
  const env = await classPage({ signup: OPEN, members: [student('01FE24BCS034', { status: 'new', at: null })] });
  env.data = { ...env.data, waiting: [waits('01FE24BCS099')], members: [student('01FE24BCS034')] };
  await env.clock.advance(4999);
  assert.equal(env.server.sent(READ).length, 1);
  await env.clock.advance(1);
  assert.equal(env.server.sent(READ).length, 2);
  assert.match(byId('signup-figure').textContent, /1 of 1/);
  assert.equal(rows('waiting-rows')[0][0], '01FE24BCS099');
  env.data = { ...env.data, signup: null };
  await env.clock.advance(5000);
  assert.equal(byId('class-code').textContent, '');
  assert.equal(byId('open-signup').hidden, false);
  await env.clock.advance(60000);
  assert.equal(env.server.sent(READ).length, 3);
  assert.equal(env.clock.pending, 0);
});

test('a read that fails is said and tried again, and its words go with the next answer', async () => {
  const env = await classPage({ signup: OPEN });
  env.server.on(READ, 'fail');
  await env.clock.advance(5000);
  assert.match(says(), /did not answer.*5 s/);
  assert.equal(byId('class-code').textContent, 'ABCD2345');  // the code still holds
  env.server.on(READ, () => [200, env.data]);
  await env.clock.advance(5000);
  assert.equal(says(), '');
});

test('ending the sign up takes the code off the page', async () => {
  const env = await classPage({ signup: OPEN });
  env.server.on('DELETE /api/classes/7/signup', () => {
    env.data = { ...env.data, signup: null };
    return [204, null];
  });
  await press(byId('close-signup'));
  assert.equal(byId('class-code').textContent, '');
  assert.equal(env.document.activeElement.id, 'open-signup');
});

test('a failure and an older success leave the status line once a later action has worked', async () => {
  const env = await classPage({ members: [student('01FE24BCS034')] });
  env.server.on('POST /api/classes/7/signup', [500, null]);
  await press(byId('open-signup'));
  assert.match(says(), /500/);
  env.server.on('POST /api/classes/7/signup', () => {
    env.data = { ...env.data, signup: OPEN };
    return [200, OPEN];
  });
  await press(byId('open-signup'));
  assert.equal(says(), '');
  env.server.on('DELETE /api/classes/7/members/01FE24BCS034', [204, null]);
  const takeOut = async () => {
    await press(button(row('student-rows'), 'Take out'));
    await yes();
    assert.match(says(), /is out of the class/);
  };
  await takeOut();
  await press(byId('add-one'));
  env.server.on('POST /api/classes/7/members', [200, { ...ADDED, added: 1 }]);
  await yes();
  assert.equal(says(), '');
  await takeOut();
  await press(byId('rename'));
  env.server.on('PUT /api/classes/7', [200, { class_id: 7, name: '5A' }]);
  await yes();
  assert.equal(says(), '');
  await takeOut();
  await made(env);
  assert.equal(says(), '');
});

test('a personal code is off the page before the class code goes on the projector, and the page says so', async () => {
  const env = await classPage({ members: [student('01FE24BCS034')] });
  await made(env);
  env.server.on('POST /api/classes/7/signup', [500, null]);
  await press(byId('open-signup'));
  assert.match(byId('code-box').textContent, /EFGH/);  // the sign up is not open: nobody else reads it
  env.server.on('POST /api/classes/7/signup', () => {
    env.data = { ...env.data, signup: OPEN };
    return [200, OPEN];
  });
  await press(byId('open-signup'));
  assert.doesNotMatch(env.document.body.textContent, /EFGH/);
  assert.equal(byId('code-box').hidden, true);
  assert.match(says(), /personal code.*taken off/);
  await env.clock.advance(5000);
  assert.match(says(), /personal code.*taken off/);
});

test("the panel names the address to open, and never this PC's own name for itself", async () => {
  await classPage({ signup: OPEN }, { host: '10.0.0.5:8000' });
  assert.match(byId('signup-panel').textContent, /10\.0\.0\.5:8000/);
  for (const host of ['127.0.0.1:8000', 'localhost:8000']) {
    await classPage({ signup: OPEN }, { host });
    assert.doesNotMatch(byId('signup-panel').textContent, /localhost|127\.0\.0\.1/);
    assert.match(byId('signup-panel').textContent, /this server's address/);
  }
});

// --- those who wait ---------------------------------------------------------------------------------------------------

test('who waits is listed with the time and the address, and no list stands there for nobody', async () => {
  await classPage({ waiting: [waits('01FE24BCS099')] });
  assert.equal(byId('waiting').hidden, false);
  assert.deepEqual(rows('waiting-rows')[0].slice(0, 4), ['01FE24BCS099', 'no name yet', '15:29:00', '10.0.0.9']);
  await classPage();
  assert.equal(byId('waiting').hidden, true);
});

test('Accept asks for the name first, sends it, and reads the class again', async () => {
  const env = await classPage({ waiting: [waits('01FE24BCS099')] });
  await press(button(row('waiting-rows'), 'Accept'));
  assert.match(question().textContent, /01FE24BCS099/);
  assert.match(question().textContent, /password they chose/);
  assert.deepEqual(unlabelled(question()), []);
  assert.equal(env.document.activeElement.id, 'ask-name');
  assert.equal(env.server.sent('POST /api/people/01FE24BCS099/accept').length, 0);
  env.server.on('POST /api/people/01FE24BCS099/accept', [400, { error: 'is missing', field: 'name' }]);
  await yes();
  assert.equal(byId('ask-name-error').textContent, 'is missing');
  assert.equal(question().open, true);
  env.server.on('POST /api/people/01FE24BCS099/accept', [200, { user_id: '01FE24BCS099', name: 'Meena K', status: 'active' }]);
  type(byId('ask-name'), 'Meena K');
  await yes();
  assert.deepEqual(env.server.sent('POST /api/people/01FE24BCS099/accept')[1].json, { name: 'Meena K' });
  assert.equal(question(), null);
  assert.equal(env.server.sent(READ).length, 2);
  assert.match(says(), /Meena K.*accepted/i);
});

test('Refuse says what it ends and that the USN can be taken again, and Cancel sends nothing', async () => {
  const env = await classPage({ waiting: [waits('01FE24BCS099')] });
  await press(button(row('waiting-rows'), 'Refuse'));
  assert.match(question().textContent, /01FE24BCS099/);
  assert.match(question().textContent, /password/);
  assert.match(question().textContent, /personal code/);
  await press(byId('ask-no'));
  assert.equal(question(), null);
  assert.equal(env.server.requests.length, 2);
  env.server.on('POST /api/people/01FE24BCS099/refuse', [200, { user_id: '01FE24BCS099', name: null, status: 'new' }]);
  await press(button(row('waiting-rows'), 'Refuse'));
  await yes();
  assert.equal(env.server.sent('POST /api/people/01FE24BCS099/refuse').length, 1);
  assert.match(says(), /01FE24BCS099.*refused/i);
});

test('a refusal of the server stands in the question, which stays', async () => {
  const env = await classPage({ waiting: [waits('01FE24BCS099', { name: 'Meena' })] });
  await press(button(row('waiting-rows'), 'Accept'));
  assert.equal(byId('ask-name').value, 'Meena');
  env.server.on('POST /api/people/01FE24BCS099/accept', [409, { error: 'a class has at most 500 students, and this would make 501' }]);
  await yes();
  assert.match(byId('ask-said').textContent, /at most 500/);
  env.server.on('POST /api/people/01FE24BCS099/accept', 'fail');
  await yes();
  assert.match(byId('ask-said').textContent, /did not answer/);
  assert.equal(question().open, true);
});

test('100 who wait say that no more can, and what to do for a student', async () => {
  const many = (n) => Array.from({ length: n }, (_, k) => waits(`1A${k}`));
  await classPage({ waiting: many(99) });
  assert.equal(byId('waiting-full').hidden, true);
  await classPage({ waiting: many(100) });
  assert.equal(byId('waiting-full').hidden, false);
  assert.match(byId('waiting-full').textContent, /class list/);
});

// --- a personal code ---------------------------------------------------------------------------------------------------

async function made(env, id = '01FE24BCS034') {
  env.server.on(`POST /api/people/${id}/code`, [201, { user_id: id, code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' }]);
  await press(button(row(id === '01FE24BCS034' ? 'student-rows' : 'waiting-rows'), 'Personal code'));
  const asked = question().textContent;
  await yes();
  return asked;
}

test("the question before a personal code says that the password stops working at once, in every class", async () => {
  for (const status of ['active', 'new']) {
    const env = await classPage({ members: [student('01FE24BCS034', { status })] });
    const asked = await made(env);
    assert.match(asked, /Asha Rao/);
    assert.match(asked, /01FE24BCS034/);
    assert.match(asked, /stops working at once, in every class/, status);
  }
  const env = await classPage({ waiting: [waits('01FE24BCS099')] });
  assert.match(await made(env, '01FE24BCS099'), /stops working at once, in every class/);
  assert.equal(env.server.sent('POST /api/people/01FE24BCS099/code').length, 1);
});

test('the question says what becomes of an account that waits: a member stays in the class', async () => {
  let env = await classPage({ waiting: [waits('01FE24BCS099')] });
  assert.match(await made(env, '01FE24BCS099'), /waits for nobody and is in no class/);
  env = await classPage({ members: [student('01FE24BCS034', { status: 'waiting' })] });  // with another class's code
  const asked = await made(env);
  assert.match(asked, /waits for nobody and stays in the class/);
  assert.doesNotMatch(asked, /no class/);
});

test('while the class code is on the screen, the question warns that everybody will see the personal one', async () => {
  let env = await classPage({ signup: OPEN, members: [student('01FE24BCS034')] });
  assert.match(await made(env), /projector/);
  env = await classPage({ members: [student('01FE24BCS034')] });
  assert.doesNotMatch(await made(env), /projector/);
});

test('a personal code is shown once, in groups, stays through a refresh, and Done takes it away', async () => {
  const env = await classPage({ signup: OPEN, members: [student('01FE24BCS034')] });
  await made(env);
  assert.equal(byId('code-box').hidden, false);
  assert.match(byId('code-box').textContent, /ABCD EFGH 2345/);
  assert.match(byId('code-box').textContent, /Asha Rao/);
  assert.match(byId('code-box').textContent, /17 Dec 15:30/);
  assert.equal(env.document.activeElement.id, 'code-box');
  await env.clock.advance(5000);
  assert.match(byId('code-box').textContent, /ABCD EFGH 2345/);
  await press(byId('code-done'));
  assert.equal(byId('code-box').hidden, true);
  assert.doesNotMatch(env.document.body.textContent, /EFGH/);
});

test('leaving the page empties the personal code, so Back has none to show', async () => {
  const env = await classPage({ members: [student('01FE24BCS034')] });
  await made(env);
  assert.match(env.document.body.textContent, /EFGH/);
  env.window.dispatchEvent(new FakeEvent('pagehide', { persisted: true }));
  assert.doesNotMatch(env.document.body.textContent, /EFGH/);
  assert.equal(byId('code-box').hidden, true);
});

test('a code that comes after its question was closed is still shown: nobody could read it again', async () => {
  const env = await classPage({ members: [student('01FE24BCS034')] });
  await press(button(row('student-rows'), 'Personal code'));
  submit(byId('ask-form'));
  await flush();
  question().close();
  env.server.pending('POST /api/people/01FE24BCS034/code')[0].answer(201,
    { user_id: '01FE24BCS034', code: 'ABCDEFGH2345', expires_at: '2026-12-17T10:00:00+00:00' });
  await flush();
  assert.match(byId('code-box').textContent, /ABCD EFGH 2345/);
});

// --- the students ------------------------------------------------------------------------------------------------------

test('the students stand with their state, when and from where, and never a null', async () => {
  const env = await classPage({ members: [student('01FE24BCS034'), student('01FE24BCS035', { name: null, status: 'new', at: null, address: null }),
    student('01FE24BCS036', { status: 'waiting' }), student('01FE24BCS037', { status: 'blocked' })] });
  assert.deepEqual(rows('student-rows').map((cells) => cells.slice(0, 5)), [
    ['01FE24BCS034', 'Asha Rao', 'active', '15:28:00', '10.0.0.7'],
    ['01FE24BCS035', 'no name yet', 'no password yet', '', ''],
    ["01FE24BCS036", 'Asha Rao', "waitingwith another class's code: a personal code gives the account back", '15:28:00', '10.0.0.7'],
    ['01FE24BCS037', 'Asha Rao', 'blocked', '15:28:00', '10.0.0.7']]);
  assert.doesNotMatch(env.document.body.textContent, /null|undefined/);
  assert.equal(tagged(row('student-rows'), 'a')[0].href, '/person.html?id=01FE24BCS034');
  assert.match(byId('student-summary').textContent, /4 students, 3 signed up/);
  assert.equal(button(row('student-rows', 3), 'Personal code'), undefined);  // a blocked account gets none
});

test('an empty class says what to do first', async () => {
  await classPage();
  assert.match(byId('student-summary').textContent, /class list/);
  assert.equal(byId('students-table').hidden, true);
});

test('Take out asks, says that the account stays, and removes the row', async () => {
  const env = await classPage({ members: [student('01FE24BCS034')] });
  await press(button(row('student-rows'), 'Take out'));
  assert.match(question().textContent, /Asha Rao/);
  assert.match(question().textContent, /account.*stay/);
  env.server.on('DELETE /api/classes/7/members/01FE24BCS034', () => {
    env.data = { ...env.data, members: [] };
    return [204, null];
  });
  await yes();
  assert.equal(byId('students-table').hidden, true);
});

test('Take out tells a teacher, and no administrator, that they no longer see the account', async () => {
  for (const [role, told] of [['faculty', true], ['administrator', false]]) {
    await classPage({ members: [student('01FE24BCS034')] }, { role });
    await press(button(row('student-rows'), 'Take out'));
    assert.equal(/no longer see/.test(question().textContent), told, role);
  }
});

test('a refresh keeps the focus on a button and an open question', async () => {
  const env = await classPage({ signup: OPEN, members: [student('01FE24BCS034'), student('01FE24BCS035')] });
  const focused = button(row('student-rows', 1), 'Take out');
  focused.focus();
  env.data = { ...env.data, members: [student('01FE24BCS033'), ...env.data.members] };
  await env.clock.advance(5000);
  assert.equal(env.document.activeElement === focused, true);
  await press(button(row('student-rows', 2), 'Personal code'));
  await env.clock.advance(5000);
  assert.equal(question().open, true);
});

// --- the class list -----------------------------------------------------------------------------------------------------

const LIST = 'POST /api/classes/7/list';
const ADDED = { added: 0, already: 0, new_accounts: 0, accepted: [], names_kept: [], not_in_file: [], read_as: 'UTF-8' };

const BYTES = new TextEncoder().encode('USN,Name\r\n01FE24BCS034,Asha Rao\r\n').buffer;

async function choose(size = 100, read = async () => BYTES) {
  await press(byId('add-list'));
  const file = { name: '5A.csv', size, arrayBuffer: read };
  byId('ask-file').files = [file];
  await yes();
  return file;
}

test('the class list goes as it is, and the answer says what it did', async () => {
  const env = await classPage();
  env.server.on(LIST, [200, { ...ADDED, added: 58, already: 2, new_accounts: 55, accepted: ['01FE24BCS099'],
    names_kept: [{ user_id: '01FE24BCS034', name: 'Asha Rao', in_file: 'Asha R' }], not_in_file: [{ user_id: '01FE24BCS001', name: null }] }]);
  await choose();
  const [sent] = env.server.sent(LIST);
  assert.equal(sent.body === BYTES, true);
  assert.equal(sent.headers['content-type'], 'text/csv');
  const said = byId('list-said').textContent;
  for (const wanted of [/58 students joined/, /2 were in it already/, /55/, /01FE24BCS099/, /Asha R\b.*Asha Rao|Asha Rao.*Asha R\b/,
    /01FE24BCS001/, /nobody was taken out/i]) assert.match(said, wanted);
  assert.doesNotMatch(said, /null|Windows/);
  assert.equal(env.server.sent(READ).length, 2);
});

test('a list that was not UTF-8 asks for a look at the names', async () => {
  const env = await classPage();
  env.server.on(LIST, [200, { ...ADDED, added: 1, new_accounts: 1, read_as: 'Windows-1252' }]);
  await choose();
  assert.match(byId('list-said').textContent, /Windows-1252.*names/);
});

test('no file, one that is too large, and a bad line are said in the question', async () => {
  const env = await classPage();
  await press(byId('add-list'));
  assert.deepEqual(unlabelled(question()), []);
  await yes();
  assert.match(byId('ask-file-error').textContent, /choose/);
  await press(byId('ask-no'));
  await choose(262145);
  assert.match(byId('ask-file-error').textContent, /256 KiB/);
  assert.equal(env.server.sent(LIST).length, 0);
  await press(byId('ask-no'));
  env.server.on(LIST, [400, { error: 'line 3: the name of 01FE24BCS035 is missing', field: 'file' }]);
  await choose(262144);
  assert.equal(byId('ask-file-error').textContent, 'line 3: the name of 01FE24BCS035 is missing');
});

test('a file that was saved again since it was chosen has to be chosen again, and the server is not blamed', async () => {
  const env = await classPage();
  await choose(100, async () => { throw new DOMException('changed', 'NotReadableError'); });  // as Edge answers
  assert.match(byId('ask-file-error').textContent, /choose it again/);
  assert.equal(env.server.sent(LIST).length, 0);
  assert.doesNotMatch(question().textContent, /did not answer/);
  env.server.on(LIST, [200, { ...ADDED, added: 1, new_accounts: 1 }]);
  byId('ask-file').files = [{ name: '5A.csv', size: 100, arrayBuffer: async () => BYTES }];
  await yes();
  assert.match(byId('list-said').textContent, /1 student joined/);
});

test('one student is added by USN and name', async () => {
  const env = await classPage();
  const ADD = 'POST /api/classes/7/members';
  await press(byId('add-one'));
  type(byId('ask-user_id'), '01fe24bcs034');
  type(byId('ask-name'), 'Asha Rao');
  env.server.on(ADD, [400, { error: 'TOTAL is not a USN: it has no digit', field: 'user_id' }]);
  await yes();
  assert.match(byId('ask-user_id-error').textContent, /no digit/);
  env.server.on(ADD, [200, { ...ADDED, added: 1, names_kept: [{ user_id: '01FE24BCS034', name: 'Asha R', in_file: 'Asha Rao' }] }]);
  await yes();
  assert.deepEqual(env.server.sent(ADD)[1].json, { user_id: '01fe24bcs034', name: 'Asha Rao' });
  assert.match(byId('list-said').textContent, /1 student joined/);
  assert.match(byId('list-said').textContent, /Asha R/);
});

// --- the page itself ----------------------------------------------------------------------------------------------------

test('the class is renamed, and a name that is taken stands beside the field', async () => {
  const env = await classPage();
  await press(byId('rename'));
  assert.equal(byId('ask-name').value, '5A');
  type(byId('ask-name'), '5B');
  env.server.on('PUT /api/classes/7', [409, { error: 'another class of this teacher has that name', field: 'name' }]);
  await yes();
  assert.match(byId('ask-name-error').textContent, /another class/);
  env.server.on('PUT /api/classes/7', () => {
    env.data = { ...env.data, name: '5B' };
    return [200, { class_id: 7, name: '5B' }];
  });
  await yes();
  assert.equal(tagged(byId('main'), 'h1')[0].textContent, '5B');
});

test('an administrator reads whose class it is', async () => {
  await classPage({}, { role: 'administrator' });
  assert.match(byId('main').textContent, /Dr\. Rao/);
});

test('a class that is not there, and an address without one, lead back to the classes', async () => {
  for (const options of [{ reply: [404, { error: 'not found' }] }, { search: '?id=x' }, { search: '' }]) {
    const env = await classPage({}, options);
    assert.match(byId('main').textContent, /No class/);
    assert.ok(tagged(byId('main'), 'a').some((link) => link.href === '/classes.html'));
    assert.equal(env.clock.pending, 0);
  }
});

test('every text of the server is text', async () => {
  const hostile = '<img src=x onerror=alert(1)>';
  const env = await classPage({ name: hostile, signup: OPEN, members: [student('01FE24BCS034', { name: hostile })],
    waiting: [waits('01FE24BCS099', { name: hostile, address: hostile })] });
  await press(button(row('waiting-rows'), 'Accept'));
  assert.ok(env.document.body.textContent.includes(hostile));
  assert.equal(tagged(env.document.body, 'img').length, 0);
});
