// The browser the pages' modules see under Node (D-303): a small DOM with focus and visibility, a scripted fetch, a
// WebSocket with a server side, sessionStorage and localStorage, location, timers, random and the files a page saves.
// install() puts a fresh set on globalThis and on api.js's runtime for one test; nothing is shared between tests. As in
// a browser, an element taken out of the page, moved in it, hidden or disabled loses the focus.
import { keepToken, runtime } from '../../../web/js/api.js';

export const HOST = '127.0.0.1:8000';

export class FakeEvent {
  constructor(type, props = {}) {
    this.type = type;
    this.defaultPrevented = false;
    Object.assign(this, props);
  }

  preventDefault() {
    this.defaultPrevented = true;
  }
}

class Listeners {
  constructor(target) {
    this.target = target;
    this.byType = new Map();
  }

  add(type, fn) {
    const list = this.byType.get(type) ?? [];
    if (!list.includes(fn)) list.push(fn);
    this.byType.set(type, list);
  }

  remove(type, fn) {
    const list = this.byType.get(type) ?? [];
    this.byType.set(type, list.filter((f) => f !== fn));
  }

  dispatch(event) {
    event.target ??= this.target;
    for (const fn of [...(this.byType.get(event.type) ?? [])]) fn.call(this.target, event);
    const handler = this.target[`on${event.type}`];
    if (typeof handler === 'function') handler.call(this.target, event);
    return !event.defaultPrevented;
  }

  count(type) {
    return (this.byType.get(type) ?? []).length;
  }
}

class FakeNode {
  constructor(doc) {
    this.ownerDocument = doc;
    this.parentNode = null;
    this.childNodes = [];
  }

  get textContent() {
    return this.childNodes.map((node) => node.textContent).join('');
  }

  set textContent(value) {
    this.replaceChildren();
    const text = String(value ?? '');
    if (text !== '') this.appendChild(this.ownerDocument.createTextNode(text));
  }

  appendChild(node) {
    if (!(node instanceof FakeNode)) throw new TypeError('appendChild takes a node');
    node.remove();
    node.parentNode = this;
    this.childNodes.push(node);
    return node;
  }

  insertBefore(node, before) {
    if (before === null) return this.appendChild(node);
    if (before.parentNode !== this) throw new Error('NotFoundError: not a child of this node');
    if (node === before) return node;
    node.remove();
    node.parentNode = this;
    this.childNodes.splice(this.childNodes.indexOf(before), 0, node);
    return node;
  }

  append(...nodes) {
    for (const node of nodes) {
      this.appendChild(typeof node === 'string' ? this.ownerDocument.createTextNode(node) : node);
    }
  }

  replaceChildren(...nodes) {
    for (const child of [...this.childNodes]) child.remove();
    this.append(...nodes);
  }

  remove() {
    if (this.parentNode === null) return;
    const { activeElement } = this.ownerDocument;
    if (activeElement !== null && this.contains(activeElement)) this.ownerDocument.activeElement = null;
    const siblings = this.parentNode.childNodes;
    siblings.splice(siblings.indexOf(this), 1);
    this.parentNode = null;
  }

  get firstChild() {
    return this.childNodes[0] ?? null;
  }

  contains(node) {
    for (let at = node; at !== null; at = at.parentNode) if (at === this) return true;
    return false;
  }
}

class FakeText extends FakeNode {
  constructor(doc, text) {
    super(doc);
    this.nodeType = 3;
    this.data = String(text);
  }

  get textContent() {
    return this.data;
  }

  set textContent(value) {
    this.data = String(value ?? '');
  }
}

class ClassList {
  constructor(element) {
    this.element = element;
  }

  get names() {
    return this.element.className.split(/\s+/).filter(Boolean);
  }

  set names(list) {
    this.element.className = [...new Set(list)].join(' ');
  }

  add(...names) {
    this.names = [...this.names, ...names];
  }

  remove(...names) {
    this.names = this.names.filter((name) => !names.includes(name));
  }

