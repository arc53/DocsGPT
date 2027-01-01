// The first script in the frame that holds the visual. It runs before any code of the visual and
//
//   1. closes the ways out that no header closes,
//   2. puts the visual's HTML on the page, without the elements and fields a visual may not have,
//   3. starts our charts, then the visual's own scripts,
//   4. tells the app the visual's size, that it is drawn, and what went wrong.
//
// Everything under "Guards" must hold against the visual's own code, which can replace every method and prototype it
// can reach. So guards use only what is saved here, before that code runs, and never call a method through an object.

const LOOP_LIMIT_MS = 1000; // how long a visual's code may stay in loops
const FONT_WAIT_MS = 400; // how long a finished visual waits for its font and its pictures
const LOAD_WAIT_MS = 2000; // Chrome's load event never comes when the policy blocks the file of an SVG <use>
const EMPTY_WAIT_MS = 2000; // how long a visual may stay empty before it counts as not drawn
const SLIDER_WAIT_MS = 100; // how long the visual has to write a slider's new value and its results
const LATER_WAITS_MS = [400, 1000]; // then they are read again: a result can come later, or count up to its number
const SEARCH_LIMIT_MS = 100; // how long the search for results may take
const MAX_RESULTS = 6; // of a visual, for the next question
const MAX_UNASKED_MOVES = 3; // how often a visual may go to a #part of its page without a press of the reader

const root = document.documentElement;
const scriptsOn = root.dataset.scripts === 'on'; // off: the visual's own scripts don't run

const { apply } = Reflect;
/** `method` as a function that takes its object first: it still works when the visual replaces the method. */
const saved =
  (method) =>
  (self, ...args) =>
    apply(method, self, args);
const savedGetter = (prototype, name) => saved(Object.getOwnPropertyDescriptor(prototype, name).get);
const { getPrototypeOf } = Reflect;
const typeError = TypeError.prototype;
/** The same for any object: null when it is not of the kind that has the property. */
const savedGetterOrNull = (prototype, name) => {
  const get = savedGetter(prototype, name);
  return (object) => {
    try {
      return get(object);
    } catch (error) {
      if (getPrototypeOf(error) === typeError) return null;
      throw error; // the stack is full
    }
  };
};
/** Gives an object a value the visual can't change back. */
const lock = (object, name, value) => {
  Reflect.deleteProperty(object, name);
  Reflect.defineProperty(object, name, { value, writable: false, configurable: false });
};
const preventDefault = saved(Event.prototype.preventDefault);
const stopEvent = saved(Event.prototype.stopImmediatePropagation);
const pathOf = saved(Event.prototype.composedPath);
const now = performance.now.bind(performance);
const later = setTimeout.bind(window);

// ---------- Messages to the app. The visual can send the same ones, so the app believes none of them.

const outerFrame = window.parent;
const post = saved(outerFrame.postMessage);
const send = (type, data) => post(outerFrame, { visual: 1, type, ...data }, '*');
send('started');

let hadError = false;
const reportError = (error) => {
  const message = String(error?.message || error).slice(0, 300);
  if (/ResizeObserver loop/.test(message)) return; // harmless, browsers report it as an error
  hadError = true;
  send('error', { message });
};
addEventListener('error', (event) => event.message && reportError(event.message));
addEventListener('unhandledrejection', (event) => reportError(event.reason));

const blockedHosts = new Set();
/** Tells the app that the visual wanted something from the internet: the host name, or '' when there is none. */
const reportInternet = (address) => {
  let host = '';
  try {
    host = new URL(address, 'https://relative.invalid').hostname.replace('relative.invalid', '');
  } catch {
    // no address
  }
  if (blockedHosts.size > 5 || blockedHosts.has(host)) return;
  blockedHosts.add(host);
  send('blocked', { what: 'internet', host });
};
addEventListener('securitypolicyviolation', (event) => {
  // A visual without its own font or style sheet still says everything.
  if (/font|style/.test(event.effectiveDirective)) return;
  if (/^(https?|wss?):/.test(event.blockedURI)) reportInternet(event.blockedURI);
});

// ---------- Guard: interfaces that reach the network without asking the Content-Security-Policy

for (const name of Object.getOwnPropertyNames(window)) {
  // WebRTC and WebTransport connect by themselves. XSLT makes elements our HTML filter doesn't see. The picture of a
  // playing sound (MediaMetadata) is loaded by the browser, not by the page.
  if (/^(webkit|moz)?(RTC|WebTransport|XSLT|MediaMetadata)/.test(name)) lock(window, name, undefined);
}

// ---------- Guard: no <script>, <link>, <iframe>, <meta> and the like, however they are made
//
// <link rel="preconnect"> sends a host name out in Safari and Firefox, and no header stops it. A nested frame would
// have its own fresh set of the interfaces above. For a <script> see failScript. Every text that becomes HTML goes
// through filterHtml, and once more through createHTML where the browser has Trusted Types: the policy has
// `require-trusted-types-for 'script'`.

const BANNED = 'link|meta|base|iframe|frame|frameset|fencedframe|portal|object|embed|applet';
// In XML a tag can have a prefix made of almost any character, and an entity can hold a tag.
const BANNED_TAG = new RegExp(`<!ENTITY|</?(?:[^ \\t\\n\\f\\r/<>]*:)?(?=(?:script|${BANNED})(?:[\\s/>]|$))`, 'gi');
const BANNED_NAME = new RegExp(`^(?:.*:)?(?:${BANNED})$`, 'is');
const SCRIPT_NAME = /^(?:.*:)?script$/is;
const execute = saved(RegExp.prototype.exec);
const slice = saved(String.prototype.slice);
const toText = String;

