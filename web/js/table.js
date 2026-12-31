// Tables (C-3): each in a region of its own that takes the focus, so a wide one scrolls there, by keyboard too, and
// never the page. The roles are written out, since a browser may drop a table's own once CSS lays it out as blocks.
// drawRows() keeps a row whose key stays: a refresh leaves a focused link and a selected text alone.
// jobCell() is a job's number as a link to its page, gauge() the memory it used of what it booked (D-329).
import { attr, el, setHref, setText } from './dom.js';
import { isName, number } from './words.js';

// label: the region's name, not its section's, which would be read twice. heads: [text, class] of each column; the rows
// go in the tbody with this id.
export function table(id, label, heads) {
  const head = heads.map(([text, kind]) => el('th', { role: 'columnheader', scope: 'col', class: kind ?? '' }, text));
  return el('div', { class: 'table-wrap', role: 'region', tabIndex: 0, aria: { label } }, el('table', { role: 'table' },
    el('thead', { role: 'rowgroup' }, el('tr', { role: 'row' }, ...head)), el('tbody', { id, role: 'rowgroup' })));
}

// One row an item, in the items' order. cellsOf(item) gives a text for each cell, or {text, class, label, href} (label
// is the cell's heading where the row is shown as a block), or studentCell(), or {node} for an element; one that stays is
// left in its place, with the focus of what it holds.
export function drawRows(body, items, keyOf, cellsOf) {
  const held = body.contains(document.activeElement) ? document.activeElement : null;
  const kept = new Map([...body.children].map((row) => [row.getAttribute('data-key'), row]));
  const rows = items.map((item) => {
    const key = String(keyOf(item));
    const row = kept.get(key) ?? el('tr', { role: 'row', data: { key } });
    kept.delete(key);  // a key that comes twice gets a second row
    cellsOf(item).forEach((cell, n) => fill(row, n, typeof cell === 'object' && cell !== null ? cell : { text: cell }));
    return row;
  });
  const staying = new Set(rows);
  for (const row of [...body.children]) if (!staying.has(row)) row.remove();
  rows.forEach((row, n) => {
    if (body.children[n] !== row) body.insertBefore(row, body.children[n] ?? null);
  });
  // A row that had to move took the focus of its link away with it; a row that is gone leaves it to the table's region
  if (held !== null && held !== document.activeElement) {
    (body.contains(held) ? held : body.parentNode.parentNode).focus({ preventScroll: true });
  }
}

function fill(row, n, { text = '', class: name = '', label, href, node, beside }) {
  let cell = row.children[n];
  if (cell === undefined) {
    cell = el('td', { role: 'cell' });
    row.append(cell);
  }
  cell.className = name;
  if (label !== undefined) attr(cell, 'data-label', label);
  if (node !== undefined) {
    if (cell.childNodes.length !== 1 || cell.firstChild !== node) cell.replaceChildren(node);
    return;
  }
  if (beside !== undefined) {
    if (cell.textContent !== `${text} ${beside}`) cell.replaceChildren(`${text} `, whole(beside));
    return;
  }
  let place = cell;
  if (href === undefined && cell.children[0] !== undefined) cell.replaceChildren();  // it held an element until now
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

// The student of a job: the USN first, by which rows are compared, then the name if there is one.
export function studentCell(id, name, kind = 'student') {
  return { text: id, class: kind, beside: isName(name) ? name : undefined };
}

// A name in one piece: when it does not fit beside what stands before it, all of it goes to the next line.
export const whole = (name) => el('span', { class: 'whole', text: name });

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
