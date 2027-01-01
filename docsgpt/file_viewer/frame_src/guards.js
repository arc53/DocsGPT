// The first script in the frame that shows a file. It runs before any code of a viewer and leaves it only what it needs.
// When you change it, use only what is saved here, and never call a method through an object.

const { apply, getPrototypeOf } = Reflect;
/** `method` as a function that takes its object first. */
const saved =
  (method) =>
  (self, ...args) =>
    apply(method, self, args);
const savedGetter = (prototype, name) => saved(Object.getOwnPropertyDescriptor(prototype, name).get);
/** Gives an object a value that stays. */
const lock = (object, name, value) => {
  Reflect.deleteProperty(object, name);
  Reflect.defineProperty(object, name, { value, writable: false, configurable: false });
};
const toText = String;
const execute = saved(RegExp.prototype.exec);
const preventDefault = saved(Event.prototype.preventDefault);
const stopEvent = saved(Event.prototype.stopImmediatePropagation);

// ---------- Messages to the app, which checks what is in them

const outerFrame = window.parent;
const post = saved(outerFrame.postMessage);
const send = (type, data) => post(outerFrame, { file: 1, type, ...data }, '*');

// ---------- Interfaces no viewer needs

for (const name of Object.getOwnPropertyNames(window)) {
  if (/^(webkit|moz)?(RTC|WebTransport|MediaMetadata|DOMParser|XSLT)/.test(name)) lock(window, name, undefined);
}

// ---------- Elements: a viewer makes them with createElement, and only those it needs

const BANNED_NAME =
  /^(?:.*:)?(?:script|link|meta|base|iframe|frame|frameset|fencedframe|portal|object|embed|applet|dialog)$/is;
const LINK_NAME = /^(?:.*:)?(?:a|area)$/is;
const LINK_TAG = 'file-link'; // what a viewer gets instead of an <a>; links.js follows it
const SVG = 'http://www.w3.org/2000/svg';
const MATHML = 'http://www.w3.org/1998/Math/MathML';
const createElement = saved(Document.prototype.createElement);
const createElementNS = saved(Document.prototype.createElementNS);
const allowedName = (value, inSvg = false) => {
  const name = toText(value); // read once
  if (execute(LINK_NAME, name)) return inSvg ? 'g' : LINK_TAG;
  return execute(BANNED_NAME, name) ? 'x-blocked' : name;
};
const setAttribute = saved(Element.prototype.setAttribute);
lock(Document.prototype, 'createElement', function (name) {
  const allowed = allowedName(name);
  const element = createElement(this, allowed);
  if (allowed !== LINK_TAG) return element;
  setAttribute(element, 'role', 'link');
  setAttribute(element, 'tabindex', '0');
  return element;
});
lock(Document.prototype, 'createElementNS', function (namespace, name) {
  const space = namespace === null ? null : toText(namespace);
  return createElementNS(this, space, allowedName(name, space === SVG));
});
lock(CustomElementRegistry.prototype, 'define', () => {});

// No text becomes HTML.
const noHtml = () => {
  throw new TypeError('No HTML here');
};
for (const object of [Element.prototype, ShadowRoot.prototype, Range.prototype, Document, Document.prototype]) {
  for (const name of Object.getOwnPropertyNames(object)) {
    if (!/HTML|ContextualFragment/.test(name) || name === 'getHTML') continue;
    const { get } = Object.getOwnPropertyDescriptor(object, name);
    if (get) Object.defineProperty(object, name, { get, set: noHtml, configurable: false });
    else lock(object, name, noHtml);
  }
}
for (const name of ['open', 'close', 'write', 'writeln']) lock(Document.prototype, name, () => {});
for (const name of ['createDocument', 'createHTMLDocument']) lock(DOMImplementation.prototype, name, undefined);

// Attributes no viewer needs.
const namespaceOf = savedGetter(Element.prototype, 'namespaceURI');
const nameOfAttribute = savedGetter(Attr.prototype, 'name');
const ADDRESS_NAME = /^(?:.*:)?href$/is;
const isBanned = (element, name) =>
  !!execute(/^popover$/i, name) || (!!execute(ADDRESS_NAME, name) && namespaceOf(element) === MATHML);