/** `text.replace(pattern, change)` for a pattern that finds all, without any method the visual could have replaced. */
const replaceEach = (text, pattern, change) => {
  let changed = '';
  let copied = 0;
  let found;
  pattern.lastIndex = 0;
  while ((found = execute(pattern, text))) {
    changed += slice(text, copied, found.index) + change(found[0]);
    copied = found.index + found[0].length;
  }
  return changed + slice(text, copied);
};
/** Renames banned tags: <link> becomes <x-link>, which is nothing to the browser. */
const filterHtml = (html) => replaceEach(html, BANNED_TAG, (tag) => `${tag}x-`);
let parsingPage = false; // our own parsing of the visual: it takes the banned elements out itself, to report them
window.trustedTypes?.createPolicy('default', {
  createHTML: (html) => (parsingPage ? html : filterHtml(html)),
  createScript: (code) => code, // eval is how the visual's scripts run
  // Nothing loads from the internet, so the app names the site. Never null, which would throw in the visual's code.
  createScriptURL(url) {
    if (execute(/^(data|blob):/i, url)) return url; // these reach nothing, and the policy stops them
    reportInternet(url);
    return 'about:blank';
  },
});

const filtered = (value) => filterHtml(value === null ? '' : toText(value));
const textSetter = (prototype, name) => {
  const { get, set } = Object.getOwnPropertyDescriptor(prototype, name);
  Object.defineProperty(prototype, name, {
    get,
    set(value) {
      apply(set, this, [filtered(value)]);
    },
    configurable: false,
  });
  return saved(set);
};
textSetter(Element.prototype, 'innerHTML');
textSetter(ShadowRoot.prototype, 'innerHTML');
const setOuterHtml = textSetter(Element.prototype, 'outerHTML');
const { insertAdjacentHTML } = Element.prototype;
lock(Element.prototype, 'insertAdjacentHTML', function (position, html) {
  apply(insertAdjacentHTML, this, [position, filtered(html)]);
});
const { createContextualFragment } = Range.prototype;
lock(Range.prototype, 'createContextualFragment', function (html) {
  return apply(createContextualFragment, this, [filtered(html)]);
});
const { parseFromString } = DOMParser.prototype;
lock(DOMParser.prototype, 'parseFromString', function (text, type) {
  return apply(parseFromString, this, [filtered(text), type]);
});

const { createElement, createElementNS } = Document.prototype;
const allowedName = (value) => {
  const name = toText(value); // once: an object could give another name each time
  if (execute(SCRIPT_NAME, name)) return 'x-script'; // see failScript
  return execute(BANNED_NAME, name) ? 'x-blocked' : name;
};
lock(Document.prototype, 'createElement', function (name, options) {
  return apply(createElement, this, [allowedName(name), options]);
});
lock(Document.prototype, 'createElementNS', function (namespace, name, options) {
  return apply(createElementNS, this, [namespace, allowedName(name), options]);
});
const defineElement = CustomElementRegistry.prototype.define;
lock(CustomElementRegistry.prototype, 'define', function (name, constructor) {
  return apply(defineElement, this, [name, constructor]); // without `extends`, which can name <link>
});
lock(DOMImplementation.prototype, 'createDocument', undefined);
// Methods that take HTML in another way, or in pieces that the filter would not recognize.
for (const prototype of [Element.prototype, ShadowRoot.prototype, Document, Document.prototype])
  for (const name of Object.getOwnPropertyNames(prototype))
    if (/HTML(Unsafe)?$/.test(name) && !/^(inner|outer|get|insertAdjacent)HTML$/.test(name))
      lock(prototype, name, undefined);
lock(Document.prototype, 'open', () => {});
lock(Document.prototype, 'close', () => {});

// ---------- Guard: only pixels get an address
//
// The policy allows pictures at `blob:` addresses, and each file gets its address as a PNG. An <img> looks at the bytes
// and shows any pixels. For an SVG see pictures.js.

const createAddress = URL.createObjectURL.bind(URL);
const sliceOf = saved(Blob.prototype.slice);
const sizeOfFile = savedGetter(Blob.prototype, 'size');
const typeOfFile = savedGetter(Blob.prototype, 'type');
lock(URL, 'createObjectURL', (file) =>
  execute(/^image\/svg\+xml\b/, typeOfFile(file))
    ? nameSvgFile(file)
    : createAddress(sliceOf(file, 0, sizeOfFile(file), 'image/png')),
);

// ---------- Guard: no fields for passwords, cards, codes or files. A visual has no box around it, so a reader could
// take its fields for the app's own.

const SECRET_FIELDS = [
  '[type=password i]',
  '[type=file i]',
  ...['cc-', 'password', 'one-time-code', 'username', 'webauthn'].map((name) => `[autocomplete*=${name} i]`),
].join();
const findInDocument = saved(Document.prototype.querySelectorAll);
const findInFragment = saved(DocumentFragment.prototype.querySelectorAll);
const lengthOf = savedGetter(NodeList.prototype, 'length');
const removeElement = saved(Element.prototype.remove);
const computedStyle = getComputedStyle.bind(window);
const cssProperty = saved(CSSStyleDeclaration.prototype.getPropertyValue);

let reportedField = false;
const reportField = () => {
  if (!reportedField) send('blocked', { what: 'field' });
  reportedField = true;
};
const removedFields = new WeakSet(); // their labels go later, see removeLabels
const remember = saved(WeakSet.prototype.add);
const removeField = (field) => {
  removeElement(field);
  reportField();
  remember(removedFields, field);
};
// All shadow roots of the page. Not an array: the visual can change what writing to an array does.
const shadowRoots = Object.create(null);
let shadowRootCount = 0;
/** Calls `act` with every element in the page and its shadow roots that matches. */
const findEverywhere = (selector, act) => {
  const each = (found) => {
    for (let n = 0; n < lengthOf(found); n++) act(found[n]);
  };
  each(findInDocument(document, selector));
  for (let n = 0; n < shadowRootCount; n++) each(findInFragment(shadowRoots[n], selector));
};
const removeSecretFields = () => findEverywhere(SECRET_FIELDS, removeField);

const attachShadow = Element.prototype.attachShadow;
lock(Element.prototype, 'attachShadow', function (options) {
  // Always open: each root is searched like the page itself.
  const shadow = apply(attachShadow, this, [{ mode: 'open', delegatesFocus: !!options?.delegatesFocus }]);
  shadowRoots[shadowRootCount++] = shadow;
  watchTree(shadow);
  return shadow;
});

// Text that shows dots while the reader writes it is a password field too, also when it is a part of editable text.
const NO_DOTS = /^(none)?$/;
const removeDots = (field) => {
  if (!execute(NO_DOTS, cssProperty(computedStyle(field), '-webkit-text-security'))) removeField(field);
};
for (const type of ['focusin', 'keydown', 'input'])
  addEventListener(
    type,
    () => {
      removeSecretFields();
      findEverywhere(':read-write, :read-write *', removeDots);
    },
    true,
  );