  toggle(name, force) {
    const on = force ?? !this.contains(name);
    if (on) this.add(name);
    else this.remove(name);
    return on;
  }

  contains(name) {
    return this.names.includes(name);
  }
}

const MARKUP = 'markup sinks are refused in the pages (D-292)';

export class FakeElement extends FakeNode {
  constructor(doc, tag) {
    super(doc);
    this.nodeType = 1;
    this.tagName = tag.toUpperCase();
    this.attributes = new Map();
    this.listeners = new Listeners(this);
    this.classList = new ClassList(this);
    this.style = new FakeStyle();
    this.dataset = {};
    this.id = '';
    this.className = '';
    this.unseen = false;
    this.off = false;
    this.value = '';
    this.checked = false;
  }

  get disabled() {
    return this.off;
  }

  set disabled(value) {
    this.off = Boolean(value);
    if (this.off && this.ownerDocument.activeElement === this) this.ownerDocument.activeElement = null;
  }

  get hidden() {
    return this.unseen;
  }

  set hidden(value) {
    this.unseen = Boolean(value);
    const { activeElement } = this.ownerDocument;
    if (this.unseen && activeElement !== null && this.contains(activeElement)) this.ownerDocument.activeElement = null;
  }

  get children() {
    return this.childNodes.filter((node) => node.nodeType === 1);
  }

  setAttribute(name, value) {
    this.attributes.set(String(name).toLowerCase(), String(value));
  }

  getAttribute(name) {
    const key = String(name).toLowerCase();
    return this.attributes.has(key) ? this.attributes.get(key) : null;
  }

  hasAttribute(name) {
    return this.attributes.has(String(name).toLowerCase());
  }

  removeAttribute(name) {
    this.attributes.delete(String(name).toLowerCase());
  }

  addEventListener(type, fn) {
    this.listeners.add(type, fn);
  }

  removeEventListener(type, fn) {
    this.listeners.remove(type, fn);
  }

  dispatchEvent(event) {
    return this.listeners.dispatch(event);
  }

  click() {
    if (this.disabled) return;
    this.dispatchEvent(new FakeEvent('click'));
    if (this.tagName === 'BUTTON' && (this.type ?? 'submit') === 'submit') {
      const form = this.closest('FORM');
      if (form !== null) form.dispatchEvent(new FakeEvent('submit'));
    }
    if (this.tagName === 'A' && this.download !== undefined) {
      if (!this.ownerDocument.body.contains(this)) throw new Error('the link of a file is in the page');
      this.ownerDocument.saved.push({ name: this.download, blob: this.ownerDocument.files.get(this.href) });
    }
  }

  focus() {
    this.ownerDocument.activeElement = this;
  }

  // A <dialog>: over the page until it is closed, which its close event tells
  showModal() {
    if (this.tagName !== 'DIALOG' || !this.ownerDocument.body.contains(this)) throw new Error('InvalidStateError');
    this.open = true;
  }

  close() {
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent(new FakeEvent('close'));
  }

  closest(tag) {
    for (let at = this; at !== null; at = at.parentNode) if (at.tagName === tag) return at;
    return null;
  }

  get innerHTML() {
    throw new Error(MARKUP);
  }

  set innerHTML(_value) {
    throw new Error(MARKUP);
  }

  get outerHTML() {
    throw new Error(MARKUP);
  }

  set outerHTML(_value) {
    throw new Error(MARKUP);
  }

  insertAdjacentHTML() {
    throw new Error(MARKUP);
  }
}

class FakeStyle {
  setProperty(name, value) {
    this[name] = String(value);
  }

  getPropertyValue(name) {
    return this[name] ?? '';
  }
}

export class FakeDocument {
  constructor() {
    this.created = 0;
    this.listeners = new Listeners(this);
    this.visibilityState = 'visible';
    this.activeElement = null;
    this.files = new Map();  // URL.createObjectURL's files by their URL, until it is revoked
    this.saved = [];  // the files the page saved: {name, blob}
    this.title = '';
    this.body = new FakeElement(this, 'body');
  }

