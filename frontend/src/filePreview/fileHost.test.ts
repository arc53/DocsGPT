import { FileHost, type FileEvent } from './fileHost';
import type { FileKind } from './fileMessages';
import { loadResource, loadViewer } from './viewerAssets';

vi.mock('./viewerAssets', () => ({
  loadViewer: vi.fn(),
  loadResource: vi.fn(),
}));

// The browser's part, by hand: happy-dom loads no frames. The frame itself is
// tested in tests/e2e/file-viewer.
const frameWindow = { postMessage: vi.fn(), parent: window };
const theme = {
  scheme: 'light' as const,
  colors: {
    bg: '#eee',
    chrome: '#fff',
    border: '#ccc',
    text: '#000',
    muted: '#666',
    accent: '#75f',
  },
};
const viewer = () => ({
  script: new ArrayBuffer(3),
  worker: new ArrayBuffer(2),
});

let events: FileEvent[];
let host: FileHost;
let box: HTMLElement;

const frame = () => box.querySelector('iframe');
const say = (data: unknown, source: unknown = frameWindow) =>
  window.dispatchEvent(
    Object.assign(new MessageEvent('message', { data }), { source }),
  );
const tell = (type: string, data = {}) => say({ file: 1, type, ...data });
const sent = (type: string) =>
  frameWindow.postMessage.mock.calls.filter(
    ([message]) => message.type === type,
  );
const mount = (kind: FileKind = 'docx') =>
  new FileHost(box, {
    kind,
    name: 'plan.docx',
    bytes: new ArrayBuffer(8),
    title: 'Preview of plan.docx',
    theme,
    fit: 'page',
    onEvent: (event) => events.push(event),
  });
const wait = (ms: number) => vi.advanceTimersByTimeAsync(ms);
const opened = async () => {
  tell('frame');
  await wait(1);
};
const focusFrame = () =>
  vi.spyOn(document, 'activeElement', 'get').mockReturnValue(frame());