// ---------- Guard: links are text with the address next to it. A visual opens nothing, and a click on a link would
// make some browsers connect to its host before the policy stops them. Links inside the page (#part) stay.

const SVG = 'http://www.w3.org/2000/svg';
const LINKS = ':is(a, area, math, math *)[*|href]:not([*|href^="#"])';
const ANIMATED_LINKS = ':is(set, animate)[attributeName$="href" i]';
const getAttribute = saved(Element.prototype.getAttribute);
const setAttribute = saved(Element.prototype.setAttribute);
const removeAttribute = saved(Element.prototype.removeAttribute);
const attributeNames = saved(Element.prototype.getAttributeNames);

/** Host and path of an address, or '' for one that says nothing to a reader. */
const readableAddress = (url) => {
  try {
    const address = new URL(url);
    if (address.protocol === 'mailto:') return address.pathname;
    if (/^https?:$/.test(address.protocol))
      return address.host + (address.pathname + address.search).replace(/\/$/, '');
  } catch {
    // not an address by itself
  }
  return '';
};
const showAddress = (element, url) => {
  element.querySelector(':scope > .link-address')?.remove();
  const address = readableAddress(url);
  if (!address) return;
  if (element.namespaceURI === SVG) {
    const title = document.createElementNS(SVG, 'title');
    title.textContent = address;
    element.prepend(title);
    return;
  }
  element.title = url.slice(0, 500);
  if (element.textContent.includes(address)) return;
  const note = document.createElement('span');
  note.className = 'link-address';
  note.textContent = ` (${address.length > 80 ? `${address.slice(0, 79)}…` : address})`;
  element.append(note);
};
const disarmLink = (element) => {
  const names = attributeNames(element);
  let url = '';
  for (let n = 0; n < names.length; n++) {
    if (!execute(/(^|:)href$/i, names[n])) continue; // also xlink:href, with any prefix
    url = getAttribute(element, names[n]);
    removeAttribute(element, names[n]);
  }
  setAttribute(element, 'data-link', '');
  try {
    showAddress(element, url);
  } catch {
    // the visual replaced a method this needs: its links then have no address next to them
  }
};
const disarmLinks = () => {
  findEverywhere(ANIMATED_LINKS, removeElement);
  findEverywhere(LINKS, disarmLink);
};
addEventListener('pointerover', disarmLinks, true); // also what the observer below doesn't see

// What is left is a link that gets its address in the click itself, so no link does anything by itself. Firefox
// connects when the mouse goes down on it. And a file field that a script has just made is still there: it must not
// open the file dialog.
const FILE_FIELD = 'input[type=file i]';
const matches = saved(Element.prototype.matches);
const isConnected = savedGetter(Node.prototype, 'isConnected');
const documentOf = savedGetterOrNull(Node.prototype, 'ownerDocument');
const isInPage = (node) => isConnected(node) && documentOf(node) === document;
const goTo = location.replace.bind(location);
const nameOf = savedGetterOrNull(Element.prototype, 'localName');
const isLink = (node) => !!execute(/^(a|area)$/i, nameOf(node) ?? '');
const isLabel = (node) => nameOf(node) === 'label';
const isFileField = (node) => nameOf(node) === 'input' && matches(node, FILE_FIELD);