  createElement(tag) {
    this.created += 1;
    return new FakeElement(this, tag);
  }

  createTextNode(text) {
    return new FakeText(this, text);
  }

  getElementById(id) {
    return find(this.body, (node) => node.id === id);
  }

  get hidden() {
    return this.visibilityState !== 'visible';
  }

  addEventListener(type, fn) {
    this.listeners.add(type, fn);
  }

  removeEventListener(type, fn) {
    this.listeners.remove(type, fn);
  }

  dispatchEvent(event) {
    return this.listeners.dispatch(event);
  }

  setVisibility(state) {
    this.visibilityState = state;
    this.dispatchEvent(new FakeEvent('visibilitychange'));
  }
}

class FakeWindow {
  constructor() {
    this.listeners = new Listeners(this);
  }

  addEventListener(type, fn) {
    this.listeners.add(type, fn);
  }

  removeEventListener(type, fn) {
    this.listeners.remove(type, fn);
  }

  dispatchEvent(event) {
    return this.listeners.dispatch(event);
  }
}

export class FakeLocation {
  constructor(href) {
    const url = new URL(href);
    this.href = url.href;
    this.protocol = url.protocol;
    this.host = url.host;
    this.hostname = url.hostname;
    this.pathname = url.pathname;
    this.search = url.search;
    this.origin = url.origin;
    this.visits = [];
    this.reloads = 0;
  }

  reload() {
    this.reloads += 1;
  }

  assign(url) {
    this.visits.push(String(url));
  }

  replace(url) {
    this.visits.push(String(url));
  }
}

export class FakeStorage {
  constructor() {
    this.map = new Map();
  }

  getItem(key) {
    return this.map.has(key) ? this.map.get(key) : null;
  }

  setItem(key, value) {
    this.map.set(String(key), String(value));
  }

  removeItem(key) {
    this.map.delete(String(key));
  }

  clear() {
    this.map.clear();
  }

  get length() {
    return this.map.size;
  }
}

// --- fetch ----------------------------------------------------------------------------------------------------------

function lowered(headers) {
  const out = {};
  for (const [name, value] of Object.entries(headers ?? {})) out[name.toLowerCase()] = String(value);
  return out;
}

export function response(status, body, headers = {}) {
  const text = body === undefined || body === null ? '' : typeof body === 'string' ? body : JSON.stringify(body);
  const kept = lowered(headers);
  return {
    status,
    ok: status >= 200 && status < 300,
    headers: { get: (name) => kept[String(name).toLowerCase()] ?? null },
    text: async () => text,
    blob: async () => new Blob([text], { type: kept['content-type'] ?? '' }),
  };
}

// A request the page sent: its method, path, query, headers (lowercased), body and its FormData's entries; answered
// by a route given with on(), or left pending for the test's answer() or fail().
export class Sent {
  constructor(url, init, resolve, reject) {
    const parsed = new URL(String(url), `http://${HOST}`);
    this.url = String(url);
    this.path = parsed.pathname;
    this.query = Object.fromEntries(parsed.searchParams);
    this.init = init;
    this.method = (init.method ?? 'GET').toUpperCase();
    this.headers = lowered(init.headers);
    this.body = init.body;
    this.answered = false;
    this.resolve = resolve;
    this.reject = reject;
  }

  get json() {
    return typeof this.body === 'string' ? JSON.parse(this.body) : undefined;
  }

  get fields() {
    return this.body instanceof FormData ? [...this.body.entries()] : [];
  }

  answer(status, body, headers = {}) {
    if (this.answered) throw new Error(`${this.method} ${this.url} was answered already`);
    this.answered = true;
    this.resolve(response(status, body, headers));
  }

  fail() {
    if (this.answered) throw new Error(`${this.method} ${this.url} was answered already`);
    this.answered = true;
    this.reject(new TypeError('Failed to fetch'));
  }
}

