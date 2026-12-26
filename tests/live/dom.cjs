// 执行 js/live.js 与 js/day-strip.js 用的最小浏览器：只实现它用到的那部分 DOM、历史记录与时钟，不追求完整。
// 时钟由用例拨动，请求由用例答复，所以先后顺序是确定的；布局、样式与真实动画要在浏览器里看。
"use strict";

const VOID_TAGS = new Set(["input", "br", "img", "link", "meta"]);
const TOKEN_PATTERN = /<(\/?)([a-z][\w-]*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*>|([^<]+)/g;
const ATTRIBUTE_PATTERN = /([\w-]+)(?:="([^"]*)")?/g;
const SIMPLE_PATTERN = /:not\(((?:[^()"']|"[^"]*"|'[^']*')*)\)|:([\w-]+)|\[([\w-]+)(?:=["']([^"']*)["'])?\]|\.([\w-]+)|#([\w-]+)|([a-z][\w-]*|\*)/gy;
const ORIGIN = "http://demo.test";

function splitOutside(text, separator) {
  const parts = [""];
  let depth = 0;
  Array.from(text).forEach((char) => {
    depth += "([".includes(char) ? 1 : 0;
    depth -= ")]".includes(char) ? 1 : 0;
    if (depth === 0 && char === separator) {
      parts.push("");
    } else {
      parts[parts.length - 1] += char;
    }
  });
  return parts.map((part) => part.trim()).filter(Boolean);
}

function matchesPseudo(element, name) {
  const tests = {
    checked: () => element.checked,
    disabled: () => element.disabled,
    hover: () => element.ownerDocument.hovered !== null && element.contains(element.ownerDocument.hovered),
  };
  if (!tests[name]) {
    throw new Error("没有实现的伪类：" + name);
  }
  return tests[name]();
}

function matchesCompound(element, compound) {
  // :not() 会再进到这里，位置不能只记在共用的正则上
  let at = 0;
  while (at < compound.length) {
    SIMPLE_PATTERN.lastIndex = at;
    const match = SIMPLE_PATTERN.exec(compound);
    if (!match) {
      throw new Error("没有实现的选择器：" + compound.slice(at));
    }
    at = SIMPLE_PATTERN.lastIndex;
    const [, negated, pseudo, attribute, value, className, id, tag] = match;
    const isMatch =
      negated !== undefined ? !element.matches(negated)
        : pseudo ? matchesPseudo(element, pseudo)
          : attribute ? element.hasAttribute(attribute) && (value === undefined || element.getAttribute(attribute) === value)
            : className ? (element.getAttribute("class") || "").split(/\s+/).includes(className)
              : id ? element.getAttribute("id") === id
                : tag === "*" || element.localName === tag;
    if (!isMatch) {
      return false;
    }
  }
  return true;
}

// 只支持后代与子元素两种关系
function matchesComplex(element, selector) {
  const steps = splitOutside(selector.replace(/\s*>\s*/g, " >"), " ");
  const last = steps.pop();
  if (!matchesCompound(element, last.replace(/^>/, ""))) {
    return false;
  }
  if (steps.length === 0) {
    return true;
  }
  const rest = steps.join(" ");
  for (let parent = element.parentElement; parent; parent = parent.parentElement) {
    if (matchesComplex(parent, rest)) {
      return true;
    }
    if (last.startsWith(">")) {
      return false;
    }
  }
  return false;
}

class Target {
  constructor() {
    this.listeners = [];
  }

  addEventListener(type, listener, options) {
    const isCapture = options === true || Boolean(options && options.capture);
    this.listeners.push({ type, listener, isCapture });
  }

  removeEventListener(type, listener) {
    this.listeners = this.listeners.filter((entry) => entry.type !== type || entry.listener !== listener);
  }

  fire(event, isCapture) {
    this.listeners
      .filter((entry) => entry.type === event.type && entry.isCapture === isCapture)
      .forEach((entry) => entry.listener.call(this, event));
  }

  dispatchEvent(event) {
    event.target = this;
    const path = [];
    for (let node = this; node; node = node.parentElement || (node.isRoot ? node.ownerDocument : null)) {
      path.push(node);
    }
    path.slice().reverse().forEach((node) => node.fire(event, true));
    (event.bubbles ? path : path.slice(0, 1)).forEach((node) => node.fire(event, false));
    return !event.defaultPrevented;
  }
}

class FakeEvent {
  constructor(type, init) {
    Object.assign(this, { type, bubbles: false, detail: null, defaultPrevented: false }, init);
  }

  preventDefault() {
    this.defaultPrevented = true;
  }
}

class Text {
  constructor(text) {
    this.text = text;
    this.parentElement = null;
  }

  get textContent() {
    return this.text;
  }

  clone() {
    return new Text(this.text);
  }
}

class Element extends Target {
  constructor(localName, attributes, ownerDocument) {
    super();
    this.localName = localName;
    this.attributes = new Map(attributes);
    this.ownerDocument = ownerDocument;
    this.childNodes = [];
    this.parentElement = null;
    this.isRoot = false;
    this.scrollTop = 0;
    this.scrollLeft = 0;
    this.scrollWidth = 0;
    this.clientWidth = 0;
    this.isChecked = this.hasAttribute("checked");
    this.currentValue = null;
    const properties = new Map();
    this.style = {
      setProperty: (name, value) => properties.set(name, value),
      getPropertyValue: (name) => properties.get(name) || "",
      removeProperty: (name) => properties.delete(name),
      get length() {
        return properties.size;
      },
    };
  }

  get tagName() { return this.localName.toUpperCase(); }
  get children() { return this.childNodes.filter((node) => node instanceof Element); }
  get textContent() { return this.childNodes.map((node) => node.textContent).join(""); }
  set textContent(text) { this.replaceChildren(new Text(String(text))); }
  get isConnected() { return this.isRoot || Boolean(this.parentElement && this.parentElement.isConnected); }
  get hidden() { return this.hasAttribute("hidden"); }
  set hidden(isOn) { this.toggleAttribute("hidden", Boolean(isOn)); }
  get disabled() { return this.hasAttribute("disabled"); }
  set disabled(isOn) {
    this.toggleAttribute("disabled", Boolean(isOn));
    if (isOn && this.ownerDocument.activeElement === this) {
      this.ownerDocument.activeElement = this.ownerDocument.body;
    }
  }
  get open() { return this.hasAttribute("open"); }
  set open(isOn) { this.toggleAttribute("open", Boolean(isOn)); }
  get checked() { return this.isChecked; }
  set checked(isOn) { this.isChecked = Boolean(isOn); }
  get name() { return this.getAttribute("name") || ""; }
  get type() { return this.getAttribute("type") || (this.localName === "button" ? "submit" : "text"); }
  get defaultValue() { return this.getAttribute("value") || ""; }
  get value() { return this.currentValue === null ? this.defaultValue : this.currentValue; }
  set value(value) { this.currentValue = String(value); }
  get target() { return this.getAttribute("target") || ""; }
  get href() { return new URL(this.getAttribute("href"), this.ownerDocument.location.href).href; }
  get origin() { return new URL(this.href).origin; }
  get form() {
    const id = this.getAttribute("form");
    return id ? this.ownerDocument.querySelector("#" + id) : this.closest("form");
  }

  getAttribute(name) { return this.attributes.has(name) ? this.attributes.get(name) : null; }
  hasAttribute(name) { return this.attributes.has(name); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  removeAttribute(name) { this.attributes.delete(name); }
  toggleAttribute(name, isOn) {
    if (isOn) {
      this.attributes.set(name, this.attributes.get(name) || "");
    } else {
      this.attributes.delete(name);
    }
  }

  get classList() {
    const names = () => (this.getAttribute("class") || "").split(/\s+/).filter(Boolean);
    return {
      contains: (name) => names().includes(name),
      remove: (name) => this.setAttribute("class", names().filter((other) => other !== name).join(" ")),
    };
  }

  matches(selector) { return splitOutside(selector, ",").some((part) => matchesComplex(this, part)); }
  closest(selector) { return this.matches(selector) ? this : this.parentElement && this.parentElement.closest(selector); }
  contains(other) { return Boolean(other) && (other === this || this.contains(other.parentElement)); }
  querySelectorAll(selector) {
    return this.children.flatMap((child) => (child.matches(selector) ? [child] : []).concat(child.querySelectorAll(selector)));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }

  append(node) {
    node.parentElement = this;
    this.childNodes.push(node);
  }

  replaceChildren(...nodes) {
    this.childNodes.forEach((node) => { node.parentElement = null; });
    this.childNodes = [];
    nodes.forEach((node) => this.append(node));
    const active = this.ownerDocument.activeElement;
    if (active && !active.isConnected) {
      this.ownerDocument.activeElement = this.ownerDocument.body;
    }
  }

  remove() {
    this.parentElement.childNodes = this.parentElement.childNodes.filter((node) => node !== this);
    this.parentElement = null;
  }

  clone(ownerDocument) {
    const copy = new Element(this.localName, this.attributes, ownerDocument);
    this.childNodes.forEach((node) => copy.append(node.clone(ownerDocument)));
    return copy;
  }

  focus() {
    if (this.disabled) {
      return;
    }
    const document = this.ownerDocument;
    const previous = document.activeElement;
    document.activeElement = document.body;
    previous.dispatchEvent(new FakeEvent("focusout", { bubbles: true }));
    document.activeElement = this;
    this.dispatchEvent(new FakeEvent("focusin", { bubbles: true }));
  }

  blur() {
    this.ownerDocument.activeElement = this.ownerDocument.body;
    this.dispatchEvent(new FakeEvent("focusout", { bubbles: true }));
  }

  scrollIntoView() {}
  getClientRects() { return [{}]; }
  getBoundingClientRect() { return {}; }

  // 停用的按钮点了没有反应；没被拦下的点击接着提交表单
  click() {
    if (this.disabled) {
      return;
    }
    const isAllowed = this.dispatchEvent(new FakeEvent("click", { bubbles: true }));
    if (isAllowed && this.localName === "button" && this.type === "submit") {
      this.form.requestSubmit(this);
    }
  }

  requestSubmit(submitter) {
    const event = new FakeEvent("submit", { bubbles: true, submitter: submitter || null });
    if (this.dispatchEvent(event)) {
      throw new Error("表单没有被脚本接管：" + this.getAttribute("action"));
    }
  }
}

function parseInto(root, html) {
  let current = root;
  for (const [, slash, tag, attributes, text] of html.matchAll(TOKEN_PATTERN)) {
    if (text !== undefined) {
      current.append(new Text(text));
    } else if (slash) {
      if (current.localName !== tag) {
        throw new Error("标签没有配对：" + tag);
      }
      current = current.parentElement;
    } else {
      const pairs = Array.from(attributes.matchAll(ATTRIBUTE_PATTERN), ([, name, value]) => [name, value || ""]);
      const element = new Element(tag, pairs, root.ownerDocument);
      current.append(element);
      current = VOID_TAGS.has(tag) ? current : element;
    }
  }
}

function createDocument(html, location) {
  const document = new Target();
  document.location = location;
  document.hovered = null;
  document.hidden = false;
  document.visibilityState = "visible";
  document.documentElement = new Element("html", [], document);
  document.documentElement.isRoot = true;
  document.body = new Element("body", [], document);
  document.documentElement.append(document.body);
  document.activeElement = document.body;
  document.importNode = (node) => node.clone(document);
  ["querySelector", "querySelectorAll"].forEach((name) => {
    document[name] = (selector) => document.documentElement[name](selector);
  });
  parseInto(document.body, html);
  return document;
}

class FakeFormData {
  constructor(form) {
    this.pairs = form.ownerDocument.querySelectorAll("input")
      .filter((field) => field.form === form && field.name && !field.disabled)
      .filter((field) => field.type !== "checkbox" || field.checked)
      .map((field) => [field.name, field.value]);
  }

  append(name, value) { this.pairs.push([name, value]); }
  delete(name) { this.pairs = this.pairs.filter(([other]) => other !== name); }
  [Symbol.iterator]() { return this.pairs[Symbol.iterator](); }
}

// 让已经就绪的 Promise 都跑完
function drain() {
  return new Promise((resolve) => setImmediate(resolve));
}

/**
 * 打开一个页面并执行脚本。
 * @param {string} source 要执行的脚本源码。
 * @param {string} html 页面 body 的内容。
 * @param {string} path 页面地址。
 * @returns {object} document、requests（还没答复的请求）、sent（发过的全部请求）、advance（拨动时钟）。
 */
function openPage(source, html, path) {
  const location = new URL(path, ORIGIN);
  const document = createDocument(html, location);
  document.documentElement.setAttribute("data-motion", "");
  const timers = new Map();
  let now = 0;
  let lastTimer = 0;
  const requests = [];
  const sent = [];
  const go = (state, title, url) => { location.href = new URL(url, location.href).href; };
  const window = new Target();
  Object.assign(window, {
    document,
    location,
    history: { state: null, pushState: go, replaceState: go },
    noteCueShell: { isPlainClick: () => true },
    noteCueMotion: {
      flip: (scope, mutate) => mutate(),
      enter: () => {},
      leave: (element, done) => window.setTimeout(done, 150),
      settle: () => {},
      playIcon: () => {},
    },
    matchMedia: () => ({ matches: false }),
    getComputedStyle: () => ({ getPropertyValue: () => "250ms" }),
    setTimeout: (task, millis) => {
      lastTimer += 1;
      timers.set(lastTimer, { task, at: now + (millis || 0) });
      return lastTimer;
    },
    clearTimeout: (id) => timers.delete(id),
    fetch: (url, options) => new Promise((resolve) => {
      const request = { path: new URL(url, location.href).pathname, method: options.method || "GET", body: options.body };
      request.answer = async (answerHtml, answerUrl) => {
        requests.splice(requests.indexOf(request), 1);
        resolve({
          ok: true,
          status: 200,
          url: new URL(answerUrl || location.href, ORIGIN).href,
          text: () => Promise.resolve(answerHtml),
          body: { cancel: () => Promise.resolve() },
        });
        await drain();
      };
      requests.push(request);
      sent.push(request);
    }),
  });
  class FakeParser {
    parseFromString(text) { return createDocument(text, location); }
  }
  // 没有布局，大小不会变
  class FakeResizeObserver {
    observe() {}
  }
  const names = ["window", "document", "ResizeObserver", "performance", "FormData", "DOMParser", "CustomEvent", "HTMLFormElement"];
  new Function(...names, source)(window, document, FakeResizeObserver, { now: () => now }, FakeFormData, FakeParser, FakeEvent, Element);

  async function advance(millis) {
    const end = now + millis;
    for (;;) {
      await drain();
      const due = Array.from(timers).filter(([, timer]) => timer.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) {
        break;
      }
      now = Math.max(now, due[1].at);
      timers.delete(due[0]);
      due[1].task();
    }
    now = end;
    await drain();
  }
  return { document, window, requests, sent, advance };
}

module.exports = { openPage, drain, FakeEvent };
