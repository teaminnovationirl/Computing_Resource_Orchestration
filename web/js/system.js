// The system monitor, for everyone (D-299): the live board, where a student sees their own running jobs only.
import { board } from './board.js';
import { startPage } from './page.js';

export async function start() {
  const page = await startPage('system');
  if (page !== null) board(page, { title: 'System monitor' });
  return page;
}

// A page in a browser starts at once; the tests (tests/web/js) call start() themselves.
if (globalThis.window === globalThis) start();