export class FakeServer {
  constructor() {
    this.requests = [];
    this.routes = new Map();
    this.fetch = (url, init = {}) => new Promise((resolve, reject) => {
      const sent = new Sent(url, init, resolve, reject);
      this.requests.push(sent);
      init.signal?.addEventListener('abort', () => {  // the page broke it off: nothing to answer any more
        if (sent.answered) return;
        sent.answered = true;
        reject(init.signal.reason);
      });
      const route = this.routes.get(`${sent.method} ${sent.path}`);
      const reply = typeof route === 'function' ? route(sent) : route;
      if (reply === 'fail') queueMicrotask(() => sent.fail());
      else if (Array.isArray(reply)) queueMicrotask(() => sent.answer(...reply));
    });
  }

  // reply: [status, body, headers], 'fail' (no answer: status 0), a function of the request giving either, or
  // undefined to leave the request pending.
  on(route, reply) {
    this.routes.set(route, reply);
    return this;
  }

  pending(route) {
    return this.requests.filter((r) => !r.answered && (route === undefined || `${r.method} ${r.path}` === route));
  }

  sent(route) {
    return this.requests.filter((r) => `${r.method} ${r.path}` === route);
  }
}

// --- WebSocket ------------------------------------------------------------------------------------------------------

export class FakeSocket {
  static CONNECTING = 0;
  static OPEN = 1;
  static CLOSING = 2;
  static CLOSED = 3;

  constructor(url) {
    this.url = String(url);
    this.readyState = FakeSocket.CONNECTING;
    this.sent = [];
    this.listeners = new Listeners(this);
    this.closedBy = null;
  }

  addEventListener(type, fn) {
    this.listeners.add(type, fn);
  }

  removeEventListener(type, fn) {
    this.listeners.remove(type, fn);
  }

  send(data) {
    if (this.readyState !== FakeSocket.OPEN) throw new Error('InvalidStateError: the socket is not open');
    this.sent.push(JSON.parse(data));
  }

  close(code = 1000) {
    if (this.readyState === FakeSocket.CLOSED) return;
    this.readyState = FakeSocket.CLOSED;
    this.closedBy = 'page';
    queueMicrotask(() => this.listeners.dispatch(new FakeEvent('close', { code, reason: '', wasClean: true })));
  }

  // The server's side
  open() {
    this.readyState = FakeSocket.OPEN;
    this.listeners.dispatch(new FakeEvent('open'));
  }

  receive(message) {
    const data = typeof message === 'string' ? message : JSON.stringify(message);
    this.listeners.dispatch(new FakeEvent('message', { data }));
  }

  hello(topics = ['user:u1'], role = 'student') {
    this.receive({ sent_at: '2026-12-10T10:00:00+00:00', type: 'hello', user_id: 'u1', role, topics });
  }

  serverClose(code) {
    if (this.readyState === FakeSocket.CLOSED) throw new Error('the socket is closed already');
    this.readyState = FakeSocket.CLOSED;
    this.closedBy = 'server';
    if (code === 1006) this.listeners.dispatch(new FakeEvent('error'));
    this.listeners.dispatch(new FakeEvent('close', { code, reason: '', wasClean: code !== 1006 }));
  }
}

// --- timers ---------------------------------------------------------------------------------------------------------

export const flush = async () => {
  for (let i = 0; i < 3; i += 1) await new Promise((resolve) => setImmediate(resolve));
};

const STEADY_FROM = 777_000;  // the steady clock counts from a time of its own: only differences mean anything

export class FakeClock {
  constructor() {
    this.t = 0;
    this.timers = new Map();
    this.next = 1;
    this.delays = [];  // every setTimeout's delay, in order
    this.setTimeout = (fn, ms = 0) => this.#add(fn, ms, null);
    this.setInterval = (fn, ms = 0) => this.#add(fn, ms, Math.max(1, ms));
    this.clearTimeout = (id) => this.timers.delete(id);
    this.clearInterval = (id) => this.timers.delete(id);
    this.step = 0;  // how far somebody has set this computer's clock since the page opened; the steady one never moves
    this.now = () => this.t + this.step;
    this.steady = () => this.t + STEADY_FROM;
  }

