// words.js (C-3): the words, numbers and times every page shares, so that one thing has one name everywhere.
process.env.TZ = 'Asia/Kolkata';
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { install } from './fakes.mjs';
import { KINDS, LANGUAGES, clock, moment, named, number, shown, waited } from '../../../web/js/words.js';

test('a kind and a language by their names, and an unknown one as the server wrote it', () => {
  assert.deepEqual(['code_run', 'code_eval', 'python_ml', 'cpu_bound'].map((kind) => named(KINDS, kind)),
    ['Run', 'Submit', 'Python ML', 'cpu_bound']);
  assert.deepEqual(['c', 'cpp', 'java', 'py'].map((language) => named(LANGUAGES, language)), ['C', 'C++', 'Java', 'Python']);
  assert.equal(named(KINDS, 'constructor'), 'constructor');
  assert.equal(named(KINDS, null), '');
});

test('numbers with their thousands, and nothing for no number', () => {
  assert.deepEqual([0, 38, 16384, null, undefined].map(number), ['0', '38', '16,384', '', '']);
});

test('a length of time in seconds, minutes, then hours', () => {
  assert.deepEqual([0, 59.4, 59.6, 725.2, 3600, 93784, NaN].map(waited),
    ['0 s', '59 s', '1 min 0 s', '12 min 5 s', '1 h 0 min', '26 h 3 min', '']);
});

test("a time in the browser's zone: its day, its year only when it is another one, and no day twice", () => {
  const env = install();
  env.clock.t = Date.parse('2026-12-23T06:00:00Z');
  const at = '2026-12-11T05:12:07.123456+00:00';
  assert.equal(moment(at), '11 Dec 10:42:07');
  assert.equal(moment('2025-12-31T18:29:59Z'), '31 Dec 2025 23:59:59');
  assert.equal(moment('2025-12-31T18:30:00Z'), '1 Jan 00:00:00');
  assert.equal(moment('2026-12-11T05:12:09Z', at), '10:42:09');  // the same day as the time before it
  assert.equal(moment('2026-12-11T18:30:00Z', at), '12 Dec 00:00:00');
  assert.equal(clock(at), '10:42:07');
  for (const none of [null, undefined, '', 'yesterday']) assert.deepEqual([moment(none), clock(none)], ['', '']);
});

test('the state as the log and its filters name it: how a job last ended, else where it is', () => {
  const of = (state, outcome = null) => shown({ state, outcome });
  assert.deepEqual([of('queued'), of('admitted'), of('allocated'), of('running')],
    ['queued', 'queued', 'running', 'running']);
  assert.deepEqual([of('released', 'completed'), of('failed', 'failed'), of('released', 'cancelled')],
    ['completed', 'failed', 'cancelled']);
  assert.equal(of('released'), 'released');
});
