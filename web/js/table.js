// Tables (C-3): each in a region of its own that takes the focus, so a wide one scrolls there, by keyboard too, and
// never the page. drawRows() keeps a row whose key stays: a refresh leaves a focused link and a selected text alone.
// jobCell() is a job's number as a link to its page, gauge() the memory it used of what it booked (D-329).
import { attr, el, setHref, setText } from './dom.js';
import { number } from './words.js';

// heads: [text, class] of each column; the rows go in the tbody with this id.
export function table(id, label, heads) {
  return el('div', { class: 'table-wrap', role: 'region', tabIndex: 0, aria: { label } }, el('table', {},
    el('thead', {}, el('tr', {}, ...heads.map(([head, kind]) => el('th', { scope: 'col', class: kind ?? '' }, head)))),
    el('tbody', { id })));
}

// One row an item, in the items' order. cellsOf(item) gives a text for each cell, or {text, class, label, href} (label
// is the cell's heading where the row is shown as a block), or {node} for an element made anew each time.
export function drawRows(body, items, keyOf, cellsOf) {
  const held = document.activeElement;
  const kept = new Map([...body.children].map((row) => [row.getAttribute('data-key'), row]));
  const rows = items.map((item) => {
    const key = String(keyOf(item));
    const row = kept.get(key) ?? el('tr', { data: { key } });
    kept.delete(key);  // a key that comes twice gets a second row
    cellsOf(item).forEach((cell, n) => fill(row, n, typeof cell === 'object' && cell !== null ? cell : { text: cell }));
    return row;
  });
  const staying = new Set(rows);
  for (const row of [...body.children]) if (!staying.has(row)) row.remove();
  rows.forEach((row, n) => {
    if (body.children[n] !== row) body.insertBefore(row, body.children[n] ?? null);
  });
  // A row that had to move took the focus of its link away with it
  if (held !== null && held !== document.activeElement && body.contains(held)) held.focus({ preventScroll: true });
}

function fill(row, n, { text = '', class: name = '', label, href, node }) {
  let cell = row.children[n];
  if (cell === undefined) {
    cell = el('td');
    row.append(cell);
  }
  cell.className = name;
  if (label !== undefined) attr(cell, 'data-label', label);
  if (node !== undefined) {
    cell.replaceChildren(node);
    return;
  }
  let place = cell;
  if (href !== undefined) {
    place = cell.children[0];
    if (place === undefined) {
      place = el('a');
      cell.replaceChildren(place);
    }
    setHref(place, href);
  }
  if (place.textContent !== String(text ?? '')) setText(place, text);
}

export function jobCell(id, label) {
  return { text: id, class: 'num', label, href: Number.isSafeInteger(id) ? `/job.html?id=${id}` : undefined };
}

// A bar as wide as what was booked, filled as far as it was used, and the same in words. Only an attempt that ended
// completed has a measured peak (D-317); one the memory limit ended reached what was booked (D-331). atLeast: a case timed
// out, so nobody measured what it used, and the peak is the highest of the others (D-340).
export function gauge({ booked, peak, endReason, atLeast = false }) {
  const limit = endReason === 'memory_limit';
  const measured = Number.isFinite(peak);
  let words = `${number(booked)} MiB booked`;
  if (limit) words = `${number(booked)} MiB, reached its limit`;
  else if (measured) words = `${atLeast ? 'at least ' : ''}${number(peak)} of ${number(booked)} MiB`;
  else if (endReason !== null && endReason !== undefined) words = `${number(booked)} MiB, not measured`;
  const used = el('span', { class: 'gauge-used' });
  used.style.width = limit ? '100%' : `${measured ? Math.min(100, Math.max(0, (peak * 100) / booked)) : 0}%`;
  return el('div', { class: 'gauge' }, el('span', { class: 'gauge-bar', aria: { hidden: 'true' } }, used),
    el('span', { class: 'gauge-words', text: words }));
}
