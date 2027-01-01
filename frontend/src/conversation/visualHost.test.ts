import { Visual, type VisualEvent } from './visualHost';

// The browser's part, by hand: happy-dom loads no frames. The frame itself is
// tested in tests/e2e/visuals.
const frameWindow = { postMessage: vi.fn(), parent: window };
const theme = { scheme: 'light' as const, vars: { '--background': '#fff' } };

let events: VisualEvent[];
let visual: Visual;
let box: HTMLElement;

const frame = () => box.querySelector('iframe');
const say = (data: unknown, source: unknown = frameWindow) =>
  window.dispatchEvent(
    Object.assign(new MessageEvent('message', { data }), { source }),
  );
const tell = (type: string, data = {}) => say({ visual: 1, type, ...data });
const mount = (id = 'v') =>
  new Visual(box, {
    id,
    html: '<p>Hi</p>',
    title: 'Fees',
    theme,
    scripts: true,
    onEvent: (event) => events.push(event),
  });
const started = async () => {
  tell('frame');
  await vi.advanceTimersByTimeAsync(1);
};

beforeEach(() => {
  vi.useFakeTimers();
  vi.advanceTimersByTime(1); // performance.now() is never 0 in a browser
  localStorage.clear();
  frameWindow.postMessage.mockClear();
  vi.stubGlobal(
    'IntersectionObserver',
    class {
      constructor(
        private seen: (entries: { isIntersecting: boolean }[]) => void,
      ) {}
      observe() {
        this.seen([{ isIntersecting: true }]);
      }
      disconnect() {}
    },
  );
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => new Response(new ArrayBuffer(8))),
  );
  vi.spyOn(HTMLIFrameElement.prototype, 'contentWindow', 'get').mockReturnValue(
    frameWindow as unknown as Window,
  );
  events = [];
  box = document.createElement('div');
  document.body.append(box);
  visual = mount();
});
afterEach(() => {
  visual.destroy();
  box.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it('sandboxes the frame without the rights of the app', () => {
  expect(frame()?.getAttribute('sandbox')).toBe('allow-scripts allow-forms');
  expect(frame()?.src).toMatch(/\/api\/visual$/);
  expect(frame()?.title).toBe('Fees');
});

it('sends the visual once, when the frame asks for it', async () => {
  await started();
  await started();
  const starts = frameWindow.postMessage.mock.calls
    .map(([message]) => message)
    .filter((message) => message.type === 'start');
  expect(starts).toEqual([
    {
      type: 'start',
      html: '<p>Hi</p>',
      theme,
      lang: document.documentElement.lang,
      font: expect.any(ArrayBuffer),
    },
  ]);
});

it('starts without the font when its file breaks off', async () => {
  vi.resetModules(); // the font is loaded once
  const fresh = await import('./visualHost');
  const response = new Response();
  response.arrayBuffer = () => Promise.reject(new TypeError());
  vi.mocked(fetch).mockResolvedValue(response);
  await expect(fresh.loadFont()).resolves.toBeNull();
});

it('shows the frame with its height once it is ready', async () => {
  await started();
  tell('size', { height: 321 });
  expect(frame()?.style.visibility).toBe('hidden');
  tell('ready', { empty: false });
  expect(frame()?.style).toMatchObject({
    visibility: 'visible',
    height: '321px',
  });
  expect(events).toEqual([{ type: 'loading' }, { type: 'ready' }]);
});

it('ignores other windows and unknown messages', async () => {
  await started();
  const other = { parent: null as unknown };
  other.parent = other;
  say({ visual: 1, type: 'ready' }, other);
  say({ type: 'ready' });
  say(null);
  tell('open', { url: 'https://example.com' });
  tell('toString');
  expect(events).toEqual([{ type: 'loading' }]);
});

it('cleans what it passes on', async () => {
  await started();
  tell('error', { message: 'see https://evil.example\u202E' });
  tell('blocked', { what: 'internet', host: 'a b' });
  tell('blocked', { what: 'field', host: 'x' });
  tell('charts', { count: 1e9 });
  expect(events.slice(1)).toEqual([
    { type: 'error', message: 'see (address)' },
    { type: 'blocked', host: '' },
    { type: 'field' },
    { type: 'charts', count: 100 },
  ]);
});

it('believes in a pressed key only while the frame has the focus', async () => {
  await started();
  tell('key', { key: 'Search' });
  expect(events).toHaveLength(1);
  vi.spyOn(document, 'activeElement', 'get').mockReturnValue(frame());
  tell('key', { key: 'Search' });
  tell('key', { key: 'anything' });
  expect(events.slice(1)).toEqual([
    { type: 'key', key: 'Search' },
    { type: 'key', key: 'Escape' },
  ]);
});

it('lets a reader keep searching from the same visual', async () => {
  await started();
  const original = frame();
  vi.spyOn(document, 'activeElement', 'get').mockReturnValue(frame());
  for (let i = 0; i < 5; i++) {
    tell('key', { key: 'Search' });
    await vi.advanceTimersByTimeAsync(3500);
    tell('pong');
  }
  expect(events.filter(({ type }) => type === 'key')).toHaveLength(5);
  expect(frame()).toBe(original);
});

it('pauses a burst of searches without delaying Escape or queuing another search', async () => {
  await started();
  const original = frame();
  vi.spyOn(document, 'activeElement', 'get').mockReturnValue(original);
  const search = () => tell('key', { key: 'Search' });
  for (let i = 0; i < 4; i++) search();
  await vi.advanceTimersByTimeAsync(2500);
  search();
  tell('key', { key: 'Escape' });
  await vi.advanceTimersByTimeAsync(500);
  expect(events.filter(({ type }) => type === 'key')).toHaveLength(4);
  expect(events.at(-1)).toEqual({ type: 'key', key: 'Escape' });
  search();
  expect(events.at(-1)).toEqual({ type: 'key', key: 'Search' });
  expect(frame()).toBe(original);
});

it('removes a visual that takes the keyboard again and again', async () => {
  await started();
  const focused = vi.spyOn(document, 'activeElement', 'get');
  const lose = async (to: Element | null) => {
    focused.mockReturnValue(to);
    window.dispatchEvent(new Event('blur'));
    await vi.advanceTimersByTimeAsync(1);
  };
  for (let i = 0; i < 9; i++) await lose(document.body); // another window
  for (let i = 0; i < 6; i++) {
    await lose(frame());
    await vi.advanceTimersByTimeAsync(3500); // now and then: the reader
    tell('pong');
  }
  expect(frame()).not.toBeNull();
  for (let i = 0; i < 3; i++) await lose(frame());
  expect(frame()).toBeNull();
  expect(events.at(-1)).toEqual({ type: 'stopped', reason: 'loop' });
});

it('removes a visual that sends too many messages', async () => {
  await started();
  const inside = { parent: frameWindow }; // also from a frame in the frame
  for (let i = 0; i < 200; i++) say({}, inside);
  expect(frame()).toBeNull();
  expect(events.at(-1)).toEqual({ type: 'stopped', reason: 'flood' });
});

it('removes a visual that stops answering', async () => {
  await started();
  for (let i = 0; i < 6; i++) {
    tell('pong');
    await vi.advanceTimersByTimeAsync(1000);
  }
  expect(frame()).not.toBeNull();
  await vi.advanceTimersByTimeAsync(5000);
  expect(frame()).toBeNull();
  expect(events.at(-1)).toEqual({ type: 'stopped', reason: 'silent' });
});

it('gives up on a frame that does not load, and on an empty one', async () => {
  await vi.advanceTimersByTimeAsync(8000);
  expect(events.at(-1)).toEqual({ type: 'failed', reason: 'load' });
  void visual.reload();
  await started();
  tell('ready', { empty: true });
  expect(events.at(-1)).toEqual({ type: 'failed', reason: 'empty' });
  expect(frame()).toBeNull();
});

it('replaces a frame that does not load after "Show again"', async () => {
  void visual.reload();
  const first = frame();
  await vi.advanceTimersByTimeAsync(1600);
  expect(frame()).not.toBe(first);
  await started();
  const second = frame();
  await vi.advanceTimersByTimeAsync(3000);
  expect(frame()).toBe(second);
});

it('does not start again once destroyed', async () => {
  void visual.reload();
  await vi.advanceTimersByTimeAsync(1300);
  visual.destroy();
  await vi.advanceTimersByTimeAsync(5000);
  expect(frame()).toBeNull();
});

it('waits for a click when the visual froze its tab last time', async () => {
  visual.destroy();
  const seenAt = Date.now() - 60_000;
  localStorage.setItem(
    'visualRuns',
    JSON.stringify({ v: { seenAt, early: true } }),
  );
  events = [];
  visual = mount();
  expect(events).toEqual([{ type: 'stopped', reason: 'froze' }]);
  expect(frame()).toBeNull();
  void visual.reload();
  expect(frame()).not.toBeNull();
});

const pressKey = (key: string) =>
  window.dispatchEvent(
    Object.assign(new KeyboardEvent('keydown', { key }), { isTrusted: true }),
  );

it.each([
  ['gives the keyboard back to the field', 'mouse', '', true],
  ['leaves it where a finger may have put it', 'touch', '', false],
  ['leaves it where the Tab key may have put it', 'mouse', 'Tab', false],
])('right after typing: %s', async (_, pointerType, key, back) => {
  const field = document.body.appendChild(document.createElement('textarea'));
  await started();
  window.dispatchEvent(
    Object.assign(new PointerEvent('pointermove', { pointerType }), {
      isTrusted: true,
    }),
  );
  field.focus();
  pressKey('a');
  field.dispatchEvent(new Event('input', { bubbles: true }));
  if (key) pressKey(key);
  // VisualView dispatches these itself to dismiss open menus.
  box.dispatchEvent(new MouseEvent('pointerdown', { bubbles: true }));
  field.blur(); // the simulated browser doesn't do it by itself
  const focused = vi.spyOn(document, 'activeElement', 'get');
  focused.mockReturnValue(frame());
  window.dispatchEvent(new Event('blur'));
  await vi.advanceTimersByTimeAsync(10);
  focused.mockRestore();
  expect(document.activeElement === field).toBe(back);
  field.remove();
});

it.each([
  ['stops one that takes the keyboard again and again', '', true],
  ['lets a reader go through it with Tab', 'Tab', false],
])('%s', async (_, key, stops) => {
  await started();
  const focused = vi.spyOn(document, 'activeElement', 'get');
  focused.mockReturnValue(frame());
  for (let i = 0; i < 6; i++) {
    if (key) pressKey(key);
    window.dispatchEvent(new Event('blur'));
    await vi.advanceTimersByTimeAsync(300);
  }
  focused.mockRestore();
  expect(!frame()).toBe(stops);
});

it('lets a finger go back to the visual after typing without losing its state', async () => {
  await started();
  const original = frame()!;
  const field = document.body.appendChild(document.createElement('textarea'));
  try {
    for (let turn = 0; turn < 5; turn++) {
      field.focus();
      field.dispatchEvent(new Event('input', { bubbles: true }));
      original.dispatchEvent(
        Object.assign(
          new PointerEvent('pointerover', { pointerType: 'touch' }),
          { isTrusted: true },
        ),
      );
      original.focus();
      window.dispatchEvent(new Event('blur'));
      await vi.advanceTimersByTimeAsync(150);
      expect(document.activeElement).toBe(original);
      expect(frame()).toBe(original);
    }
  } finally {
    field.remove();
  }
});

it.each(['pointer events', 'aria-hidden', 'another visual'])(
  'returns focus to the dialog control without restarting a visual behind %s',
  async (cover) => {
    await started();
    const original = frame()!;
    const dialog = document.body.appendChild(document.createElement('dialog'));
    const button = dialog.appendChild(document.createElement('button'));
    if (cover === 'another visual') dialog.setAttribute('open', '');
    else if (cover === 'aria-hidden') box.setAttribute('aria-hidden', 'true');
    else box.style.pointerEvents = 'none';
    try {
      button.focus();
      pressKey('Tab');
      original.focus();
      window.dispatchEvent(new Event('blur'));
      tell('key', { key: 'Escape' });
      tell('key', { key: 'Search' });
      tell('pressed');
      tell('sliding');
      await vi.advanceTimersByTimeAsync(1);
      expect(document.activeElement).toBe(button);
      expect(frame()).toBe(original);
    } finally {
      dialog.remove();
    }
    box.style.pointerEvents = '';
    box.removeAttribute('aria-hidden');
    original.focus();
    await vi.advanceTimersByTimeAsync(100);
    expect(events).toEqual([{ type: 'loading' }]);
    tell('key', { key: 'Search' });
    expect(events.at(-1)).toEqual({ type: 'key', key: 'Search' });
  },
);

it('returns focus to the large view if its button left, and stops repeated interruptions', async () => {
  await started();
  const dialog = document.body.appendChild(document.createElement('dialog'));
  dialog.setAttribute('open', '');
  dialog.tabIndex = -1;
  try {
    const button = dialog.appendChild(document.createElement('button'));
    button.focus();
    const original = frame()!;
    for (let turn = 0; turn < 4; turn++) {
      expect(frame()).toBe(original);
      original.focus();
      window.dispatchEvent(new Event('blur'));
      button.remove();
      await vi.advanceTimersByTimeAsync(1);
      expect(document.activeElement).toBe(dialog);
    }
    expect(frame()).toBeNull();
    expect(events.at(-1)).toEqual({ type: 'stopped', reason: 'loop' });
  } finally {
    dialog.remove();
  }
});

it('takes an export only as the answer to its question', async () => {
  await started();
  tell('export', { format: 'csv', data: [['unasked']] });
  const file = visual.exportChart('csv');
  expect(frameWindow.postMessage).toHaveBeenLastCalledWith(
    { type: 'export', id: 1, format: 'csv', chart: 0, colors: undefined },
    '*',
  );
  tell('export', { id: 0, format: 'csv', data: [['old']] });
  tell('export', { id: 1, format: 'csv', data: [['A', '=1']] });
  await expect(file).resolves.toBe(`"A","'=1"`);

  const given = visual.exportChart('csv', 0);
  const next = visual.exportChart('csv', 1);
  tell('export', { id: 2, format: 'csv', data: [['0']] });
  tell('export', { id: 3, format: 'csv', data: [['1']] });
  await expect(given).resolves.toBeNull();
  await expect(next).resolves.toBe('"1"');

  const late = visual.exportChart('csv');
  await vi.advanceTimersByTimeAsync(5000);
  await expect(late).resolves.toBeNull();
});

it('hears that a finger moves a slider, which gives no focus before it lifts', async () => {
  await started();
  tell('sliding');
  expect(events.slice(1)).toEqual([{ type: 'sliding' }]);
});

it('passes on a moved slider while the frame has the focus, also a moment later', async () => {
  const days = {
    slider: 1,
    label: 'Days late',
    value: 12,
    shown: '12',
    moved: true,
  };
  await started();
  tell('slider', days);
  await vi.advanceTimersByTimeAsync(100);
  expect(events).toHaveLength(1);

  const focused = vi.spyOn(document, 'activeElement', 'get');
  tell('slider', days);
  focused.mockReturnValue(frame());
  await vi.advanceTimersByTimeAsync(100);
  tell('slider', { ...days, label: '' });
  tell('slider', { ...days, moved: 'yes' });
  const said = { type: 'slider', slider: 1, label: 'Days late', value: '12' };
  expect(events.slice(1)).toEqual([
    { ...said, moved: true },
    { ...said, moved: false },
  ]);
});

it('clears the previous results if they change behind a dialog', async () => {
  await started();
  frame()!.focus();
  const results = [{ label: 'Fee', value: '420' }];
  tell('results', { results });
  box.setAttribute('aria-hidden', 'true');
  tell('results', { results: [{ label: 'Fee', value: '480' }] });
  expect(events.slice(1)).toEqual([
    { type: 'results', results },
    { type: 'results', results: [] },
  ]);
});

it('passes on the results while the frame has the focus, and later only that they changed', async () => {
  const results = [{ label: 'Fee', value: '420' }];
  await started();
  const focused = vi.spyOn(document, 'activeElement', 'get');
  focused.mockReturnValue(frame());
  tell('results', { results: [...results, 'more'] });
  tell('results', { results: 'none' });
  focused.mockReturnValue(document.body);
  tell('results', { results });
  await vi.advanceTimersByTimeAsync(100);
  expect(events.slice(1)).toEqual([
    { type: 'results', results },
    { type: 'results', results: [] },
    { type: 'results', results: [] },
  ]);
  tell('results', { results });
  visual.destroy();
  await vi.advanceTimersByTimeAsync(100);
  expect(events).toHaveLength(4);
});