  #add(fn, ms, every) {
    const id = this.next;
    this.next += 1;
    const delay = Math.max(0, Number(ms) || 0);
    if (every === null) this.delays.push(delay);
    this.timers.set(id, { at: this.t + delay, fn, every });
    return id;
  }

  get pending() {
    return this.timers.size;
  }

  // Runs every timer due within ms, in time order, letting promises settle between them.
  async advance(ms) {
    const end = this.t + ms;
    for (;;) {
      await flush();
      let due = null;
      for (const [id, timer] of this.timers) {
        if (timer.at <= end && (due === null || timer.at < due[1].at)) due = [id, timer];
      }
      if (due === null) break;
      const [id, timer] = due;
      this.t = timer.at;
      if (timer.every === null) this.timers.delete(id);
      else timer.at += timer.every;
      timer.fn();
    }
    this.t = end;
    await flush();
  }
}

// --- install --------------------------------------------------------------------------------------------------------

export function install({ path = '/', protocol = 'http:', token = null, random = 0.5 } = {}) {
  const document = new FakeDocument();
  const window = new FakeWindow();
  const location = new FakeLocation(`${protocol}//${HOST}${path}`);
  const storage = new FakeStorage();
  const local = new FakeStorage();
  const server = new FakeServer();
  const clock = new FakeClock();
  const sockets = [];
  class Socket extends FakeSocket {
    constructor(url) {
      super(url);
      sockets.push(this);
    }
  }
  let dice = typeof random === 'function' ? random : () => random;
  Object.assign(globalThis, {
    document, window, location, sessionStorage: storage, localStorage: local, fetch: server.fetch, WebSocket: Socket,
  });
  URL.createObjectURL = (blob) => {
    const url = `blob:http://${HOST}/${document.files.size + 1}`;
    document.files.set(url, blob);
    return url;
  };
  URL.revokeObjectURL = (url) => document.files.delete(url);
  Object.assign(runtime, {
    setTimeout: clock.setTimeout, clearTimeout: clock.clearTimeout, setInterval: clock.setInterval,
    clearInterval: clock.clearInterval, now: clock.now, steady: clock.steady, random: () => dice(),
  });
  if (token !== null) keepToken(token);
  return {
    document, window, location, storage, local, server, clock, sockets,
    setRandom(value) {
      dice = typeof value === 'function' ? value : () => value;
    },
    get socket() {
      return sockets.at(-1);
    },
  };
}

// --- finding things -------------------------------------------------------------------------------------------------

export function find(root, test) {
  for (const node of root.childNodes ?? []) {
    if (node.nodeType !== 1) continue;
    if (test(node)) return node;
    const inside = find(node, test);
    if (inside !== null) return inside;
  }
  return null;
}

export function findAll(root, test, out = []) {
  for (const node of root.childNodes ?? []) {
    if (node.nodeType !== 1) continue;
    if (test(node)) out.push(node);
    findAll(node, test, out);
  }
  return out;
}

export const byId = (id) => globalThis.document.getElementById(id);
export const tagged = (root, tag) => findAll(root, (node) => node.tagName === tag.toUpperCase());

export function type(input, value) {
  input.value = value;
  input.dispatchEvent(new FakeEvent('input'));
}

export function submit(form) {
  return form.dispatchEvent(new FakeEvent('submit'));
}

// Every input, textarea and select under root has a label whose htmlFor is its id, with text.
// It names the controls without one as strings: a failing assertion on elements would print
// their whole document graph.
export function unlabelled(root) {
  const labels = tagged(root, 'label');
  return findAll(root, (node) => ['INPUT', 'TEXTAREA', 'SELECT'].includes(node.tagName))
    .filter((control) => !labels.some((label) => label.htmlFor === control.id && control.id !== ''
      && label.textContent.trim() !== ''))
    .map((control) => `${control.tagName.toLowerCase()}#${control.id}`);
}
