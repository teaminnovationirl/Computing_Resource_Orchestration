// The console's alerts and events (C-1c, D-359; docs/plans/C-1c.md, Design 3). The alerts are drawn like the lamp panel of
// a control room: a solid lamp while one holds, a hollow one afterwards, always with the words, which are the server's
// (app/e4_monitoring/alerts.py), so every page shows the same ones. The whole list comes over the live line and with the
// status read; the newer one wins. Above it stands how long ago the server checked itself: when the reads fail or get no
// answer, the page's own steady clock lets that age grow; the words then say whether the live line still brings what is
// new. A screen reader hears of a new alert that holds, and of nothing else here. The events are the last ones of the live
// line with their delay. Every server text is text. The numbers here are proposals.
import { runtime } from './api.js';
import { append, attr, el, put, setHref } from './dom.js';
import { drawRows, table } from './table.js';
import { clock, minutes, number, waited } from './words.js';

const SILENT_S = 15;  // past it the age is red, as watchdog_silent is raised (hub.py's WATCHDOG_SILENT_S)
const LATE_S = 2;  // an event that took longer is marked
const HEARD_S = 25;  // the live line brings something each 20 s at least, a ping: past it nothing is promised of it
const FRESH_S = 7;  // a read each 5 s (board.js's POLL_S) has answered by then, or the age it brought is old
const EARLIER = 5;  // of those that no longer hold, shown before the button is pressed
const KEPT_S = 86400;  // how long the server's list goes back (alerts.py's KEPT_S)
const EVENTS = 50;

const textOf = (value) => (typeof value === 'string' ? value : '');

function whenOf(alert, today) {
  const from = minutes(alert.since, today);
  const to = minutes(alert.until, today);
  const span = to === '' || to === from ? from : `${from} to ${to}`;
  if (alert.state === 'holds') return `Holds since ${from}`;
  if (alert.state === 'over') return `Over: ${span}`;
  if (!(alert.times > 1)) return `Happened at ${from}`;
  return `Happened ${number(alert.times)} times${span === from ? ' at' : ','} ${span}`;
}

function entry() {
  const parts = { when: el('p', { class: 'alert-when' }), what: el('span'), job: el('a', { hidden: true }),
    todo: el('p', { class: 'alert-do' }), facts: el('p', { class: 'alert-facts' }) };
  const node = el('li', { class: 'alert' }, el('span', { class: 'lamp', aria: { hidden: 'true' } }), parts.when,
    el('div', { class: 'alert-words' }, el('p', { class: 'alert-what' }, parts.what, ' ', parts.job), parts.todo,
      parts.facts));
  return { node, parts };
}

// The numbers and the address stand last: the words of what to do speak of the address and the line below.
function fill({ node, parts }, alert, today) {
  node.className = alert.state === 'holds' ? 'alert holds' : 'alert';
  put(parts.when, whenOf(alert, today));
  put(parts.what, textOf(alert.what) || `Something went wrong in the server: ${textOf(alert.kind)}`);
  const job = Number.isSafeInteger(alert.job_id);
  parts.job.hidden = !job;
  if (job) {
    put(parts.job, `Job ${alert.job_id}`);
    setHref(parts.job, `/job.html?id=${alert.job_id}`);
  }
  put(parts.todo, textOf(alert.do) && `What to do: ${alert.do}`);
  put(parts.facts, [['Details', alert.detail], ['Address', alert.address]].filter(([, value]) => textOf(value) !== '')
    .map(([name, value]) => `${name}: ${value}`).join('. '));
}

