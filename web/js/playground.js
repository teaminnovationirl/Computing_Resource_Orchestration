// The playground (D-298, design 7): a Run of C, C++, Java or Python with one input, sent as FormData with its text
// field first (D-231); the code and the input sized before sending, the server's 400 still the authority. The job is
// followed by one read of GET /api/jobs/{id}, then by the user topic's job_state events; a state is applied only when
// its `at` is newer than the last one applied, to the microsecond (D-47), and a read applies every state the page
// missed, in the history's order (D-311). An end reads the result once, and the job again for its reason unless it
// completed; a job with no end by time_limit_s + 10 s after its last state is read once more, never again (section
// 15). A requeue (released, then queued again) is followed like a new start. Every output and server text is shown as
// text.
import { api, retryWaitMs, runtime, token } from './api.js';
import { attr, el, setText } from './dom.js';
import { atMicros, connectLive } from './live.js';
import { liveText, startPage } from './page.js';

const SOURCE_MAX_BYTES = 65536;  // copies of the server's SOURCE_MAX_BYTES and STDIN_MAX_BYTES (its 400 decides)
const STDIN_MAX_BYTES = 1048576;
const INPUT_SHOWN_MAX = 65536;  // characters of the input shown back: a browser lays out 1 MiB of lines for seconds
const RETRIES_MAX = 3;  // a Run's 429 or 503 is sent again at most this often, then shown
const LATE_S = 10;  // the one-time read: time_limit_s + LATE_S after the last state applied
const ACTIVE = new Set(['queued', 'admitted', 'allocated', 'running']);
const ENDS = new Set(['completed', 'failed', 'cancelled']);
const WORDS = { queued: 'queued, waiting for CPU and memory', allocated: 'allocated, starting' };
const FIELDS = { source: 'code', source_name: 'code', input_1: 'input' };
const IDLE = 'Press Run to run the code with this input.';
// Linux's signals by number, from 1: a program that a signal ended has exit code 128 + its number (D-313).
const SIGNALS = ('HUP INT QUIT ILL TRAP ABRT BUS FPE KILL USR1 SEGV USR2 PIPE ALRM TERM STKFLT CHLD CONT STOP TSTP '
  + 'TTIN TTOU URG XCPU XFSZ VTALRM PROF WINCH IO PWR SYS').split(' ');

export const LANGUAGES = [
  {
    id: 'c', label: 'C', file: 'prog.c', starter: `#include <stdio.h>

int main(void) {
    char line[256];
    if (fgets(line, sizeof line, stdin) != NULL) {
        printf("%s", line);
    }
    return 0;
}
`,
  },
  {
    id: 'cpp', label: 'C++', file: 'prog.cpp', starter: `#include <iostream>
#include <string>

int main() {
    std::string line;
    if (std::getline(std::cin, line)) {
        std::cout << line << '\\n';
    }
    return 0;
}
`,
  },
  {
    id: 'java', label: 'Java', file: 'Main.java', starter: `import java.util.Scanner;

public class Main {
    public static void main(String[] args) {
        Scanner in = new Scanner(System.in);
        if (in.hasNextLine()) {
            System.out.println(in.nextLine());
        }
    }
}
`,
  },
  {
    id: 'python', label: 'Python', file: 'prog.py', starter: `import sys

line = sys.stdin.readline()
print(line, end="")
`,
  },
];

const encoder = new TextEncoder();
const bytes = (text) => encoder.encode(text).length;

function runForm({ language, code, input }) {
  const form = new FormData();
  form.append('workload_type', 'code_run');
  form.append('source', new Blob([code], { type: 'text/plain' }), language.file);
  form.append('input_1', new Blob([input], { type: 'text/plain' }), 'input_1.txt');
  return form;
}

// The newest history row that ended the job: {to, reason}, or null.
function endOf(history) {
  const rows = Array.isArray(history) ? history : [];
  for (let k = rows.length - 1; k >= 0; k -= 1) if (ENDS.has(rows[k]?.to)) return rows[k];
  return null;
}

