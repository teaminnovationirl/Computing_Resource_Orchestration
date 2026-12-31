// table.js (C-3): a table in a region of its own that takes the focus, so the keyboard can scroll it; rows kept from
// one drawing to the next by their key, so a focused link and a selected text survive a refresh.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { install, tagged } from './fakes.mjs';
import { drawRows, studentCell, table } from '../../../web/js/table.js';

const cellsOf = (job) => [{ text: job.id, class: 'num', href: `/job.html?id=${job.id}`, label: 'Job' }, job.user];
const keyOf = (job) => job.id;
const JOB = (id, user = 'u1') => ({ id, user });

function drawn(...jobs) {
  const env = install();
  const wrap = table('rows', 'Running jobs', [['Job', 'num'], ['Student']]);
  env.document.body.append(wrap);
  const body = env.document.getElementById('rows');
  drawRows(body, jobs, keyOf, cellsOf);
  return { env, wrap, body, links: () => tagged(body, 'a'), texts: () => body.children.map((row) => row.textContent) };
}

test('a table is a labelled region that takes the focus, with a header for each column', () => {
  const { wrap } = drawn();
  assert.equal(wrap.getAttribute('role'), 'region');
  assert.equal(wrap.getAttribute('aria-label'), 'Running jobs');
  assert.equal(wrap.tabIndex, 0);
  assert.deepEqual(tagged(wrap, 'th').map((th) => [th.textContent, th.scope, th.className]),
    [['Job', 'col', 'num'], ['Student', 'col', '']]);
});

test('its parts keep their roles when a narrow screen lays them out as blocks', () => {
  const { wrap, body } = drawn(JOB(7));
  const roles = (tag) => [...new Set(tagged(wrap, tag).map((node) => node.getAttribute('role')))];
  assert.deepEqual(['table', 'thead', 'tbody', 'tr', 'th', 'td'].map((tag) => roles(tag).join()),
    ['table', 'rowgroup', 'rowgroup', 'row', 'columnheader', 'cell']);
  assert.equal(body.children.length, 1);
});

test('a cell is a text or a link, with its class and its label', () => {
  const { body, links } = drawn(JOB(7, '<b>u</b>'));
  const [job, student] = body.children[0].children;
  assert.deepEqual([job.className, job.getAttribute('data-label'), job.textContent], ['num', 'Job', '7']);
  assert.equal(links()[0].href, '/job.html?id=7');
  assert.equal(student.textContent, '<b>u</b>');
  assert.equal(tagged(body, 'b').length, 0);
});

test('a row that stays keeps its focused link, wherever the others go', () => {
  const { env, wrap, body, links, texts } = drawn(JOB(3), JOB(2), JOB(1));
  const link = links()[1];
  link.focus();
  for (const jobs of [[JOB(3), JOB(2, 'u2'), JOB(1)], [JOB(4), JOB(3), JOB(2)], [JOB(2), JOB(5)], [JOB(5), JOB(4), JOB(2)]]) {
    drawRows(body, jobs, keyOf, cellsOf);
    assert.deepEqual(texts(), jobs.map((job) => `${job.id}${job.user}`));
    assert.equal(env.document.activeElement === link, true, texts().join());
  }
  drawRows(body, [JOB(5)], keyOf, cellsOf);
  assert.equal(env.document.activeElement === wrap, true);  // its job is gone: the table takes the focus, not the page
});

test('drawing never takes the focus from elsewhere', () => {
  const { env, wrap, body } = drawn(JOB(1));
  wrap.focus();
  drawRows(body, [JOB(2), JOB(1)], keyOf, cellsOf);
  assert.equal(env.document.activeElement === wrap, true);
});

test('an unchanged text is left alone, so a selection in it stays', () => {
  const { body } = drawn(JOB(1), JOB(2));
  const before = body.children.map((row) => row.children[1].firstChild);
  drawRows(body, [JOB(1), JOB(2, 'u9')], keyOf, cellsOf);
  assert.deepEqual(body.children.map((row, n) => row.children[1].firstChild === before[n]), [true, false]);
});

test('the name of a student is one piece beside the USN, and is left alone while it stays', () => {
  const { body } = drawn();
  const draw = (id, name) => drawRows(body, [{ id: 1 }], keyOf, () => [studentCell(id, name)]);
  const cell = () => body.children[0].children[0];
  draw('1RV23CS056', 'Farhan Hegde');
  assert.equal(cell().textContent, '1RV23CS056 Farhan Hegde');
  assert.equal(cell().className, 'student');
  const [name] = cell().children;
  assert.deepEqual([name.className, name.textContent], ['whole', 'Farhan Hegde']);  // app.css keeps .whole in one piece
  draw('1RV23CS056', 'Farhan Hegde');
  assert.equal(cell().children[0], name);
  draw('1RV23CS056', 'Farhan S Hegde');
  assert.equal(cell().textContent, '1RV23CS056 Farhan S Hegde');
  for (const none of [null, undefined, '', 7]) {
    draw('1RV23CS056', none);
    assert.deepEqual([cell().textContent, cell().children.length], ['1RV23CS056', 0]);
  }
  draw(null, undefined);
  assert.equal(cell().textContent, '');
});

test('a key that comes twice makes two rows, and neither outlives its item', () => {
  const { body, texts } = drawn(JOB(1, 'a'), JOB(1, 'b'));
  assert.deepEqual(texts(), ['1a', '1b']);
  drawRows(body, [JOB(1, 'c')], keyOf, cellsOf);
  assert.deepEqual(texts(), ['1c']);
  drawRows(body, [], keyOf, cellsOf);
  assert.equal(body.children.length, 0);
});

test('a cell may hold an element of its own, made again at each drawing', () => {
  const env = install();
  env.document.body.append(table('rows', 'Jobs', [['Memory']]));
  const body = env.document.getElementById('rows');
  for (const text of ['38 of 256', '40 of 256']) {
    drawRows(body, [1], (n) => n, () => [{ node: Object.assign(env.document.createElement('p'), { textContent: text }) }]);
    assert.equal(body.textContent, text);
    assert.equal(tagged(body, 'p').length, 1);
  }
});