beforeEach(() => {
  vi.useFakeTimers();
  vi.advanceTimersByTime(1); // performance.now() is never 0 in a browser
  frameWindow.postMessage.mockClear();
  vi.mocked(loadViewer)
    .mockReset()
    .mockImplementation(async () => viewer());
  vi.mocked(loadResource).mockReset().mockResolvedValue(new ArrayBuffer(4));
  vi.spyOn(HTMLIFrameElement.prototype, 'contentWindow', 'get').mockReturnValue(
    frameWindow as unknown as Window,
  );
  events = [];
  box = document.createElement('div');
  document.body.append(box);
  host = mount();
});
afterEach(async () => {
  host.destroy();
  await wait(12_000); // a frame that said nothing for long holds up the next
  box.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('sandboxes the frame without the rights of the app', () => {
  expect(frame()?.getAttribute('sandbox')).toBe('allow-scripts');
  expect(frame()?.src).toMatch(/\/api\/file-viewer$/);
  expect(frame()?.title).toBe('Preview of plan.docx');
});

it('hands the file over once, with the scripts of its viewer', async () => {
  await opened();
  await opened();
  expect(loadViewer).toHaveBeenCalledExactlyOnceWith('docx');
  expect(sent('open')).toEqual([
    [
      {
        type: 'open',
        kind: 'docx',
        name: 'plan.docx',
        fit: 'page',
        theme,
        ...viewer(),
        bytes: expect.any(ArrayBuffer),
      },
      '*',
      expect.objectContaining({ length: 3 }),
    ],
  ]);
});

it('opens the next file only when Chrome has ended the process of one that hangs', async () => {
  await opened();
  tell('drawn');
  await wait(6_000); // no answer to a ping
  host.destroy();
  host = mount();
  await wait(10_000);
  expect(frame()).toBeNull();
  await wait(2_000);
  expect(frame()).not.toBeNull();
  await opened();
  expect(sent('open')).toHaveLength(2);

  // And never when it was closed before.
  await wait(6_000);
  host.destroy();
  host = mount();
  host.destroy();
  await wait(12_000);
  expect(frame()).toBeNull();
});

it('shows the frame once the file is drawn', async () => {
  await opened();
  expect(frame()?.style.opacity).toBe('0.01');
  tell('drawn');
  tell('drawn');
  expect(frame()?.style.opacity).toBe('');
  expect(events).toEqual([{ type: 'drawn' }]);
});

it('ignores other windows and unknown messages', async () => {
  await opened();
  const other = { parent: null as unknown };
  other.parent = other;
  say({ file: 1, type: 'drawn' }, other);
  say({ type: 'drawn' });
  say(null);
  tell('open', { url: 'https://example.com' });
  tell('toString');
  tell('state', { state: { zoom: 'large' } });
  tell('failed', { reason: 'because' });
  expect(events).toEqual([]);
});

it('passes on what it checked', async () => {
  await opened();
  const zoom = { percent: 80.2, fit: 'page', canFitText: true };
  tell('state', { state: { place: { at: 1, count: 3 }, zoom, more: 'x' } });
  expect(events).toEqual([
    {
      type: 'state',
      state: {
        place: { at: 1, count: 3 },
        sheets: null,
        zoom: { percent: 80, fit: 'page', canFitText: true },
      },
    },
  ]);
});

it.each(['password', 'damaged', 'crashed', 'slow'] as const)(
  'removes the frame of a file that is %s',
  async (reason) => {
    await opened();
    tell('failed', { reason });
    expect(events).toEqual([{ type: 'failed', reason }]);
    expect(frame()).toBeNull();
  },
);

describe('time', () => {
  it('gives up on a frame that never says it is there', async () => {
    await wait(19_000);
    expect(frame()).not.toBeNull();
    await wait(2000);
    expect(events).toEqual([{ type: 'failed', reason: 'slow' }]);
    expect(frame()).toBeNull();
  });

  it('counts 20 seconds from handing over the file, not from a slow download', async () => {
    let arrive: (bytes: ReturnType<typeof viewer>) => void = () => {};
    host.destroy();
    vi.mocked(loadViewer).mockReturnValue(
      new Promise((resolve) => (arrive = resolve)),
    );
    host = mount();
    await opened();
    await wait(60_000);
    expect(events).toEqual([]);
    arrive(viewer());
    await wait(19_000);
    expect(events).toEqual([]);
    await wait(2000);
    expect(events).toEqual([{ type: 'failed', reason: 'slow' }]);
  });

  it('offers another try when the viewer could not be loaded', async () => {
    host.destroy();
    vi.mocked(loadViewer).mockRejectedValue(new TypeError());
    host = mount();
    await opened();
    expect(events).toEqual([{ type: 'failed', reason: 'slow' }]);
  });

  it('does not count while nobody looks: a hidden tab draws nothing', async () => {
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
    await opened();
    await wait(60_000);
    expect(events).toEqual([]);
    hidden.mockReturnValue(false);
    tell('drawn');
    await wait(5000);
    expect(events).toEqual([{ type: 'drawn' }]);
  });

  it('removes a frame that stops answering', async () => {
    await opened();
    tell('drawn');
    for (let i = 0; i < 20; i++) {
      tell('pong');
      await wait(1000);
    }
    expect(sent('ping').length).toBeGreaterThan(15);
    expect(events).toEqual([{ type: 'drawn' }]);
    await wait(11_000);
    expect(events.at(-1)).toEqual({ type: 'failed', reason: 'crashed' });
    expect(frame()).toBeNull();
  });
});

it('removes a frame that sends too many messages', async () => {
  await opened();
  const inside = { parent: frameWindow }; // also from the frame in the frame
  for (let i = 0; i < 200; i++) say({}, inside);
  expect(frame()).toBeNull();
  expect(events.at(-1)).toEqual({ type: 'failed', reason: 'crashed' });
});

describe('fonts and data files', () => {
  it('answers with the file, or with null', async () => {
    await opened();
    tell('need', { name: 'font/Carlito-Bold' });
    vi.mocked(loadResource).mockResolvedValue(null);
    tell('need', { name: 'pdf/cmaps/None.bcmap' });
    await wait(1);
    expect(sent('resource').map(([message]) => message)).toEqual([
      {
        type: 'resource',
        name: 'font/Carlito-Bold',
        bytes: expect.any(ArrayBuffer),
      },
      { type: 'resource', name: 'pdf/cmaps/None.bcmap', bytes: null },
    ]);
  });

  it('loads nothing by another name', async () => {
    await opened();
    tell('need', { name: '../../api/user' });
    tell('need', { name: 'https://example.com' });
    await wait(1);
    expect(loadResource).not.toHaveBeenCalled();
  });

  it('stops answering a frame that asks without end', async () => {
    await opened();
    for (let i = 0; i < 500; i++) {
      tell('need', { name: `pdf/cmaps/${i}` });
      if (i % 100 === 99) await wait(1100);
    }
    expect(loadResource).toHaveBeenCalledTimes(300);
  });
});

describe('links and keys', () => {
  it('believes them only while the frame has the focus', async () => {
    await opened();
    tell('key', { key: 'Search' });
    tell('link', { url: 'https://example.com' });
    tell('pressed');
    await wait(100);
    expect(events).toEqual([]);
    focusFrame();
    tell('key', { key: 'Search' });
    tell('key', { key: 'F5' });
    tell('link', { url: 'https://example.com' });
    tell('link', { url: 'javascript:alert(1)' });
    tell('pressed');
    expect(events).toEqual([
      { type: 'key', key: 'Search' },
      { type: 'link', url: 'https://example.com/' },
      { type: 'pressed' },
    ]);
  });

  it('waits a moment for the focus, which comes after the press', async () => {
    await opened();
    tell('link', { url: 'https://example.com' });
    focusFrame();
    await wait(100);
    expect(events).toEqual([{ type: 'link', url: 'https://example.com/' }]);
  });

  it.each([
    'aria-hidden',
    'hidden frame',
    'inert',
    'pointer events',
    'another visual',
  ])(
    'ignores interactions while the file is behind %s, even during a focus change',
    async (cover) => {
      await opened();
      const original = frame()!;
      const link = () => tell('link', { url: 'https://example.com' });
      link(); // still waiting for focus when a dialog opens
      const dialog = document.createElement('dialog');
      if (cover === 'another visual') {
        dialog.setAttribute('open', '');
        document.body.append(dialog);
      } else if (cover === 'pointer events') box.style.pointerEvents = 'none';
      else if (cover === 'hidden frame')
        original.setAttribute('aria-hidden', 'true');
      else box.setAttribute(cover, 'true');
      focusFrame();
      tell('key', { key: 'Search' });
      tell('key', { key: 'Escape' });
      tell('pressed');
      await wait(100);
      link(); // the dialog closes before the next focus check
      dialog.remove();
      box.style.pointerEvents = '';
      original.removeAttribute('aria-hidden');
      box.removeAttribute('inert');
      box.removeAttribute('aria-hidden');
      await wait(100);
      expect(events).toEqual([]);
      expect(frame()).toBe(original);
      link();
      expect(events).toEqual([{ type: 'link', url: 'https://example.com/' }]);
    },
  );

  it('lets a reader follow links and search again without reopening the file', async () => {
    await opened();
    const original = frame();
    focusFrame();
    const link = () => tell('link', { url: 'https://example.com' });
    const search = () => tell('key', { key: 'Search' });
    link();
    await wait(1000);
    for (let i = 0; i < 4; i++) search();
    link();
    search();
    expect(events).toHaveLength(5);
    tell('key', { key: 'Escape' });
    expect(events.at(-1)).toEqual({ type: 'key', key: 'Escape' });
    await wait(9000);
    tell('pong');
    expect(events).toHaveLength(6); // nothing opens by itself
    link();
    search();
    expect(events.at(-1)).toEqual({
      type: 'link',
      url: 'https://example.com/',
    });
    await wait(1000);
    search();
    expect(events.at(-1)).toEqual({ type: 'key', key: 'Search' });
    expect(frame()).toBe(original);
  });

  it('believes no link when the browser saw no press', async () => {
    await opened();
    focusFrame();
    vi.stubGlobal('navigator', { userActivation: { isActive: false } });
    tell('link', { url: 'https://example.com' });
    expect(events).toEqual([]);
  });
});

it('passes the reader on: size, sheet and theme', async () => {
  host.zoom('in'); // nothing is open yet
  await opened();
  frameWindow.postMessage.mockClear();
  host.zoom('text');
  host.openSheet('s2');
  const dark = { ...theme, scheme: 'dark' as const };
  host.setTheme(dark);
  expect(
    frameWindow.postMessage.mock.calls.map(([message]) => message),
  ).toEqual([
    { type: 'zoom', to: 'text' },
    { type: 'sheet', id: 's2' },
    { type: 'theme', theme: dark },
  ]);
  expect(frame()?.style.colorScheme).toBe('dark');
});

it('opens in the theme that is on by then', async () => {
  const dark = { ...theme, scheme: 'dark' as const };
  host.setTheme(dark);
  await opened();
  expect(sent('open')[0][0].theme).toEqual(dark);
});

describe('keyboard', () => {
  let field: HTMLTextAreaElement;
  beforeEach(async () => {
    field = document.body.appendChild(document.createElement('textarea'));
    await opened();
  });
  afterEach(() => {
    field.remove();
    Reflect.deleteProperty(navigator, 'userActivation');
  });

  // Browser input, as distinct from the app's own events for closing menus.
  const point = (
    type: string,
    pointerType: string,
    target: EventTarget = window,
  ) =>
    target.dispatchEvent(
      Object.assign(new PointerEvent(type, { pointerType }), {
        isTrusted: true,
      }),
    );
  const press = (key: string) =>
    window.dispatchEvent(
      Object.assign(new KeyboardEvent('keydown', { key }), { isTrusted: true }),
    );
  const type = () => {
    press('a');
    field.dispatchEvent(new Event('input', { bubbles: true }));
  };
  /** What the browser says: something was pressed lately, here or in a frame. */
  const browserSays = (isActive: boolean) =>
    Object.defineProperty(navigator, 'userActivation', {
      value: { isActive },
      configurable: true,
    });
  const pointerIsOnFile = () =>
    vi.spyOn(frame()!, 'matches').mockReturnValue(true);
  /** The frame has the keyboard now, whoever did that. Tells if the field got it back. */
  const goesToFile = async () => {
    field.focus();
    field.blur(); // the simulated browser doesn't do it by itself
    const focused = focusFrame();
    window.dispatchEvent(new Event('blur'));
    await wait(100);
    focused.mockRestore();
    return document.activeElement === field;
  };

  it('gives it back to somebody who typed a moment ago', async () => {
    browserSays(true);
    type();
    expect(await goesToFile()).toBe(true);
    for (const pointer of ['touch', 'mouse']) {
      point('pointermove', pointer);
      pointerIsOnFile();
      await wait(1);
      type();
      expect(await goesToFile()).toBe(true);
    }
  });

  it.each([
    ['touch', 'pointerover'],
    ['pen', 'pointerover'],
    ['touch', 'pointerdown'],
  ])(
    'lets a %s enter the file immediately after typing on %s',
    async (pointer, event) => {
      browserSays(true);
      type();
      point(event, pointer, frame()!);
      expect(await goesToFile()).toBe(false);
      type();
      expect(await goesToFile()).toBe(true);
    },
  );

  it('accepts a tap when the browser starts hovering the file only after typing', async () => {
    browserSays(true);
    point('pointerdown', 'touch');
    type();
    pointerIsOnFile();
    expect(await goesToFile()).toBe(false);
  });

  it('keeps the field when an app event follows typing', async () => {
    browserSays(true);
    type();
    window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab' }));
    frame()!.dispatchEvent(
      new PointerEvent('pointerover', { pointerType: 'touch' }),
    );
    expect(await goesToFile()).toBe(true);
  });

  it('keeps the field when a touch passed the file before typing', async () => {
    browserSays(true);
    point('pointerover', 'touch', frame()!);
    type();
    expect(await goesToFile()).toBe(true);
  });

  it('gives it back when nothing was pressed', async () => {
    browserSays(false);
    for (const pointer of ['touch', 'mouse']) {
      point('pointerdown', pointer);
      pointerIsOnFile();
      expect(await goesToFile()).toBe(true);
    }
  });

  it('gives it back when the mouse is somewhere else', async () => {
    point('pointermove', 'mouse');
    expect(await goesToFile()).toBe(true);
    browserSays(true); // it was the press of a key in the app
    press('a');
    expect(await goesToFile()).toBe(true);
  });

  it('leaves it to a reader who may have gone to the file', async () => {
    type();
    press('Tab');
    expect(await goesToFile()).toBe(false);
    type();
    await wait(1100);
    expect(await goesToFile()).toBe(false); // a screen reader
    point('pointerdown', 'touch');
    expect(await goesToFile()).toBe(false);
    type();
    point('pointermove', 'mouse');
    pointerIsOnFile();
    expect(await goesToFile()).toBe(false);
  });

  it('believes the browser that something was pressed in the file', async () => {
    point('pointerdown', 'mouse');
    browserSays(true);
    await wait(5100);
    expect(await goesToFile()).toBe(false);
  });

  it('gives it back a few times only', async () => {
    for (let i = 0; i < 4; i++) {
      type();
      expect(await goesToFile()).toBe(true);
    }
    expect(events).toEqual([{ type: 'failed', reason: 'crashed' }]);
  });

  it('gives it back to a window in front, whatever had it there', async () => {
    browserSays(true);
    const button = document.body.appendChild(document.createElement('button'));
    /** The viewer takes it from the button. Tells if the button got it back. */
    const isTaken = async () => {
      button.focus();
      button.blur();
      const focused = focusFrame();
      window.dispatchEvent(new Event('blur'));
      await wait(100);
      focused.mockRestore();
      return document.activeElement === button;
    };
    press('Tab');
    await wait(200);
    expect(await isTaken()).toBe(false); // the reader may have gone to the file
    box.setAttribute('aria-hidden', 'true'); // what a window does to all behind it
    for (let i = 0; i < 4; i++) expect(await isTaken()).toBe(true);
    expect(events).toEqual([{ type: 'failed', reason: 'crashed' }]);
    button.remove();
  });

  it('gives it back when the viewer is removed right then', async () => {
    type();
    field.focus();
    field.blur();
    window.dispatchEvent(new Event('blur'));
    host.destroy();
    await wait(100);
    expect(document.activeElement).toBe(field);
  });
});

it('lets a file dragged over the window pass', async () => {
  await opened();
  const drag = (type: string, types: string[]) =>
    window.dispatchEvent(
      Object.assign(new Event(type), {
        dataTransfer: { types },
        relatedTarget: null,
      }),
    );
  drag('dragenter', ['text/plain']);
  expect(frame()?.style.pointerEvents).toBe('');
  drag('dragenter', ['Files']);
  expect(frame()?.style.pointerEvents).toBe('none');
  drag('dragleave', ['Files']);
  expect(frame()?.style.pointerEvents).toBe('');
});

describe('destroy', () => {
  it('leaves nothing behind', async () => {
    const added = vi.spyOn(window, 'addEventListener');
    const other = mount();
    const listeners = added.mock.calls.length;
    expect(listeners).toBeGreaterThan(3);
    const removed = added.mock.calls.every(
      ([, , options]) => (options as AddEventListenerOptions).signal,
    );
    expect(removed).toBe(true);
    host.destroy();
    other.destroy();
    other.destroy();
    expect(box.childElementCount).toBe(0);
    expect(vi.getTimerCount()).toBe(0);
    tell('drawn');
    expect(events).toEqual([]);
  });

  it('drops the file when the viewer arrives too late', async () => {
    tell('frame');
    host.destroy();
    await wait(30_000);
    expect(sent('open')).toEqual([]);
    expect(events).toEqual([]);
  });
});