// What ended a program that did not end well: the signal, by its name, or the exit code.
function endedBy(exitCode) {
  const signal = SIGNALS[exitCode - 129];
  return signal === undefined ? `exit code ${exitCode}` : `SIG${signal}`;
}

// A verdict as the page says it and whether it warns (D-309, D-313): [words, warns], or null before there is one. For a
// Run the server says "Compilation Error" or "Ran N", N its inputs; how its program ended is only in its result.
function verdictWords({ verdict, timedOut, exitCode }) {
  if (timedOut) return ['Time limit exceeded', true];
  if (verdict === null) return null;
  if (verdict === 'Compilation Error') return ['Compilation error', true];
  if (Number.isInteger(exitCode) && exitCode !== 0) return [`Runtime error (${endedBy(exitCode)})`, true];
  const ran = /^Ran (\d+)$/.exec(verdict);
  return [ran === null ? verdict : `Ran ${ran[1]} input${ran[1] === '1' ? '' : 's'}`, false];
}

export async function start() {
  const page = await startPage('playground');
  if (page === null) return null;
  const { main, status } = page;

  const select = el('select', { id: 'language', name: 'language' },
    ...LANGUAGES.map((language) => el('option', { value: language.id }, language.label)));
  select.value = LANGUAGES[0].id;
  const text = (id, rows) => el('textarea', { id, name: id, rows, class: 'code', spellcheck: false, wrap: 'off',
    autocomplete: 'off', aria: { describedby: `${id}-error` }, attrs: { autocapitalize: 'off' } });
  const fields = { code: text('code', 18), input: text('input', 5) };
  const errors = { code: el('p', { id: 'code-error', class: 'field-error' }),
    input: el('p', { id: 'input-error', class: 'field-error' }) };
  const runButton = el('button', { type: 'button', id: 'run', class: 'primary run' }, 'Run');
  const job = el('p', { id: 'job', class: 'job' }, IDLE);
  const outcome = el('dl', { id: 'outcome', class: 'facts' });
  const output = el('div', { id: 'output', class: 'output' });
  fields.code.value = LANGUAGES[0].starter;
  main.append(
    el('h1', {}, 'Playground'),
    el('div', { class: 'playground' },
      el('section', { class: 'editor', aria: { label: 'Program' } },
        el('div', { class: 'field field-language' }, el('label', { for: 'language' }, 'Language'), select),
        el('div', { class: 'field' }, el('label', { for: 'code' }, 'Code'), fields.code, errors.code)),
      el('section', { class: 'runner', aria: { labelledby: 'result-title' } },
        el('div', { class: 'field' }, el('label', { for: 'input' }, 'Input'), fields.input, errors.input),
        runButton,
        el('div', { class: 'result' }, el('h2', { id: 'result-title' }, 'Result'), job, outcome, output))));

  let language = LANGUAGES[0];
  let live = liveText('connecting');
  let sending = false;
  // The followed job, or null: {id, input, limit, at, state, turn, end, verdict, timedOut, exitCode, result, said,
  // timer, lateDone}. turn counts its ends and its new starts; result is none, reading, read, missing (the server has
  // none) or failed (read again at the next resync); said: the status line speaks of this job.
  let f = null;

  function fieldError(name, message) {
    setText(errors[name], message);
    if (message) attr(fields[name], 'aria-invalid', 'true');
    else fields[name].removeAttribute('aria-invalid');
  }

  function checked(sent) {
    const size = bytes(sent.code);
    const code = size < 1 || size > SOURCE_MAX_BYTES ? `must be 1 to ${SOURCE_MAX_BYTES} bytes` : '';
    const input = bytes(sent.input) > STDIN_MAX_BYTES ? `must be at most ${STDIN_MAX_BYTES} bytes` : '';
    fieldError('code', code);
    fieldError('input', input);
    if (code) fields.code.focus();
    else if (input) fields.input.focus();
    return !code && !input;
  }

  function clearResult() {
    outcome.replaceChildren();
    output.replaceChildren();
  }

  // The job line's colour. A completed Run's program may still have hit its time limit or crashed: only its result,
  // read, with exit code 0 makes it green.
  function tone() {
    if (ACTIVE.has(f.state)) return 'job-active';
    if (f.end !== 'completed') return f.end === null ? '' : 'job-bad';
    if (f.result === 'reading') return 'job-active';
    if (verdictWords(f)?.[1]) return 'job-warn';
    return f.result === 'read' && f.exitCode === 0 ? 'job-ok' : '';
  }

  function showJob() {
    const words = f.state === 'released' ? `${f.end ?? 'finished'}, CPU and memory released`
      : Object.hasOwn(WORDS, f.state) ? WORDS[f.state] : f.state;
    setText(job, `Job ${f.id}: ${words}`);
    job.className = `job ${tone()}`.trim();
  }

  function showFacts(facts) {
    outcome.replaceChildren(...facts.flatMap(([name, value, kind]) => [el('dt', {}, name),
      el('dd', { class: kind ?? '' }, String(value))]));
  }

  function verdictFact() {
    const said = verdictWords(f);
    return said === null ? [] : [['Verdict', said[0], said[1] ? 'warn' : '']];
  }

  // Why the job failed or was cancelled, from its history: a student's events carry no reason.
  function reasonFact(rows) {
    const reason = f.end === 'completed' ? undefined : endOf(rows)?.reason;
    return reason === undefined ? [] : [['Reason', reason, 'warn']];
  }

  function stream(title, id, value, cut, note = 'The program printed more; the rest was cut.') {
    const parts = [el('h3', {}, title), el('pre', { id, class: 'stream' }, typeof value === 'string' ? value : '')];
    if (cut === true) parts.push(el('p', { id: `${id}-note`, class: 'note' }, note));
    return parts;
  }

  function showResult(result, rows) {
    const runs = Array.isArray(result.runs) ? result.runs : [];
    // Of several inputs (this page sends one) the first that went wrong is shown, else the first.
    const shown = runs.find((run) => run?.timed_out === true || run?.exit_code !== 0) ?? runs[0];
    if (result.compiled === false) f.verdict = 'Compilation Error';  // the server's word, should the end have had none
    f.timedOut = shown?.timed_out === true;
    f.exitCode = shown?.exit_code ?? null;
    const facts = [...verdictFact(), ...reasonFact(rows)];
    if (result.compiled !== true) {  // no program ran: the code was refused, or its compiler was stopped (null)
      showFacts(facts);
      output.replaceChildren(...stream('Compiler output', 'compile-output', result.compile_output, false));
      return;
    }
    if (shown !== null && typeof shown === 'object') {
      // A Run the sandbox stopped may have no time: the limit is said alone, never "null ms".
      const time = [typeof shown.time_ms === 'number' ? `${shown.time_ms} ms` : null,
        shown.timed_out === true ? 'time limit exceeded' : null].filter((part) => part !== null).join(', ');
      facts.push(['Exit code', shown.exit_code ?? 'none'], ['Time', time || 'not measured'],
        ['Memory', shown.peak_ram_mib === null || shown.peak_ram_mib === undefined ? 'not measured'
          : `${shown.peak_ram_mib} MiB`]);
    }
    showFacts(facts);
    output.replaceChildren(
      ...stream('Output', 'stdout', shown?.stdout, shown?.stdout_truncated),
      ...stream('Error output', 'stderr', shown?.stderr, shown?.stderr_truncated),
      ...(f.input === null ? [] : stream('Input', 'input-copy', f.input.slice(0, INPUT_SHOWN_MAX),
        f.input.length > INPUT_SHOWN_MAX,
        `Only the first ${INPUT_SHOWN_MAX} characters are shown; the program was given all of it.`)));
  }

  // An end the server has no result for, said from the history: its own 404 says "no result yet" of every released job.
  function showNoResult(rows) {
    const ran = rows.some((row) => row.to === 'running');
    const none = f.end === 'completed' ? 'no longer kept' : ran ? 'none' : 'none: it never ran';
    showFacts([['State', f.end ?? f.state], ...verdictFact(), ...reasonFact(rows), ['Result', none]]);
    output.replaceChildren();
  }

  function disarm() {
    if (f !== null && f.timer !== null) runtime.clearTimeout(f.timer);
    if (f !== null) f.timer = null;
  }

  // The one-time read's wait, (re)started from the last state applied; never once it has been read.
  function arm(restart) {
    if (f.lateDone || f.limit === null || !ACTIVE.has(f.state)) {
      disarm();
      return;
    }
    if (f.timer !== null && !restart) return;
    disarm();
    const followed = f;
    f.timer = runtime.setTimeout(() => {
      if (f !== followed) return;
      f.timer = null;
      f.lateDone = true;
      readJob(followed);
    }, (f.limit + LATE_S) * 1000);
  }

  // One state, from an event or a history row: false unless it is newer than the last one applied. At an end, and at a
  // new start after one (FR-14), what the page shows and says about the job is out of date.
  function step(state, at, verdict) {
    const micros = atMicros(at);
    if (typeof state !== 'string' || micros === null || (f.at !== null && micros <= f.at)) return false;
    const active = ACTIVE.has(state);
    if (active !== (f.state === null || ACTIVE.has(f.state))) {
      Object.assign(f, { turn: f.turn + 1, end: null, verdict: null, timedOut: false, exitCode: null, result: 'none' });
      clearResult();
      if (f.said) status.set(...live);
      f.said = false;
    }
    f.at = micros;
    f.state = state;
    if (ENDS.has(state)) f.end = state;
    if (!active && typeof verdict === 'string' && verdict !== '') f.verdict = verdict;
    return true;
  }

  // The page after the states just applied, newer ones or none.
  function settle(newer) {
    runButton.disabled = ACTIVE.has(f.state);
    arm(newer);
    if (!ACTIVE.has(f.state) && f.result === 'none') readResult(f);
    showJob();
  }

  // Applies the states the page has not seen; returns the history's rows, or null when they could not be read.
  async function readJob(followed) {
    const done = await api(`/api/jobs/${followed.id}`);
    if (f !== followed) return null;
    const data = done.data;
    const rows = done.status === 200 && Array.isArray(data?.history) ? data.history : null;
    if (rows === null) {
      if (done.status !== 401) {
        const reason = typeof data?.error === 'string' ? data.error : `the server answered ${done.status}`;
        status.set(done.status === 0 ? `The server did not answer about job ${f.id}.` : `Job ${f.id}: ${reason}.`,
          'error');
        f.said = true;
      }
      if (f.state === null) runButton.disabled = false;
      return null;
    }
    if (Number.isInteger(data.time_limit_s) && data.time_limit_s > 0) f.limit = data.time_limit_s;
    let newer = false;  // the verdict is the latest attempt's: an earlier end given it loses it at the next start
    for (const row of rows) if (step(row.to, row.at, data.verdict)) newer = true;
    if (!ACTIVE.has(f.state)) f.end ??= endOf(rows)?.to ?? null;  // its release was seen, its end missed
    settle(newer);
    return rows;
  }

  async function readResult(followed) {
    followed.result = 'reading';
    const { turn } = followed;
    const late = () => f !== followed || f.turn !== turn;  // another Run, or queued again meanwhile
    const done = await api(`/api/jobs/${followed.id}/run`);
    if (late()) return;
    const result = done.status === 200 && done.data !== null && typeof done.data === 'object' ? done.data : null;
    if (result === null && done.status !== 404) {
      f.result = 'failed';
      showJob();
      if (done.status !== 401) {
        const reason = typeof done.data?.error === 'string' ? done.data.error : `the server answered ${done.status}`;
        status.set(`The result of job ${f.id} could not be read: ${
          done.status === 0 ? 'the server did not answer' : reason}.`, 'error');
        f.said = true;
      }
      return;
    }
    const rows = result !== null && f.end === 'completed' ? [] : await readJob(followed);
    if (late()) return;
    if (rows === null) f.result = 'failed';  // readJob() said so
    else f.result = result === null ? 'missing' : 'read';
    if (result !== null) showResult(result, rows);
    else if (rows !== null) showNoResult(rows);
    showJob();
  }

  function follow(id, input) {
    unfollow();
    f = { id, input, limit: null, at: null, state: null, turn: 0, end: null, verdict: null, timedOut: false,
      exitCode: null, result: 'none', said: false, timer: null, lateDone: false };
    runButton.disabled = true;
    setText(job, `Job ${id}: reading its state`);
    job.className = 'job job-active';
    readJob(f);
  }

  function unfollow() {
    disarm();
    f = null;
  }

  async function submit(sent, tries) {
    const done = await api('/api/jobs', { method: 'POST', form: runForm(sent) });
    const reason = typeof done.data?.error === 'string' ? done.data.error : null;
    if ((done.status === 429 || done.status === 503) && tries < RETRIES_MAX) {
      const wait = retryWaitMs(done.retryAfterS ?? 1);
      status.set(`${reason ?? 'the server is busy'}. Trying again in ${Math.max(1, Math.ceil(wait / 1000))} s.`,
        'wait');
      runtime.setTimeout(() => {
        if (token() === sent.login) submit(sent, tries + 1);  // never another login's Run (D-310: a page shown again)
      }, wait);
      return;
    }
    sending = false;
    const id = done.data?.job_id;
    if (done.status === 201 && Number.isInteger(id)) {
      status.set(...live);
      follow(id, sent.input);
      return;
    }
    if (done.status === 409 && Number.isInteger(id)) {
      status.set(`${reason ?? 'a job of yours is still active'}. Following job ${id}.`, 'info');
      follow(id, null);
      f.said = true;
      return;
    }
    runButton.disabled = false;
    setText(job, IDLE);
    job.className = 'job';
    if (done.status === 401) return;  // api() opened the login
    if (done.status === 400 && Object.hasOwn(FIELDS, done.data?.field ?? '')) {
      status.set(...live);
      fieldError(FIELDS[done.data.field], reason ?? 'is not valid');
      fields[FIELDS[done.data.field]].focus();
      return;
    }
    status.set(done.status === 0 ? 'The server did not answer. Press Run again: if the first Run arrived, '
      + 'the server names its job.' : reason ?? `The server answered ${done.status}.`, 'error');
  }

  select.addEventListener('change', () => {
    const next = LANGUAGES.find((one) => one.id === select.value) ?? LANGUAGES[0];
    const code = fields.code.value;
    if (code.trim() === '' || LANGUAGES.some((one) => one.starter === code)) fields.code.value = next.starter;
    language = next;
  });

  runButton.addEventListener('click', () => {
    if (sending) return;
    const sent = { login: token(), language, code: fields.code.value, input: fields.input.value };
    if (!checked(sent)) return;
    sending = true;
    runButton.disabled = true;
    unfollow();
    clearResult();
    setText(job, 'Sending the Run.');
    job.className = 'job job-active';
    submit(sent, 0);
  });

  connectLive({
    onEvent(message) {
      if (message.type === 'job_state' && f !== null && message.job_id === f.id) {
        if (step(message.state, message.at, message.verdict)) settle(true);
      }
    },
    onResync() {
      if (f === null) return;
      const followed = f;
      readJob(followed).then(() => {
        if (f === followed && f.result === 'failed') readResult(f);
      });
    },
    onStatus(kind, detail) {
      live = liveText(kind, detail);
      status.set(...live);
    },
  });
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
