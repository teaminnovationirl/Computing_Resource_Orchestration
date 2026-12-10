// The playground (D-298, design 7): a Run of C, C++, Java or Python with one input, sent as FormData with its text
// field first (D-231); the code and the input sized before sending, the server's 400 still the authority. The job is
// followed by one read of GET /api/jobs/{id}, then by the user topic's job_state events, each applied only when its
// `at` is newer than the last state applied, to the microsecond (D-47); an end reads the result once; a job with no
// end by time_limit_s + 10 s after its last state is read once more, never again (section 15). A requeue (released,
// then queued again) is followed like a new start. Every output and server text is shown as text.
import { api, retryWaitMs, runtime } from './api.js';
import { attr, el, setText } from './dom.js';
import { atMicros, connectLive } from './live.js';
import { liveText, startPage } from './page.js';

const SOURCE_MAX_BYTES = 65536;  // copies of the server's SOURCE_MAX_BYTES and STDIN_MAX_BYTES (its 400 decides)
const STDIN_MAX_BYTES = 1048576;
const RETRIES_MAX = 3;  // a Run's 429 or 503 is sent again at most this often, then shown
const LATE_S = 10;  // the one-time read: time_limit_s + LATE_S after the last state applied
const ACTIVE = new Set(['queued', 'admitted', 'allocated', 'running']);
const ENDS = new Set(['completed', 'failed', 'cancelled']);
const WORDS = { queued: 'queued, waiting for CPU and memory', allocated: 'allocated, starting' };
const FIELDS = { source: 'code', source_name: 'code', input_1: 'input' };
const IDLE = 'Press Run to run the code with this input.';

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