// Appends the section to main; title is the page's, for the tab. show(list): the server's list, from either way;
// age(seconds, asked): the watchdog's, null while none runs, and when it was asked for on runtime.steady(); failed(): the
// status read failed; live(kind): connectLive's status. say(words) tells a screen reader; heardAgoS() is connectLive's.
export function alertsPart(main, title, say, heardAgoS) {
  const heading = el('h2', { id: 'alerts-title', tabIndex: -1 }, 'Alerts');
  const check = el('p', { id: 'server-check', class: 'server-check' });
  const quiet = el('p', { id: 'alerts-quiet', class: 'summary', hidden: true });
  const list = el('ul', { id: 'alerts-list', class: 'alerts-list', role: 'list' });
  const earlier = el('button', { type: 'button', id: 'alerts-earlier', class: 'quiet', hidden: true });
  const more = el('p', { id: 'alerts-more', class: 'summary', hidden: true });
  append(main, el('section', { class: 'alerts', aria: { labelledby: 'alerts-title' } },
    el('div', { class: 'alerts-head' }, heading, check), quiet, list, earlier, more));

  let shown = null;  // the newest list
  let rows = new Map();  // an entry's id: its elements
  let all = false;
  let up = false;  // the live line
  let frozen = false;  // by the browser, to save power: no timer and no message runs
  let read = null;  // the last good status read: {age, at}, at: when it was asked for
  let failing = false;
  let asking = false;  // back in view, and nothing answered yet
  let freshFrom = runtime.steady();  // the last good read, or the page's return into view
  let timer = null;

  function titled() {
    const rests = (!up || frozen) && document.visibilityState !== 'visible';
    const holding = shown === null ? 0 : shown.alerts.filter((alert) => alert.state === 'holds').length;
    const mark = rests ? '(paused) ' : holding > 0 ? `(${holding}) ` : '';
    document.title = `${mark}${title}`;
  }

  function draw() {
    const holding = shown.alerts.filter((alert) => alert.state === 'holds');
    const others = shown.alerts.filter((alert) => alert.state !== 'holds');
    const hidden = Math.max(0, others.length - EARLIER);
    const drawn = new Map();
    for (const alert of [...holding, ...(all ? others : others.slice(0, EARLIER))]) {
      const row = rows.get(alert.id) ?? entry();
      fill(row, alert, shown.at);
      drawn.set(alert.id, row);
    }
    rows = drawn;
    const nodes = [...drawn.values()].map((row) => row.node);
    const held = document.activeElement;
    const inside = held !== null && list.contains(held);
    if (nodes.length !== list.children.length || nodes.some((node, n) => list.children[n] !== node)) {
      list.replaceChildren(...nodes);
    }
    if (inside && document.activeElement !== held) (list.contains(held) ? held : heading).focus({ preventScroll: true });
    const old = Date.parse(shown.at) - Date.parse(shown.started_at) >= KEPT_S * 1000;
    put(quiet, old ? 'No alerts in the last 24 hours.'
      : `No alerts since the server started at ${minutes(shown.started_at, shown.at)}.`);
    if (hidden === 0 && document.activeElement === earlier) heading.focus({ preventScroll: true });
    earlier.hidden = hidden === 0;
    put(earlier, all ? 'Show fewer' : `Show ${hidden} earlier ${hidden === 1 ? 'alert' : 'alerts'}`);
    attr(earlier, 'aria-expanded', all);
    more.hidden = !(shown.more > 0);
    put(more, more.hidden ? '' : shown.more === 1 ? '1 more is not shown. It stands in server.log.'
      : `${number(shown.more)} more are not shown. They stand in server.log.`);
    titled();
  }

  // How long ago the server checked itself. While reads come it is what the last one said, so it does not count up and
  // down; once they fail, or FRESH_S after the last one, it grows by the page's own clock.
  function tell() {
    const now = runtime.steady();
    const stale = failing || now - freshFrom > FRESH_S * 1000;
    const heard = up ? heardAgoS() : null;
    const hears = heard !== null && heard < HEARD_S;  // an open line that brings nothing may be a PC that is gone
    const unanswered = `The server does not answer this page in time. ${
      hears ? 'New alerts still come over the live line.' : 'New problems may not show here.'}`;
    let words;
    let silent = true;
    if (!stale && (asking || read === null)) {
      words = asking ? 'Asking the server again.' : 'Asking the server.';
      silent = false;
    } else if (read === null) {
      words = shown === null ? 'The server has not answered. Whether it has alerts is not known.' : unanswered;
    } else if (read.age === null) {
      words = stale ? unanswered : "The server's own checks do not run. New problems may not show here.";
    } else {
      const age = read.age + (stale ? (now - read.at) / 1000 : 0);
      silent = age > SILENT_S;
      if (!silent) words = `The server checked itself ${waited(age)} ago.`;
      else if (!stale) words = `The server last checked itself ${waited(age)} ago. New problems may not show here.`;
      else if (hears) words = unanswered;
      else words = `This page last heard ${waited(age)} ago that the server checks itself. New problems may not show here.`;
    }
    put(check, words);
    check.classList.toggle('silent', silent);
    quiet.hidden = shown === null || shown.alerts.length > 0 || shown.more > 0 || (silent && !hears);
  }

  function seen() {
    titled();
    if (timer !== null) runtime.clearInterval(timer);
    timer = null;
    if (document.visibilityState !== 'visible') return;  // no reads either
    freshFrom = runtime.steady();
    failing = false;
    asking = shown !== null || read !== null;
    timer = runtime.setInterval(tell, 1000);
    tell();
  }

  function freeze(now) {
    frozen = now;
    titled();
  }

  // Not the first list's: those were there before.
  function announce(next) {
    const same = next.started_at === shown.started_at;
    const known = new Set(same ? shown.alerts.filter((alert) => alert.state === 'holds').map((alert) => alert.id) : []);
    const fresh = next.alerts.filter((alert) => alert.state === 'holds' && !known.has(alert.id));
    if (fresh.length > 0) say(fresh.length === 1 ? `New alert: ${textOf(fresh[0].what)}` : `${fresh.length} new alerts.`);
  }

  earlier.addEventListener('click', () => {
    all = !all;
    draw();
  });
  document.addEventListener('visibilitychange', seen);
  document.addEventListener('freeze', () => freeze(true));
  document.addEventListener('resume', () => freeze(false));
  seen();

  return {
    // Within one run of the server the higher rev is the newer list; another started_at is a server started again.
    show(next) {
      if (next === null || typeof next !== 'object' || !Array.isArray(next.alerts)) return;
      if (shown !== null && next.started_at === shown.started_at && !(next.rev >= shown.rev)) return;
      if (shown !== null && next.started_at !== shown.started_at) rows = new Map();  // its ids count from 1 again
      const list = { ...next, alerts: next.alerts.filter((alert) => alert !== null && typeof alert === 'object') };
      if (shown !== null) announce(list);
      shown = list;
      draw();
      tell();
    },
    age(seconds, asked) {
      failing = false;
      asking = false;
      freshFrom = asked;
      read = { age: Number.isFinite(seconds) ? seconds : null, at: asked };
      tell();
    },
    failed() {
      failing = true;
      asking = false;
      tell();
    },
    live(kind) {
      if (kind !== 'refused') up = kind === 'live';  // one topic refused: the line itself stands
      titled();
    },
  };
}

