// The start of the frame that shows a file, after guards.js: it waits for the file and the scripts of its viewer,
// opens it, and passes the reader's commands on. The viewers are in office.js and pdf.js.

const box = document.getElementById('file');
const NEED_WAIT_MS = 8000; // how long a file waits for a font or a decoder

function afterPaint(act) {
  requestAnimationFrame(() => requestAnimationFrame(act));
}

// ---------- What a viewer asks the app for, by name: it never learns an address

const asked = new Map();
/** The bytes of a font or a data file, null when there are none. */
const need = (name) =>
  new Promise((resolve) => {
    const waiting = asked.get(name) ?? [];
    asked.set(name, [...waiting, resolve]);
    if (!waiting.length) send('need', { name });
    setTimeout(() => resolve(null), NEED_WAIT_MS);
  });

// ---------- What the app hears

let lastState = '';
const tell = {
  drawn: () => send('drawn'),
  failed: (reason) => send('failed', { reason }),
  state(state) {
    const next = JSON.stringify(state);
    if (next === lastState) return;
    lastState = next;
    send('state', { state });
  },
};

// ---------- Messages from the app, passed on by the outer frame

const paint = ({ scheme, colors }) => {
  document.documentElement.style.colorScheme = scheme;
  document.body.style.background = colors.bg;
  document.body.style.setProperty('--accent', colors.accent);
};
let isOpened = false;
let view = null;
let waitingFor = []; // commands that came before the file was open
const command = (act) => {
  if (view) act(view);
  else waitingFor.push(act);
};
const FROM_APP = {
  async open(options) {
    if (isOpened) return; // one file per frame
    isOpened = true;
    paint(options.theme);
    try {
      view = await (options.kind === 'pdf' ? openPdf : openOffice)(box, options, need, tell);
    } catch {
      tell.failed('damaged');
      return;
    }
    for (const act of waitingFor) act(view);
    waitingFor = [];
  },
  resource({ name, bytes }) {
    // The last one gets the bytes, the others a copy.
    const waiting = asked.get(name) ?? [];
    asked.delete(name);
    waiting.forEach((resolve, index) => resolve(index < waiting.length - 1 ? (bytes?.slice(0) ?? null) : bytes));
  },
  theme({ theme }) {
    paint(theme);
    command((shown) => shown.setTheme(theme));
  },
  zoom: ({ to }) => command((shown) => shown.zoom(to)),
  sheet: ({ id }) => command((shown) => shown.openSheet(id)),
  pixels: receivePixels, // from the outer frame itself
  ping: () => send('pong'),
};
addEventListener('message', ({ source, data }) => {
  if (source === outerFrame && Object.hasOwn(FROM_APP, data?.type)) FROM_APP[data.type](data);
});

// Two keys belong to the app. Escape only when the viewer had no use for it: it closes its search with it too.
addEventListener('keydown', (event) => {
  if (!event.isTrusted) return;
  if (event.key === 'Escape' && !event.defaultPrevented) send('key', { key: 'Escape' });
  if ((event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === 'k') {
    event.preventDefault();
    send('key', { key: 'Search' });
  }
});
// The app counts a press once the frame has the focus. A finger gives it only as it lifts, just before the click.
for (const type of ['pointerdown', 'click'])
  addEventListener(type, (event) => event.isTrusted && send('pressed'), true);

send('started');
