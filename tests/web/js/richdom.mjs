// A small tree-shaped fake DOM for the shared card and brief renderers (card.js, brief.js) under node.
// Elements keep children, attributes, dataset and click listeners; textContent reads the subtree like the
// real DOM and setting it drops the children. There is no parser anywhere: innerHTML is not implemented,
// so a renderer that used it would show nothing and fail its test.

class FakeNode {
  constructor(tag) {
    this.tagName = tag ? String(tag).toUpperCase() : "";
    this.children = [];
    this.parent = null;
    this.attrs = {};
    this.dataset = {};
    this.className = "";
    this.hidden = false;
    this.disabled = false;
    this.open = false;
    this.type = "";
    this.href = "";
    this.listeners = {};
    this._text = "";
  }
  get textContent() {
    return this.children.length ? this.children.map((c) => c.textContent).join("") : this._text;
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v ?? "");
  }
  append(...kids) {
    if (this._text && !this.children.length) { const t = textNode(this._text); t.parent = this; this.children.push(t); }
    this._text = "";
    for (const k of kids) {
      const node = typeof k === "string" ? textNode(k) : k;
      if (node.tagName === "#FRAGMENT") {
        for (const c of node.children) { c.parent = this; this.children.push(c); }
        node.children = [];
      } else {
        node.parent = this;
        this.children.push(node);
      }
    }
  }
  appendChild(k) { this.append(k); return k; }
  replaceChildren(...kids) { this.children = []; this._text = ""; this.append(...kids); }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
    if (k === "class") this.className = String(v);
    if (k.startsWith("data-")) this.dataset[k.slice(5).replace(/-([a-z])/g, (_m, c) => c.toUpperCase())] = String(v);
  }
  getAttribute(k) {
    if (k === "class") return this.className;
    return k in this.attrs ? this.attrs[k] : null;
  }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(name, fn) { (this.listeners[name] ||= []).push(fn); }
  click() {
    const ev = { target: this, currentTarget: this, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
    for (const fn of this.listeners.click || []) fn(ev);
    return ev;
  }
  get classList() {
    const node = this;
    const list = () => node.className.split(/\s+/).filter(Boolean);
    return {
      contains: (c) => list().includes(c),
      add: (...cs) => { node.className = [...new Set([...list(), ...cs])].join(" "); },
      remove: (...cs) => { node.className = list().filter((x) => !cs.includes(x)).join(" "); },
      toggle: (c, on) => {
        const v = on === undefined ? !list().includes(c) : !!on;
        if (v) node.classList.add(c); else node.classList.remove(c);
        return v;
      },
    };
  }
}

function textNode(t) {
  const n = new FakeNode("");
  n.tagName = "#TEXT";
  n._text = String(t);
  return n;
}

export function installRichDom() {
  const noQueries = () => { throw new Error("DOM query used"); };
  globalThis.Node = FakeNode;
  globalThis.window = globalThis;
  globalThis.document = {
    createElement: (tag) => new FakeNode(tag),
    createTextNode: (t) => textNode(t),
    createDocumentFragment: () => { const f = new FakeNode(""); f.tagName = "#FRAGMENT"; return f; },
    getElementById: noQueries,
    querySelector: noQueries,
    querySelectorAll: noQueries,
  };
  // A renderer that queries elements fails loudly; so does any HTML string API.
  for (const name of ["innerHTML", "outerHTML"]) {
    Object.defineProperty(FakeNode.prototype, name, {
      get() { throw new Error(`${name} read`); },
      set() { throw new Error(`${name} written`); },
    });
  }
  FakeNode.prototype.insertAdjacentHTML = () => { throw new Error("insertAdjacentHTML used"); };
  return { el: (tag) => new FakeNode(tag) };
}

// Depth-first walk: every element under (and including) root.
export function walk(root) {
  const out = [];
  const visit = (n) => { out.push(n); for (const c of n.children) visit(c); };
  visit(root);
  return out;
}

export const hasClass = (n, c) => String(n.className || "").split(/\s+/).includes(c);
export const byClass = (root, c) => walk(root).filter((n) => hasClass(n, c));
export const byTag = (root, t) => walk(root).filter((n) => n.tagName === t.toUpperCase());