// A verdict as the page says it and whether it warns (D-309): [words, warns], or null before there is one. For a Run
// the server says "Compilation Error" or "Ran N", N its inputs; that it hit its time limit is only in its result.
function verdictWords(verdict, timedOut) {
  if (timedOut) return ['Time limit exceeded', true];
  if (verdict === null) return null;
  if (verdict === 'Compilation Error') return ['Compilation error', true];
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
  let f = null;  // the followed job: {id, input, limit, at, state, end, verdict, timedOut, result, timer, lateDone}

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

  function showJob() {
    const words = f.state === 'released' ? `${f.end ?? 'finished'}, CPU and memory released`
      : Object.hasOwn(WORDS, f.state) ? WORDS[f.state] : f.state;
    setText(job, `Job ${f.id}: ${words}`);
    const ended = f.state === 'released' ? f.end : f.state;
    let tone = ENDS.has(ended) ? 'job-bad' : '';
    if (ended === 'completed') tone = verdictWords(f.verdict, f.timedOut)?.[1] ? 'job-warn' : 'job-ok';
    // A completed Run may still have hit its time limit: green waits for the result that says it did not.
    if (ACTIVE.has(f.state) || (ended === 'completed' && f.result === 'reading')) tone = 'job-active';
    job.className = `job ${tone}`.trim();
  }

  function showFacts(facts) {
    outcome.replaceChildren(...facts.flatMap(([name, value, kind]) => [el('dt', {}, name),
      el('dd', { class: kind ?? '' }, String(value))]));
  }

  function verdictFact() {
    const said = verdictWords(f.verdict, f.timedOut);
    return said === null ? [] : [['Verdict', said[0], said[1] ? 'warn' : '']];
  }

  function stream(title, id, value, cut) {
    const parts = [el('h3', {}, title), el('pre', { id, class: 'stream' }, typeof value === 'string' ? value : '')];
    if (cut === true) {
      parts.push(el('p', { id: `${id}-note`, class: 'note' }, 'The program printed more; the rest was cut.'));
    }
    return parts;
  }

  function showResult(result) {
    if (result.compiled === false) {
      f.verdict = 'Compilation Error';  // the server's word for it, should the end have come without one
      showFacts(verdictFact());
      output.replaceChildren(...stream('Compiler output', 'compile-output', result.compile_output, false));
      return;
    }
    const first = Array.isArray(result.runs) ? result.runs[0] : undefined;
    f.timedOut = first?.timed_out === true;
    const facts = verdictFact();
    if (first !== null && typeof first === 'object') {
      // A Run the sandbox stopped may have no time: the limit is said alone, never "null ms".
      const time = [typeof first.time_ms === 'number' ? `${first.time_ms} ms` : null,
        first.timed_out === true ? 'time limit exceeded' : null].filter((part) => part !== null).join(', ');
      facts.push(['Exit code', first.exit_code ?? 'none'], ['Time', time || 'not measured'],
        ['Memory', first.peak_ram_mib === null || first.peak_ram_mib === undefined ? 'not measured'
          : `${first.peak_ram_mib} MiB`]);
    }
    showFacts(facts);
    output.replaceChildren(
      ...stream('Output', 'stdout', first?.stdout, first?.stdout_truncated),
      ...stream('Error output', 'stderr', first?.stderr, first?.stderr_truncated),
      ...(f.input === null ? [] : [el('h3', {}, 'Input'), el('pre', { id: 'input-copy', class: 'stream' }, f.input)]));
  }

  function showNoResult(data, reason) {
    const end = endOf(data?.history);
    if (typeof data?.verdict === 'string' && data.verdict !== '') f.verdict = data.verdict;
    showFacts([['State', end?.to ?? f.end ?? f.state], ...verdictFact(),
      ['Reason', end?.reason ?? 'none recorded'], ['Result', reason ?? 'none']]);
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

  function apply(state, at, verdict, end) {
    const micros = atMicros(at);
    if (typeof state !== 'string' || micros === null || (f.at !== null && micros <= f.at)) return;
    const wasEnded = f.state !== null && !ACTIVE.has(f.state);
    f.at = micros;
    f.state = state;
    if (ACTIVE.has(state)) {
      if (wasEnded) {  // requeued after its end (FR-14): a new start
        f.result = 'none';
        f.end = null;
        clearResult();
      }
      f.verdict = null;
      f.timedOut = false;
      runButton.disabled = true;
      arm(true);
    } else {
      disarm();
      runButton.disabled = false;
      if (ENDS.has(state)) f.end = state;
      else f.end ??= end?.to ?? null;
      if (typeof verdict === 'string' && verdict !== '') f.verdict = verdict;
      if (f.result === 'none') readResult(f);
    }
    showJob();
  }

  async function readJob(followed) {
    const done = await api(`/api/jobs/${followed.id}`);
    if (f !== followed) return null;
    const data = done.data;
    if (done.status !== 200 || data === null || typeof data !== 'object') {
      if (done.status !== 401) {
        status.set(done.status === 0 ? `The server did not answer about job ${followed.id}.`
          : `Job ${followed.id}: ${typeof data?.error === 'string' ? data.error : `the server answered ${done.status}`}.`,
        'error');
      }
      if (f.state === null) runButton.disabled = false;
      return null;
    }
    if (Number.isInteger(data.time_limit_s) && data.time_limit_s > 0) f.limit = data.time_limit_s;
    const history = Array.isArray(data.history) ? data.history : [];
    apply(data.state, history.at(-1)?.at ?? data.submitted_at, data.verdict, endOf(history));
    arm(false);
    return data;
  }

  async function readResult(followed) {
    followed.result = 'reading';
    const done = await api(`/api/jobs/${followed.id}/run`);
    if (f !== followed || followed.result !== 'reading') return;  // another Run, or requeued meanwhile
    if (done.status === 200 && done.data !== null && typeof done.data === 'object') {
      followed.result = 'done';
      showResult(done.data);
      showJob();
      return;
    }
    const reason = typeof done.data?.error === 'string' ? done.data.error : null;
    if (done.status === 404) {
      followed.result = 'done';
      const data = await readJob(followed);
      if (f === followed && !ACTIVE.has(f.state)) {
        showNoResult(data, reason);
        showJob();
      }
      return;
    }
    followed.result = 'failed';
    showJob();
    if (done.status !== 401) {
      status.set(`The result of job ${followed.id} could not be read: ${
        done.status === 0 ? 'the server did not answer' : reason ?? `the server answered ${done.status}`}.`, 'error');
    }
  }

  function follow(id, input) {
    unfollow();
    f = { id, input, limit: null, at: null, state: null, end: null, verdict: null, timedOut: false, result: 'none',
      timer: null, lateDone: false };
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
      runtime.setTimeout(() => submit(sent, tries + 1), wait);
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
      return;
    }
    runButton.disabled = false;
    setText(job, IDLE);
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
    const sent = { language, code: fields.code.value, input: fields.input.value };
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
        apply(message.state, message.at, message.verdict, null);
      }
    },
    onResync() {
      if (f === null) return;
      const followed = f;
      readJob(followed).then(() => {
        if (f === followed && f.state !== null && !ACTIVE.has(f.state) && f.result === 'failed') readResult(f);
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