const elementOf = new WeakMap(); // of each list of attributes, for the last two methods below
const attributesOf = savedGetter(Element.prototype, 'attributes');
const remember = saved(WeakMap.prototype.set);
const recall = saved(WeakMap.prototype.get);
Object.defineProperty(Element.prototype, 'attributes', {
  get() {
    const attributes = attributesOf(this);
    remember(elementOf, attributes, this);
    return attributes;
  },
  configurable: false,
});
lock(Element.prototype, 'setAttribute', function (name, value) {
  const attribute = toText(name);
  if (!isBanned(this, attribute)) setAttribute(this, attribute, value);
});
const setAttributeNS = saved(Element.prototype.setAttributeNS);
lock(Element.prototype, 'setAttributeNS', function (namespace, name, value) {
  const attribute = toText(name);
  if (!isBanned(this, attribute)) setAttributeNS(this, namespace, attribute, value);
});
const toggleAttribute = saved(Element.prototype.toggleAttribute);
lock(Element.prototype, 'toggleAttribute', function (name, ...force) {
  const attribute = toText(name);
  return !isBanned(this, attribute) && toggleAttribute(this, attribute, ...force);
});
for (const [prototype, name] of [
  [Element.prototype, 'setAttributeNode'],
  [Element.prototype, 'setAttributeNodeNS'],
  [NamedNodeMap.prototype, 'setNamedItem'],
  [NamedNodeMap.prototype, 'setNamedItemNS'],
]) {
  const method = saved(prototype[name]);
  const isList = prototype === NamedNodeMap.prototype;
  lock(prototype, name, function (attribute) {
    const element = isList ? recall(elementOf, this) : this;
    return isBanned(element, nameOfAttribute(attribute)) ? null : method(this, attribute);
  });
}

lock(HTMLElement.prototype, 'popover', null);

// ---------- Addresses: for pictures made of pixels. What the viewers make as SVG is painted in pictures.js.

const createAddress = URL.createObjectURL.bind(URL);
const typeOf = savedGetter(Blob.prototype, 'type');
const PIXELS = /^image\/(?:png|jpeg|gif|bmp|webp|tiff|x-icon)$/;
const pictureAddress = (object) => {
  const type = typeOf(object);
  if (execute(PIXELS, type)) return createAddress(object);
  if (type === 'image/svg+xml') return nameSvg(object);
  throw new TypeError('No address for this');
};
lock(URL, 'createObjectURL', pictureAddress);

// ---------- Scripts: only the files the app handed over

const ownScripts = Object.create(null);
window.trustedTypes?.createPolicy('default', {
  createScriptURL: (url) => (ownScripts[url] === true ? url : null),
});
const PageBlob = Blob;
const scriptAddress = (...parts) => {
  const address = createAddress(new PageBlob(parts, { type: 'text/javascript' }));
  ownScripts[address] = true;
  return address;
};
/** Runs a script the app handed over. */
const runScript = (bytes) =>
  new Promise((resolve, reject) => {
    const script = createElement(document, 'script');
    script.onload = resolve;
    script.onerror = () => reject(new Error('The viewer did not start'));
    script.src = scriptAddress(bytes);
    document.head.append(script);
  });

const PageWorker = Worker;
/** Makes workers from a script the app handed over. Call it before the viewer runs. */
const workersFrom = (bytes) => {
  const address = scriptAddress(__WORKER_GUARDS__, bytes);
  return () => new PageWorker(address);
};
// A viewer gets the workers it needs from workersFrom. PDF.js asks `instanceof Worker`.
const NoWorker = function () {
  throw new TypeError('No other workers');
};
NoWorker.prototype = PageWorker.prototype;
lock(PageWorker.prototype, 'constructor', NoWorker);
lock(window, 'Worker', NoWorker);
lock(window, 'SharedWorker', undefined);

// ---------- The keyboard and the place in the page: the reader's
//
// office-engine takes the focus when a file opens, away from someone who types in the chat.

const hasFocus = saved(Document.prototype.hasFocus);
const phaseOf = savedGetter(Event.prototype, 'eventPhase');
let press = null; // the reader's last press or key
for (const type of ['pointerdown', 'mousedown', 'keydown'])
  addEventListener(
    type,
    (event) => {
      if (event.isTrusted) press = event;
    },
    true,
  );
/** Whether the reader is in the file. In the press that brings them here the frame has no focus yet. */
const readerIsHere = () => hasFocus(document) || (press !== null && press.isTrusted && phaseOf(press) > 0);
const onlyForReader = (prototype, name) => {
  const method = prototype[name];
  lock(prototype, name, function (...args) {
    return readerIsHere() ? apply(method, this, args) : undefined;
  });
};
onlyForReader(window, 'focus');
// Each of these moves the focus or the page around the frame.
const MOVES =
  /^(?:focus|select|setSelectionRange|click|reportValidity|requestSubmit|scrollIntoView|scrollIntoViewIfNeeded|modify)$/;