let press = null; // the reader's last click
let pressPath = [];
for (const type of ['mousedown', 'click', 'auxclick'])
  addEventListener(
    type,
    (event) => {
      const path = pathOf(event);
      if (event.isTrusted) {
        press = event;
        pressPath = path;
      }
      for (let n = 0; n < path.length; n++) {
        if (isFileField(path[n])) preventDefault(event);
        if (!isLink(path[n])) continue;
        preventDefault(event);
        const part = getAttribute(path[n], 'href');
        if (type === 'click' && event.isTrusted && part && execute(/^#./, part)) goTo(`about:srcdoc${part}`);
        return;
      }
    },
    true,
  );
/** Cancels the reader's click when its label has left the page: the click on the label's field would not be heard. */
const cancelLostPress = () => {
  for (let n = 0; n < pressPath.length; n++)
    if (isLabel(pressPath[n]) && !isInPage(pressPath[n])) preventDefault(press);
};

// The listener above can't stop what a script starts: it hears nothing outside the page and no event that stays in a
// shadow root, and it fails when the stack is full. So an event of a script that could open something is cancelled
// before it starts.
const OPENS = /^(mousedown|(aux)?click|key(down|press|up)|DOMActivate)$/;
const parentOf = savedGetterOrNull(Node.prototype, 'parentNode');
const previousOf = savedGetter(Node.prototype, 'previousSibling');
const rootOf = saved(Node.prototype.getRootNode);
const hostOf = savedGetterOrNull(ShadowRoot.prototype, 'host');
const slotOf = savedGetterOrNull(Element.prototype, 'assignedSlot');
const slotOfText = savedGetterOrNull(Text.prototype, 'assignedSlot');
const typeOf = savedGetter(Event.prototype, 'type');
const isCancelable = savedGetter(Event.prototype, 'cancelable');
/** Whether an event at `target` passes a link, a file field or a label. */
const passesOpener = (target) => {
  let node = target;
  while (node) {
    if (isLink(node) || isLabel(node) || isFileField(node)) return true;
    node = slotOf(node) ?? slotOfText(node) ?? parentOf(node) ?? hostOf(node);
  }
  return false;
};
const dispatch = saved(EventTarget.prototype.dispatchEvent);
lock(EventTarget.prototype, 'dispatchEvent', function (event) {
  if (execute(OPENS, typeOf(event))) {
    if (documentOf(this) && !isInPage(this)) return true; // an element outside the page
    if (passesOpener(this)) {
      if (!isCancelable(event)) return true;
      preventDefault(event);
    }
  }
  return dispatch(this, event);
});
const PageMouseEvent = MouseEvent;
const click = saved(HTMLElement.prototype.click);
lock(HTMLElement.prototype, 'click', function () {
  if (!isInPage(this)) return;
  if (!passesOpener(this)) {
    click(this);
    return;
  }
  const event = new PageMouseEvent('click', { bubbles: true, cancelable: true, composed: true });
  preventDefault(event);
  dispatch(this, event);
});

// A field can't become a file field either, for example while it is clicked. These are all the ways to change its type.
const attributeName = savedGetterOrNull(Attr.prototype, 'name');
const attributeValue = savedGetter(Attr.prototype, 'value');
const setAttributeValue = saved(Object.getOwnPropertyDescriptor(Attr.prototype, 'value').set);
const allowedValue = (value, attribute) => {
  if (!execute(/^file$/i, value) || !execute(/^type$/i, attribute())) return value;
  reportField();
  return 'hidden';
};
for (const [prototype, name, attribute] of [
  [HTMLInputElement.prototype, 'type', () => 'type'],
  [Attr.prototype, 'value', attributeName],
  [Node.prototype, 'nodeValue', attributeName],
  [Node.prototype, 'textContent', attributeName],
]) {
  const { get, set } = Object.getOwnPropertyDescriptor(prototype, name);
  Object.defineProperty(prototype, name, {
    get,
    set(value) {
      const text = value === null || value === undefined ? value : toText(value); // once, as above
      apply(set, this, [allowedValue(text, () => attribute(this))]);
    },
    configurable: false,
  });
}
const { setAttributeNS } = Element.prototype;
lock(Element.prototype, 'setAttribute', function (name, value) {
  const attribute = toText(name);
  const allowed = allowedValue(toText(value), () => attribute);
  if (execute(TAKES_PICTURES, attribute)) setWithPictures(this, attribute, allowed);
  else setAttribute(this, attribute, allowed);
});
lock(Element.prototype, 'setAttributeNS', function (namespace, name, value) {
  const attribute = toText(name);
  const allowed = allowedValue(toText(value), () => attribute);
  const picture = execute(TAKES_PICTURES, attribute);
  if (picture && (namespace == null || namespace === '') && !execute(/:/, attribute))
    return setWithPictures(this, attribute, allowed);
  const text = picture ? withPixels(allowed) : allowed;
  apply(setAttributeNS, this, [namespace, attribute, text]);
});
for (const [prototype, name] of [
  [Element.prototype, 'setAttributeNode'],
  [Element.prototype, 'setAttributeNodeNS'],
  [NamedNodeMap.prototype, 'setNamedItem'],
  [NamedNodeMap.prototype, 'setNamedItemNS'],
]) {
  const method = prototype[name];
  lock(prototype, name, function (attribute) {
    setAttributeValue(
      attribute,
      allowedValue(attributeValue(attribute), () => attributeName(attribute)),
    );
    return apply(method, this, [attribute]);
  });
}

const { showPicker } = HTMLInputElement.prototype;
lock(HTMLInputElement.prototype, 'showPicker', function () {
  if (!isFileField(this)) apply(showPicker, this, []);
});

// ---------- Guard: nothing passes between the visual and the clipboard, files or other pages except what the reader
// copies

for (const type of ['copy', 'cut']) addEventListener(type, (event) => stopEvent(event), true);
lock(Document.prototype, 'execCommand', () => false);
lock(Navigator.prototype, 'clipboard', undefined);
// A page can put a web address into what is dragged out of it, and the browser opens the address where it is dropped.
// A file dropped into the frame would open in a new tab.
for (const type of ['dragstart', 'dragenter', 'dragover', 'drop'])
  addEventListener(
    type,
    (event) => {
      preventDefault(event);
      stopEvent(event);
    },
    true,
  );

// ---------- Guard: loops (see loop-guard.js). One task may stay in loops for LOOP_LIMIT_MS; after the first stop every
// later loop stops at once.

const nextTask = new MessageChannel();
const postNextTask = saved(MessagePort.prototype.postMessage);
let loopRounds = 0;
let loopingSince = 0;
let loopsStopped = false;
nextTask.port1.onmessage = () => {
  loopingSince = 0;
};
const loopTick = () => {
  if (loopsStopped) throw new Error('Stopped: a loop did not end');
  if (++loopRounds & 15) return true;
  const time = now();
  if (!loopingSince) {
    loopingSince = time;
    postNextTask(nextTask.port2, 0);
  } else if (time - loopingSince > LOOP_LIMIT_MS) {
    loopsStopped = true;
    send('stopped');
    throw new Error('Stopped: a loop did not end');
  }
  return true;
};
lock(window, '__loopTick', loopTick);
lock(window, '__loopEach', function* (list) {
  for (const item of list) {
    loopTick();
    yield item;
  }
});
// A chain of promises that never ends holds the browser just as a loop does.
const { then } = Promise.prototype;
Promise.prototype.then = function (...callbacks) {
  loopTick();
  return apply(then, this, callbacks);
};
const queueTask = saved(window.queueMicrotask);
window.queueMicrotask = (callback) => {
  loopTick();
  queueTask(window, callback);
};
// So does code that changes the page each time it hears of a change.
const PageObserver = MutationObserver; // ours goes on after a stop
window.MutationObserver = class extends MutationObserver {
  constructor(callback) {
    super(function (...args) {
      loopTick();
      return apply(callback, this, args);
    });
  }
};

// ---------- Guard: a visual can't take the keyboard from the message box or move the chat, only do so inside itself
// while the reader is in it

const activation = navigator.userActivation;
const activationIsActive = savedGetter(UserActivation.prototype, 'isActive');
const hasFocus = saved(Document.prototype.hasFocus);
const phaseOf = savedGetter(Event.prototype, 'eventPhase');
/**
 * Whether the reader has just pressed something here and has not left since. An activation goes on for seconds after
 * the reader clicked the message box, so the frame must have the keyboard too. It has none yet in a press that the
 * visual cancels. An event that a script sends again is no longer trusted.
 */
const readerIsHere = () =>
  activationIsActive(activation) && (hasFocus(document) || (!!press?.isTrusted && phaseOf(press) > 0));
const focusFrame = saved(window.focus);
const afterPress = (prototype, name, instead = () => {}) => {
  const method = prototype?.[name];
  if (!method) return;
  lock(prototype, name, function (...args) {
    return apply(readerIsHere() ? method : instead, this, args);
  });
};
afterPress(window, 'focus');
for (const prototype of [HTMLElement.prototype, SVGElement.prototype, window.MathMLElement?.prototype])
  afterPress(prototype, 'focus');
for (const { prototype } of [HTMLInputElement, HTMLTextAreaElement]) {
  afterPress(prototype, 'select');
  afterPress(prototype, 'setSelectionRange');
}
for (const name of ['show', 'showModal'])
  afterPress(HTMLDialogElement.prototype, name, function () {
    setAttribute(this, 'open', ''); // open, without taking the focus
  });
// An "invalid" event comes before the browser takes the reader to a wrong field, a "command" event before a button
// opens a dialog.
for (const type of ['invalid', 'command'])
  addEventListener(
    type,
    (event) => {
      if (!readerIsHere()) preventDefault(event);
    },
    true,
  );
const removeAutofocus = () => findEverywhere('[autofocus]', (element) => removeAttribute(element, 'autofocus'));
addEventListener('beforetoggle', removeAutofocus, true); // a popover is about to open
afterPress(Element.prototype, 'scrollIntoView');
afterPress(Element.prototype, 'scrollIntoViewIfNeeded');
afterPress(Selection.prototype, 'modify'); // Firefox scrolls to its end
lock(window, 'find', () => false); // scrolls to what it finds, and in Firefox takes the keyboard
afterPress(window.SpeechSynthesis?.prototype, 'speak');

// A video can also leave the frame, for a window above all others or for the whole screen.
for (const name of [
  'requestPictureInPicture',
  'webkitSetPresentationMode',
  'webkitEnterFullscreen',
  'webkitEnterFullScreen',
])
  lock(HTMLVideoElement.prototype, name, undefined);

// The frame shares its history with the app: going back in it would take the reader out of the chat.
for (const name of ['back', 'forward', 'go', 'pushState', 'replaceState']) lock(History.prototype, name, () => {});

// `location` can't be changed. Each new #part is one more step "back" for the reader, and in Firefox it takes the
// keyboard to a field with that id. So a visual that goes to its parts again and again by itself is stopped.
let unaskedMoves = 0;
addEventListener(
  'hashchange',
  () => {
    if (!readerIsHere() && ++unaskedMoves > MAX_UNASKED_MOVES) send('stopped');
  },
  true,
);

// ---------- Stand-ins for what throws in a sandboxed frame and visuals often use

const memoryStorage = () => {
  const items = new Map();
  return {
    getItem: (key) => items.get(String(key)) ?? null,
    setItem: (key, value) => void items.set(String(key), String(value)),
    removeItem: (key) => void items.delete(String(key)),
    clear: () => items.clear(),
    key: (index) => [...items.keys()][index] ?? null,
    get length() {
      return items.size;
    },
  };
};
lock(window, 'localStorage', memoryStorage());
lock(window, 'sessionStorage', memoryStorage());
startPictures();

// ---------- Messages from the app, passed on by the outer frame

const themeStyle = document.getElementById('theme');
themeStyle.removeAttribute('id'); // the visual may have a "theme" of its own
let charts = null;
let fontDone = false;
let fontFile = null; // for the pictures of charts
const themeChanged = () => window.dispatchEvent(new Event('themechange')); // for a visual that draws on a canvas
const FROM_APP = {
  theme({ css }) {
    themeStyle.textContent = css;
    themeChanged();
  },
  ping: () => send('pong'),
  painted: receivePainted,
  async font({ bytes }) {
    if (bytes) {
      const face = new FontFace('Inter', bytes, { weight: '100 900' });
      document.fonts.add(face);
      try {
        await face.load();
        fontFile = new Blob([bytes], { type: 'font/ttf' });
      } catch {
        // not a font: the system's own is used
      }
      newPen();
      charts?.draw(); // labels have other widths with it
    }
    fontDone = true;
    themeChanged();
  },
  view: ({ asTable }) => charts?.showAsTable(asTable),
  async export({ id, format, chart, colors }) {
    const data = format === 'png' ? await charts?.toPng(chart, colors, fontFile) : charts?.toRows(chart);
    send('export', { id, format, data: data ?? null });
  },
};
addEventListener('message', ({ source, data }) => {
  if (source === outerFrame && Object.hasOwn(FROM_APP, data?.type)) FROM_APP[data.type](data);
});

// Two keys belong to the app. Nothing else that is typed here leaves the frame.
addEventListener(
  'keydown',
  (event) => {
    if (!event.isTrusted) return;
    if (event.key === 'Escape' && !document.querySelector('dialog[open], :popover-open'))
      send('key', { key: 'Escape' });
    if ((event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k') {
      preventDefault(event);
      send('key', { key: 'Search' });
    }
  },
  true,
);
// The app counts a press once the frame has the focus. A finger gives it only as it lifts, just before the click.
for (const type of ['pointerdown', 'click'])
  addEventListener(type, (event) => event.isTrusted && send('pressed'), true);

// ---------- Sliders the reader moved, and the results the visual then shows: the app puts them above the message box,
// for the next question. A script that moves a slider makes no trusted event. But the visual can send these messages by
// itself, so nothing here is a guard: the reader sees what goes with the question.

// Enough to find a slider's number in its label. The app also compares the sign and the decimals (visualMessages.ts).
const digitsOf = (text) => text.replace(/\D/g, '');
/** A slider's name, null when it has none, and its number as the visual shows it. */
const readSlider = (slider) => {
  const label = labelOf(slider)?.cloneNode(true);
  // The number a label shows is the value, not a part of the name.
  const allWords = label?.textContent.trim();
  const isNumber = ({ textContent }) =>
    digitsOf(textContent) === digitsOf(slider.value) && textContent.trim() !== allWords;
  // The innermost one: around it can stand the name too.
  let number = label && [...label.querySelectorAll('*')].filter(isNumber).at(-1);
  // "<div><output>26</output> months</div>" is all value.
  while (number && number.parentNode !== label && SHORT_NUMBER.test(trimText(number.parentNode.textContent)))
    number = number.parentNode;
  const shown = number?.textContent;
  number?.remove();
  const name = label ? labelWords(label) : slider.getAttribute('aria-label');
  // "Term: 26 months": what is left behind the colon is the unit.
  const [, words, unit] = (number && name.match(/^(.*[^\s:=–—])\s*[:=–—]\s*(\S{1,7})$/)) || [];
  if (!unit) return { name, shown };
  return { name: words, shown: /^\p{Sc}$/u.test(unit) ? unit + shown.trim() : `${shown.trim()} ${unit}` };
};

// As in visualMessages.ts, which checks it again: a number with a short unit before or after it.
const SHORT_NUMBER = /^[^\d:]{0,4}\d[\d.,'’ ]{0,20}[^\d:]{0,8}$/;
const NO_RESULT = 'label, button, select, table, figure, svg, .steps';
/**
 * The results the visual shows: "<span>Fee</span><b>€420</b>", in any elements. So a result is an element that holds
 * a number and nothing else, right behind one with its name. None when the search takes too long.
 */
const readResults = (sliderNames, until) => {
  const textOf = (node) => trimText(node?.textContent);
  const isNumber = (node) => SHORT_NUMBER.test(textOf(node));
  const before = (node) => {
    let other = node.previousSibling;
    while (other && isGap(other)) other = other.previousSibling;
    return other;
  };
  const isShown = (element) =>
    element.checkVisibility?.({ visibilityProperty: true, opacityProperty: true }) ??
    element.getClientRects().length > 0;
  // "<div><span>Fee</span><b>420</b></div>" around one, not a number after "EUR".
  const hasName = (element) => {
    const first = textOf(element.firstElementChild);
    return /^\D*\p{L}\D*$/u.test(first) && textOf(element).startsWith(first);
  };
  // "<b>€420</b><span>Fee</span>": these words are the name of the number in front of them.
  const named = new Set();
  const isOfOther = (name) => {
    const first = name.firstElementChild;
    if (isNumber(first) && textOf(name).startsWith(textOf(first))) return true;
    const other = before(name);
    return isNumber(other) && !named.has(other);
  };
  const found = [];
  for (const element of document.body.querySelectorAll('*')) {
    if (now() > until) return [];
    const name = before(element);
    if (!name || !isNumber(element) || !/\p{L}/u.test(textOf(name)) || isOfOther(name)) continue;
    named.add(element);
    if (name.nodeType !== Node.ELEMENT_NODE || name.contains(found.at(-1)?.element ?? null)) continue;
    if (hasName(element) || element.closest(NO_RESULT) || !isShown(element) || !isShown(name)) continue;
    const label = labelWords(name);
    const value = trimText(element.innerText); // without what is hidden in it
    if (!/\p{L}/u.test(label) || label.length > LONGEST_NAME || sliderNames.includes(label)) continue;
    if (!SHORT_NUMBER.test(value)) continue;
    if (found.length > MAX_RESULTS) break;
    found.push({ element, label, value });
  }
  // Two with one name, each in a card of its own: nobody could tell which is which.
  const isOnly = ({ label }) => found.filter((other) => other.label === label).length === 1;
  return found
    .slice(0, MAX_RESULTS)
    .filter(isOnly)
    .map(({ label, value }) => ({ label, value }));
};

const movedSliders = new Map(); // each with a number, for the app to tell them apart
const justMoved = new Set();
let sliderCount = 0;
let sentResults;
let sliderTimer;
/** A calculator that draws itself again has a new slider for the old one, with the same name. */
const followRedrawn = (names) => {
  for (const [slider, number] of [...movedSliders]) {
    if (slider.isConnected) continue;
    const { name } = readSlider(slider);
    const same = [...names.keys()].filter((other) => names.get(other) === name);
    if (same.length !== 1) continue;
    movedSliders.delete(slider);
    movedSliders.set(same[0], number);
    if (justMoved.delete(slider)) justMoved.add(same[0]);
  }
};
const sendValues = (reading = 0) => {
  // A finger moves a slider without giving the frame the focus.
  if (justMoved.size && !hasFocus(document) && activationIsActive(activation)) focusFrame(window);
  const until = now() + SEARCH_LIMIT_MS;
  const names = new Map();
  for (const slider of document.querySelectorAll('input[type=range]')) {
    if (now() > until) break;
    names.set(slider, readSlider(slider).name);
  }
  followRedrawn(names);
  // Code that failed may have left the results of other values on the page.
  const results = hadError ? [] : readResults([...names.values()], until);
  const areNew = JSON.stringify(results) !== sentResults;
  // Once the reader has left, the app takes any results as "no longer true": a number field changes when it is left.
  if (areNew || (!reading && (justMoved.size || hasFocus(document)))) {
    // All of them: a button can also set a slider that the reader moved before.
    for (const [slider, number] of movedSliders) {
      const { name, shown } = readSlider(slider);
      const moved = justMoved.has(slider);
      if (name) send('slider', { slider: number, label: name, value: slider.valueAsNumber, shown, moved });
    }
    send('results', { results });
  }
  sentResults = JSON.stringify(results);
  justMoved.clear();
  if (reading < LATER_WAITS_MS.length) sliderTimer = later(() => sendValues(reading + 1), LATER_WAITS_MS[reading]);
};
for (const type of ['input', 'change', 'click'])
  addEventListener(
    type,
    ({ isTrusted, target }) => {
      if (!isTrusted) return;
      const isSlider = target.matches('input[type=range]');
      if (isSlider && type === 'change') {
        if (!movedSliders.has(target)) movedSliders.set(target, sliderCount++);
        justMoved.add(target);
      } else if (isSlider || !movedSliders.size) return; // the results of a slider alone, and none without one
      clearTimeout(sliderTimer);
      sliderTimer = later(() => sendValues(), SLIDER_WAIT_MS);
    },
    true,
  );

// While it moves, the app's buttons in the corner make way for its value. Not at every step: the app counts messages.
let saidSliding = false;
addEventListener(
  'input',
  (event) => {
    if (saidSliding || !event.isTrusted || !event.target.matches('input[type=range]')) return;
    saidSliding = true;
    later(() => (saidSliding = false), SLIDER_WAIT_MS);
    send('sliding');
  },
  true,
);

// ---------- What only served a removed field goes with it: its label and, on a page without scripts, a wrapper with
// nothing left in it. This is for the looks and no guard. So it runs after the fields are gone, and what may be more
// than a label stays.

const MORE_THAN_WORDS =
  'input, select, textarea, button, output, meter, progress, table, img, svg, canvas, video, a, [id], [contenteditable]';
const LONGEST_NAME = 60;
// "Your loan is 5000", "Plan: Gold", "We need this once."
const VALUE_OR_SENTENCE = /\p{N}|[:：]\s*\S|\p{L}[.!](\s|$)|[。！]/u;
/** Whether a label is no more than the name of its field. One with an id is for a script to find. */
const isOnlyName = (label) => {
  const words = trimText(label.textContent);
  return (
    !label.id && !label.querySelector(MORE_THAN_WORDS) && words.length <= LONGEST_NAME && !VALUE_OR_SENTENCE.test(words)
  );
};
const WRAPPER = ':is(div, p, span, li, section, fieldset):not([id])';
const isEmpty = (element) =>
  !element.shadowRoot && !element.querySelector(':not(br)') && !/\S/.test(element.textContent);
const removeIfEmpty = (element) => {
  if (!nameOf(element) || !matches(element, WRAPPER) || !isEmpty(element)) return;
  const parent = parentOf(element);
  removeElement(element);
  removeIfEmpty(parent);
};
const isGap = (node) => nameOf(node) === 'br' || (node.nodeType === Node.TEXT_NODE && !/\S/.test(node.data));

/**
 * `changes` are the records of a MutationObserver: a removed field no longer knows where it was. Where scripts run an
 * empty wrapper stays: it can be where one puts what it draws.
 */
const removeLabels = (changes, withWrappers = false) => {
  for (const { target, previousSibling, removedNodes } of changes)
    for (const field of removedNodes) {
      if (!removedFields.has(field)) continue;
      const labels = [];
      if (field.id) labels.push(...rootOf(target).querySelectorAll(`label[for="${CSS.escape(field.id)}"]`));
      for (let node = target; node; node = parentOf(node)) if (isLabel(node)) labels.push(node);
      let before = previousSibling;
      while (before && isGap(before)) before = previousOf(before);
      if (before && isLabel(before) && !before.htmlFor) {
        const next = before.nextElementSibling;
        if (!next || !matches(next, 'input, select, textarea')) labels.push(before);
      }
      for (const label of labels) {
        if (label.control || !isOnlyName(label)) continue;
        const parent = parentOf(label);
        removeElement(label);
        if (withWrappers) removeIfEmpty(parent);
      }
      if (withWrappers) removeIfEmpty(target);
    }
};

// ---------- The visual's page

const sentPage = document.getElementById('page');
const hasScripts = scriptsOn && /<script|[\s"'/]on[a-z]+\s*=/i.test(sentPage.textContent);
parsingPage = true;
const page = apply(parseFromString, new DOMParser(), [sentPage.textContent, 'text/html']);
sentPage.remove();
document.currentScript.remove(); // so that document.scripts holds only the visual's own
document.querySelectorAll('meta').forEach((element) => element.remove()); // ours have done their work

const removeBanned = (tree) => {
  if (scriptsOn) tree.querySelectorAll('script[src]').forEach((script) => reportInternet(script.getAttribute('src')));
  tree
    .querySelectorAll(`${BANNED.replaceAll('|', ',')},noscript,script[src],svg script,math script`)
    .forEach((element) => element.remove());
  // The visual's own scripts stay: its code looks for them, for example to read the data in one. They run further below
  // and not in the browser's way, so here each becomes a copy that the browser leaves alone.
  tree.querySelectorAll('script').forEach((script) => setOuterHtml(script, script.outerHTML));
  // What is in a <template> isn't found from outside it, and a script can move it into the page.
  tree.querySelectorAll('template').forEach(({ content }) => content && removeBanned(content));
};
removeBanned(page);
parsingPage = false;
const fieldWatcher = new PageObserver(() => {});
fieldWatcher.observe(page, { childList: true, subtree: true });
page.querySelectorAll(SECRET_FIELDS).forEach(removeField);
removeLabels(fieldWatcher.takeRecords(), !hasScripts);
fieldWatcher.disconnect();
page.querySelectorAll('input,textarea,select,form').forEach((element) => element.setAttribute('autocomplete', 'off'));
// The frame is as tall as the page, so 100vh would mean "as tall as myself": the page would grow for ever or stay flat.
const fixViewportHeights = (css) =>
  css.replace(/(?<![\d.])(\d+(?:\.\d+)?|\.\d+)[sld]?vh\b/gi, (_, size) => `${size * 6}px`);
page.querySelectorAll('style').forEach((style) => {
  style.textContent = fixViewportHeights(style.textContent);
});
page
  .querySelectorAll('[style*="vh"]')
  .forEach((element) => element.setAttribute('style', fixViewportHeights(element.getAttribute('style'))));
if (!scriptsOn)
  // A slider or a button that does nothing shows it. The buttons of our charts come later and work.
  page.querySelectorAll('input[type=range], button:not([popovertarget], [commandfor])').forEach((element) => {
    element.disabled = true;
  });

// The policy blocks onclick="..." and the like, so they become functions that see what the scripts declared.
const scopes = []; // of the scripts that ran: functions that evaluate code inside them
const evaluateInPage = (code) => (scopes.at(-1) || window.eval)(code);
const compileHandler = (code) => {
  let run; // compiled at the first event, as browsers do
  return function (event) {
    try {
      run ??= evaluateInPage(`(function(event){${guardLoops(code)}\n})`);
    } catch (error) {
      run = () => {};
      reportError(error);
    }
    return run.call(this, event);
  };
};
const adoptElement = (element, target = element) => {
  adoptPictures(element);
  for (const { name, value } of [...element.attributes]) {
    if (!/^on[a-z]+$/i.test(name)) continue;
    element.removeAttribute(name);
    if (scriptsOn) target[name.toLowerCase()] = compileHandler(value);
  }
};
for (const element of page.querySelectorAll('*'))
  adoptElement(element, element === page.body || element === page.documentElement ? window : element);

/**
 * For the <x-script> that the visual gets when its code makes a <script>, as a rule to load a library: tells the app
 * which site it wanted, and its code that nothing came. Later, as what it reads here can be the visual's own code.
 */
const failScript = (script) =>
  later(() => {
    const address = script.src ?? script.getAttribute('src');
    if (!address) return;
    if (!/^(data|blob):/i.test(address)) reportInternet(address);
    script.dispatchEvent(new Event('error'));
  });

// A picture that did not load gives way to its text (visual.css), unless the visual handles that itself.
addEventListener(
  'error',
  (event) => {
    const { target: picture } = event;
    if (picture.localName !== 'img') return;
    if (!picture.complete) {
      stopEvent(event); // for the address it came with, see pictures.js. Another picture is on its way
      return;
    }
    picture.setAttribute('data-broken', '');
    if (!picture.alt || picture.onerror || picture.nextElementSibling?.matches('.picture-text')) return;
    const text = document.createElement('span');
    text.className = 'picture-text';
    text.textContent = picture.alt;
    picture.after(text);
  },
  true,
);
document.addEventListener(
  'load',
  ({ target }) => {
    if (target.localName === 'img') target.removeAttribute('data-broken');
  },
  true,
);

for (const [from, to] of [
  [page.documentElement, root],
  [page.body, document.body],
])
  for (const { name, value } of [...from.attributes]) to.setAttribute(name, value);
document.head.append(...page.head.childNodes);
document.body.append(...page.body.childNodes);

disarmLinks();
removeAutofocus();

// What scripts add later gets the same treatment. The guards come first: the rest uses methods the visual can replace.
const observe = saved(PageObserver.prototype.observe);
const treeWatcher = new PageObserver((changes) => {
  cancelLostPress();
  removeSecretFields();
  disarmLinks();
  removeAutofocus();
  for (const { addedNodes } of changes)
    for (const node of addedNodes)
      if (node.nodeType === Node.ELEMENT_NODE)
        for (const element of [node, ...node.querySelectorAll('*')]) {
          adoptElement(element);
          if (nameOf(element) === 'x-script') failScript(element);
        }
  removeLabels(changes);
});
function watchTree(tree) {
  observe(treeWatcher, tree, {
    childList: true,
    subtree: true,
    attributeFilter: ['href', 'type', 'autocomplete', 'autofocus', 'attributeName'],
  });
}
watchTree(root);

try {
  charts = startCharts((count) => send('charts', { count }));
} catch (error) {
  reportError(error); // the tables are still there
}

// ---------- The visual's scripts. They run as one piece, so that a `const` of one is known in the next, as on any
// page.

const scripts = [...document.scripts].filter((script) => scriptsOn && /^$|javascript|^module$/i.test(script.type));
let runningScript = null;
// On the prototype: the browser's own getter gives our script, in which all this runs.
Object.defineProperty(Document.prototype, 'currentScript', { get: () => runningScript, configurable: false });
const write = (...html) => {
  if (runningScript) runningScript.insertAdjacentHTML('beforebegin', html.join(''));
  else document.body.insertAdjacentHTML('beforeend', html.join(''));
};
lock(Document.prototype, 'write', write);
lock(Document.prototype, 'writeln', write);
lock(window, '__enterScript', (index, evaluate) => {
  runningScript = scripts[index];
  scopes.push(evaluate);
});

const parses = (code) => {
  try {
    return !!new Function(code);
  } catch {
    return false;
  }
};
const pieces = []; // { index, code } of each script that parses
scripts.forEach((script, index) => {
  const isModule = script.type === 'module';
  const code = isModule
    ? `(async()=>{${script.textContent}\n})().catch(e=>{setTimeout(()=>{throw e})})` // allows a top-level await
    : script.textContent;
  try {
    new Function(code);
  } catch (error) {
    const imported = isModule && /\bimport\b[^'"]*['"]([^'"]+)['"]/.exec(code);
    if (imported) reportInternet(imported[1]);
    else reportError(error);
    return;
  }
  const guarded = guardLoops(code);
  const enter = `;__enterScript(${index},__code=>eval(__code));\n`; // a short name would hide the visual's own
  pieces.push({ index, code: `${enter}${parses(guarded) ? guarded : code}\n` });
});

let next = 0;
try {
  if (pieces.length) (0, eval)(`${pieces.map((piece) => piece.code).join('')}//# sourceURL=visual.js`);
  next = pieces.length;
} catch (error) {
  // One script failed, or two declare the same name and none ran. The others run by themselves, each inside the scope
  // of the one before.
  if (runningScript) reportError(error);
  next = pieces.findIndex((piece) => scripts[piece.index] === runningScript) + 1;
}
for (const piece of pieces.slice(next)) {
  try {
    evaluateInPage(piece.code);
  } catch (error) {
    reportError(error);
  }
}
runningScript = null;

// ---------- Size, and when the visual is drawn

let sentHeight;
let sentWidth;
const measure = () => {
  const box = root.getBoundingClientRect().height;
  const height = Math.ceil(root.scrollHeight > root.clientHeight ? Math.max(root.scrollHeight, box) : box);
  if (height === sentHeight && innerWidth === sentWidth) return;
  sentHeight = height;
  sentWidth = innerWidth;
  send('size', { height, width: innerWidth });
};
const sizeObserver = new ResizeObserver(measure);
sizeObserver.observe(root);
sizeObserver.observe(document.body);

const isDrawn = () =>
  (reportedField && !hadError) || // the app then says so, also when that was all
  /\S/.test(document.body.innerText) ||
  [...document.body.querySelectorAll('svg,canvas,img,video,button,input,meter,progress')].some(
    (element) => element.getBoundingClientRect().height > 0,
  );
const settle = (loadedAt) => {
  const waited = now() - loadedAt;
  const empty = !isDrawn();
  const isLoading = !fontDone || paintings.size > 0 || [...document.images].some((image) => !image.complete);
  const isSoonDone = isLoading && waited < FONT_WAIT_MS;
  if (isSoonDone || (empty && waited < EMPTY_WAIT_MS)) {
    later(settle, isSoonDone ? 10 : 100, loadedAt);
    return;
  }
  measure();
  send('ready', { empty });
};
let loaded = false;
const pageLoaded = () => {
  if (loaded) return;
  loaded = true;
  send('loaded');
  measure();
  settle(now());
};
addEventListener('load', pageLoaded);
later(pageLoaded, LOAD_WAIT_MS);