function nameOf(event) {
  if (event.type === 'capacity') return 'Capacity changed';
  if (event.type === 'admission') return 'Admission changed';
  if (event.type === 'job_state') return `Job ${event.job_id}: ${event.state}`;
  return String(event.type);
}

const seconds = (delay) => (delay === null ? 'not known' : `${delay.toFixed(1)} s`);

// Appends the section to main. add(event, delay): an event of the live line and how many seconds it took from its `at`
// to this page, null when the page cannot tell. live(kind): connectLive's status; without the line none come.
export function eventsPart(main) {
  const summary = el('p', { id: 'event-summary', class: 'summary' }, 'No event since this page opened.');
  append(main, el('section', { class: 'events', aria: { labelledby: 'events-title' } },
    el('h2', { id: 'events-title' }, 'Events'), summary,
    table('event-rows', 'Events table', [['Time'], ['Event'], ['Delay', 'num']])));
  let events = [];
  let count = 0;
  let body = null;
  let said = 'No event since this page opened.';
  let up = null;  // the live line; null before it was up for the first time
  let missed = false;

  function tell() {
    const line = up === false ? ' The live line is down, so none come now.'
      : missed ? ' Those of the time without the live line are missing.' : '';
    put(summary, `${said}${line}`);
  }

  return {
    live(kind) {
      if (kind === 'refused') return;
      if (kind === 'live') up = true;
      else if (up !== null || kind !== 'connecting') {
        up = false;
        missed = true;
      }
      tell();
    },
    add(event, delay) {
      body ??= document.getElementById('event-rows');
      if (body === null) return;  // the page was left for the login
      count += 1;
      events = [{ n: count, at: event.at, name: nameOf(event), delay }, ...events].slice(0, EVENTS);
      const late = (one) => one.delay !== null && one.delay > LATE_S;
      drawRows(body, events, (one) => one.n, (one) => [clock(one.at), one.name,
        { class: late(one) ? 'num late' : 'num', text: `${seconds(one.delay)}${late(one) ? ', late' : ''}` }]);
      const known = events.filter((one) => one.delay !== null);
      const slowest = known.reduce((most, one) => (most === null || one.delay > most.delay ? one : most), null);
      const many = events.filter(late).length;
      said = `${count > EVENTS ? `The last ${EVENTS} events`
        : `${count} ${count === 1 ? 'event' : 'events'} since this page opened`}.${
        slowest === null ? '' : ` The slowest: ${slowest.name}, ${seconds(slowest.delay)}.`}${
        many === 0 ? '' : ` ${many} came late, after more than ${LATE_S} s.`}`;
      tell();
    },
  };
}