const clickOn = saved(HTMLElement.prototype.click);
for (const { value } of Object.values(Object.getOwnPropertyDescriptors(window)))
  if (typeof value === 'function' && value.prototype)
    for (const name of Object.getOwnPropertyNames(value.prototype))
      if (MOVES.test(name)) onlyForReader(value.prototype, name);
const dispatch = saved(EventTarget.prototype.dispatchEvent);
const nameOfEvent = savedGetter(Event.prototype, 'type');
lock(EventTarget.prototype, 'dispatchEvent', function (event) {
  return nameOfEvent(event) === 'click' && !readerIsHere() ? true : dispatch(this ?? window, event);
});
lock(window, 'find', () => false);

// The frame shares its history with the app, and only the app moves in it.
for (const name of ['back', 'forward', 'go', 'pushState', 'replaceState']) lock(History.prototype, name, () => {});
// No viewer needs a #part either.
addEventListener('hashchange', () => send('failed', { reason: 'crashed' }), true);

// ---------- The clipboard: only what the reader copies

// Only the reader's own keys and menus start a copy.
const execCommand = saved(Document.prototype.execCommand);
for (const name of ['execCommand', 'queryCommandSupported']) lock(Document.prototype, name, () => false);

const selectionOf = saved(window.getSelection);
const textOf = saved(Selection.prototype.toString);
const isEmpty = savedGetter(Selection.prototype, 'isCollapsed');
const focusOf = savedGetter(Document.prototype, 'activeElement');
const dataOf = savedGetter(ClipboardEvent.prototype, 'clipboardData');
const setData = saved(DataTransfer.prototype.setData);
const getData = saved(DataTransfer.prototype.getData);
const PageClipboardEvent = ClipboardEvent;
const PageDataTransfer = DataTransfer;
const PLAIN = 'text/plain';
/**
 * The marked text without what nobody sees: PDF.js shows a letter it can't name as \0, and office-engine puts a space of
 * no width into an empty line.
 */
const markedText = (selection) => {
  const marked = textOf(selection);
  let text = '';
  for (let at = 0; at < marked.length; at += 1) {
    const isEmptyLine =
      marked[at] === '\u200b' && (marked[at - 1] ?? '\n') === '\n' && (marked[at + 1] ?? '\n') === '\n';
    if (marked[at] !== '\0' && !isEmptyLine) text += marked[at];
  }
  return text;
};
/** The cells the reader has marked in a sheet: only the viewer knows them, so it gets a copy event of its own to say. */
const textOfCells = () => {
  const options = { bubbles: true, cancelable: true, composed: true, clipboardData: new PageDataTransfer() };
  const asked = new PageClipboardEvent('copy', options);
  dispatch(focusOf(document) ?? document, asked);
  return getData(dataOf(asked), PLAIN); // Firefox gives the event a clipboard of its own
};
/**
 * office-engine has only the part of a large sheet at hand that is shown. It asks its worker for more, and then wants to
 * write to the clipboard by itself. It may, once, right after the reader's copy and while the reader is still here.
 */
const LATE_MS = 4000;
const clock = performance.now.bind(performance);
let mayBeLateUntil = 0;
let lateText = '';
const RealError = DOMException;
const writeText = async (text) => {
  const isAllowed = clock() < mayBeLateUntil && hasFocus(document);
  mayBeLateUntil = 0;
  lateText = isAllowed ? toText(text) : '';
  const isDone = lateText !== '' && execCommand(document, 'copy');
  lateText = '';
  if (!isDone) throw new RealError('Not allowed', 'NotAllowedError');
};
lock(Navigator.prototype, 'clipboard', Object.freeze({ writeText }));
// A viewer gets no clipboard event of the reader's.
const eventNow = savedGetter(window, 'event');
Object.defineProperty(window, 'event', {
  get() {
    const event = eventNow(window);
    return event?.isTrusted && execute(/^(?:copy|cut|paste)$/, nameOfEvent(event)) ? undefined : event;
  },
  configurable: false,
});
addEventListener(
  'copy',
  (event) => {
    if (!event.isTrusted) return;
    stopEvent(event);
    const selection = selectionOf(window);
    const text = lateText || markedText(selection) || textOfCells();
    if (!lateText) mayBeLateUntil = text ? 0 : clock() + LATE_MS;
    if (text) setData(dataOf(event), PLAIN, text);
    // Without a text the browser may still copy from a field, which is plain text too, but nothing else.
    if (text || !isEmpty(selection)) preventDefault(event);
  },
  true,
);
// Nothing is cut, pasted, dragged or dropped here.
for (const type of ['cut', 'paste', 'dragstart', 'dragenter', 'dragover', 'drop'])
  addEventListener(
    type,
    (event) => {
      preventDefault(event);
      stopEvent(event);
    },
    true,
  );
