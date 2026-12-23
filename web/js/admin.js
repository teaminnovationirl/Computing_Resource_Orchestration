// The console, where administrators land (C-3; D-327, D-328): the live board with the running jobs in full and the
// workers. C-1c adds the alerts and the event delays (D-333), E2-9 exam mode, X-1 cancel.
import { board } from './board.js';
import { ADMINISTRATORS, startPage } from './page.js';

export async function start() {
  const page = await startPage('admin', ADMINISTRATORS);
  if (page !== null) board(page, { title: 'Console', console: true });
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
