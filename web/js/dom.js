// The one element builder (D-292): every text reaches the page as a text node or through textContent, never as
// markup; attr() sets only the attributes named here, none of which loads, opens or runs anything (D-310), and a link
// goes only to a path of this site, saveFile()'s own aside.

const PROPS = new Set(['id', 'type', 'name', 'value', 'hidden', 'disabled', 'checked', 'autocomplete', 'placeholder',
  'rows', 'cols', 'spellcheck', 'required', 'tabIndex', 'title', 'colSpan', 'scope', 'wrap', 'maxLength', 'inputMode']);
const ATTRS = /^(aria-[a-z]+|data-[a-z-]+|role|novalidate|autocapitalize)$/;
const SITE_PATH = /^\/(?!\/)[A-Za-z0-9._~/?=&%+*-]*$/;  // + and *: URLSearchParams writes them so

export function attr(node, name, value) {
  if (!ATTRS.test(name)) throw new Error(`refused attribute ${name}`);
  node.setAttribute(name, String(value));
  return node;
}

export function setText(node, value) {
  node.textContent = value === null || value === undefined ? '' : String(value);
  return node;
}

// setText() for a text that is written again and again: one that stays is left alone, so that a selection in it stays and a
// screen reader does not say it once more.
export function put(node, value) {
  if (node.textContent !== String(value ?? '')) setText(node, value);
  return node;
}

export function setHref(node, value) {
  if (!SITE_PATH.test(value)) throw new Error(`refused link ${value}`);
  node.href = value;
  return node;
}

export function append(node, ...children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    node.append(typeof child === 'string' || typeof child === 'number' ? String(child) : child);
  }
  return node;
}

// el('p', {class, id, text, for, href, aria: {...}, data: {...}, attrs: {...}, role, on: {click}, ...}, ...children)
export function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined) continue;
    if (key === 'class') node.className = value;
    else if (key === 'text') setText(node, value);
    else if (key === 'for') node.htmlFor = value;
    else if (key === 'href') setHref(node, value);
    else if (key === 'role') attr(node, 'role', value);
    else if (key === 'aria') for (const [name, v] of Object.entries(value)) attr(node, `aria-${name}`, v);
    else if (key === 'data') for (const [name, v] of Object.entries(value)) attr(node, `data-${name}`, v);
    else if (key === 'attrs') for (const [name, v] of Object.entries(value)) attr(node, name, v);
    else if (key === 'on') for (const [type, fn] of Object.entries(value)) node.addEventListener(type, fn);
    else if (PROPS.has(key)) node[key] = value;
    else throw new Error(`refused property ${key}`);
  }
  return append(node, ...children);
}

// The browser saves blob as a file called name; returns what gives the file's memory back, for once it is saved.
export function saveFile(blob, name) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  document.body.append(link);
  link.click();
  link.remove();
  return () => URL.revokeObjectURL(url);
}
