// The words, numbers and times the pages share (C-3): one thing has one name on every page and in the exported file
// (tests/web/test_pages.py compares KINDS and LANGUAGES with app/e4_monitoring/joblog.py's).
import { runtime } from './api.js';

export const KINDS = { code_run: 'Run', code_eval: 'Submit', python_ml: 'Python ML' };  // a benchmark type is its own name
export const LANGUAGES = { c: 'C', cpp: 'C++', java: 'Java', py: 'Python' };
// Why an attempt ended (attempts.end_reason) and what a case came to (test_results.verdict)
export const ENDINGS = { completed: 'completed', timeout: 'time limit', memory_limit: 'memory limit', crash: 'crash',
  cancelled: 'cancelled', worker_lost: 'worker lost', not_started: 'never started' };
export const CASES = { AC: 'accepted', WA: 'wrong answer', TLE: 'time limit', RE: 'runtime error' };
// An account's state (users.status), and what happened to it (account_events.kind; tests/web/test_pages.py compares them)
export const ACCOUNTS = { new: 'no password yet', waiting: 'waiting', active: 'active', blocked: 'blocked' };
export const EVENTS = { created: 'Account made', signed_up: 'Signed up', accepted: 'Accepted', refused: 'Refused',
  named: 'Name changed', blocked: 'Blocked', unblocked: 'Unblocked', code_made: 'Personal code made',
  code_used: 'Personal code used', password_reset: 'Password reset', joined: 'Joined', left: 'Left' };
const TIME_LIMIT = 'Time Limit Exceeded';  // the judge's words for it, before the count of cases passed
const WAITING = { admitted: 'queued', allocated: 'running' };

export const named = (table, key) => (Object.hasOwn(table, key) ? table[key] : String(key ?? ''));
// A person as a page names them: nobody has given a name to every account.
export const isName = (name) => typeof name === 'string' && name !== '';
export const nameOf = (name) => (isName(name) ? name : 'no name yet');
export const whoIs = (id, name) => (isName(name) ? `${name}, ${id}` : String(id));
export const number = (n) => (Number.isFinite(n) ? n.toLocaleString('en-US') : String(n ?? ''));

// The state as the job log and its filters name it (D-320): how the job last ended, else where it is.
export const shown = (job) => String(job.outcome ?? named(WAITING, job.state));

// What a state alone does not say: the verdict, or why the job's last attempt ended before it had one.
export function verdictOf(job) {
  if (job.verdict !== null && job.verdict !== undefined) return String(job.verdict);
  return ['completed', 'cancelled'].includes(job.end_reason) ? '' : named(ENDINGS, job.end_reason);
}

// A Submit's verdict that is a time limit: a case that timed out has no measured peak, so the job's is a least (D-340).
export const timedOut = (verdict) => String(verdict ?? '').startsWith(TIME_LIMIT);

export function waited(seconds) {
  if (!Number.isFinite(seconds)) return '';
  const whole = Math.round(seconds);
  if (whole < 60) return `${whole} s`;
  if (whole < 3600) return `${Math.floor(whole / 60)} min ${whole % 60} s`;
  return `${Math.floor(whole / 3600)} h ${Math.floor((whole % 3600) / 60)} min`;
}

function read(at) {
  const time = typeof at === 'string' ? new Date(at) : null;
  return time === null || Number.isNaN(time.getTime()) ? null : time;
}

// The time of day of a server's time, in the browser's zone.
export function clock(at) {
  return read(at)?.toLocaleTimeString('en-GB') ?? '';
}

// A server's time with its day, and its year when it is not this one; the time alone on the same day as `after`.
export function moment(at, after = null) {
  const time = read(at);
  if (time === null) return '';
  if (read(after)?.toDateString() === time.toDateString()) return clock(at);
  const year = time.getFullYear() === new Date(runtime.now()).getFullYear() ? {} : { year: 'numeric' };
  return `${time.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', ...year })} ${clock(at)}`;
}

// moment() without its seconds.
export const minutes = (at, after = null) => moment(at, after).slice(0, -3);
