import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

// Escapes as i18next does, unless told not to.
const t = (
  key: string,
  {
    interpolation,
    ...params
  }: Record<string, string> & { interpolation?: { escapeValue: boolean } } = {},
) =>
  [key, ...Object.values(params)]
    .join(' ')
    .replaceAll('/', interpolation?.escapeValue === false ? '/' : '&#x2F;');
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ i18n: { language: 'en' }, t }),
}));

const getVisual = vi.fn();
vi.mock('../api/services/conversationService', () => ({
  default: { getVisual: (...args: unknown[]) => getVisual(...args) },
}));

const downloadBlob = vi.fn();
vi.mock('../utils/browserUtils', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../utils/browserUtils')>()),
  downloadBlob: (...args: unknown[]) => downloadBlob(...args),
}));

// The frame and its messages are visualHost.test's.
type FakeHost = {
  box: HTMLElement;
  options: VisualOptions;
  setTheme: ReturnType<typeof vi.fn>;
  showAsTable: ReturnType<typeof vi.fn>;
  exportChart: ReturnType<typeof vi.fn>;
  reload: ReturnType<typeof vi.fn>;
  destroy: ReturnType<typeof vi.fn>;
};
const hosts: FakeHost[] = [];
vi.mock('./visualHost', () => ({
  Visual: class {
    setTheme = vi.fn();
    showAsTable = vi.fn();
    exportChart = vi.fn();
    reload = vi.fn();
    destroy = vi.fn();
    constructor(
      public box: HTMLElement,
      public options: VisualOptions,
    ) {
      hosts.push(this as FakeHost);
    }
  },
}));

import { TooltipProvider } from '../components/ui/tooltip';
import actionToastReducer, {
  selectActionToast,
} from '../notifications/actionToastSlice';
import { MovedSlidersContext } from './movedSliders';
import type { ToolCallsType } from './types';
import type { VisualEvent, VisualOptions } from './visualHost';
import { ShareTokenContext } from './visualPage';
import VisualView from './VisualView';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const HTML = '<h2>Late fee</h2><p>420 euro</p>';
// What the server reads in it: never the page's own text.
const BLOCKS = [{ kind: 'text', text: 'The fee is 420 euro' }];
const call: ToolCallsType = {
  tool_name: 'show_visual',
  action_name: 'show_visual',
  call_id: 'c1',
  arguments: { title: 'Late fee' },
  status: 'completed',
  visual: { id: 'v1', title: 'Late fee' },
};
const answer = (visual: object) => ({
  ok: true,
  json: async () => ({
    success: true,
    visual: {
      id: 'v1',
      title: 'Late fee',
      mode: 'on',
      html: HTML,
      blocks: BLOCKS,
      ...visual,
    },
  }),
});

let container: HTMLDivElement;
let root: Root;
const makeStore = () =>
  configureStore({
    reducer: {
      preference: () => ({ token: 'tok' }),
      actionToast: actionToastReducer,
    },
  });
let store: ReturnType<typeof makeStore>;

beforeEach(() => {
  store = makeStore();
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  getVisual.mockResolvedValue(answer({}));
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent(new Event('close'));
  };
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
  hosts.length = 0;
  vi.clearAllMocks();
  vi.useRealTimers();
});

const sliders = {
  move: vi.fn(),
  follow: vi.fn(),
  show: vi.fn(),
  drop: vi.fn(),
};
const render = async (toolCall = call, isLive = false, shareToken?: string) => {
  await act(async () => {
    root.render(
      <Provider store={store}>
        <TooltipProvider>
          <ShareTokenContext.Provider value={shareToken}>
            <MovedSlidersContext.Provider value={sliders}>
              <VisualView
                toolCall={toolCall}
                isLive={isLive}
                fallback={<div>STEP</div>}
              />
            </MovedSlidersContext.Provider>
          </ShareTokenContext.Provider>
        </TooltipProvider>
      </Provider>,
    );
  });
};
const tell = (...events: VisualEvent[]) =>
  act(async () =>
    events.forEach((event) => hosts.at(-1)?.options.onEvent(event)),
  );
const draw = async (...events: VisualEvent[]) => {
  await render();
  await tell({ type: 'loading' }, { type: 'ready' }, ...events);
};
const button = (name: string) =>
  [...document.querySelectorAll<HTMLElement>('button')].find(
    (each) =>
      each.getAttribute('aria-label') === name ||
      each.textContent?.trim() === name,
  );
const click = async (name: string) =>
  act(async () => {
    button(name)?.click();
  });
const openMenu = () =>
  act(async () => {
    button('conversation.visual.more')?.dispatchEvent(
      new PointerEvent('pointerdown', { bubbles: true, button: 0 }),
    );
  });
const menu = () =>
  [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')].map(
    (item) => item.textContent,
  );
const choose = (name: string) =>
  act(async () => {
    [...document.querySelectorAll<HTMLElement>('[role="menuitem"]')]
      .find((item) => item.textContent === name)
      ?.click();
  });
const text = () => container.textContent ?? '';

describe('VisualView', () => {
  it('says that it is being drawn while the call runs', async () => {
    await render({ ...call, status: 'pending', visual: undefined }, true);
    expect(text()).toBe('conversation.streamingStatus.drawingVisual');
    expect(getVisual).not.toHaveBeenCalled();
  });

  it('is an ordinary step when the call was left behind', async () => {
    await render({ ...call, visual: undefined, status: 'pending' });
    expect(text()).toBe('STEP');
  });

  it.each([{ result: 'html is too big' }, { error: 'html is too big' }])(
    'is one quiet line when the call was refused, with the reason in Details',
    async (reason) => {
      await render({
        ...call,
        visual: undefined,
        status: 'error',
        arguments: {},
        ...(reason as object),
      });
      expect(container.querySelector('[role=status]')?.textContent).toBe(
        'conversation.visual.failed',
      );
      const details = button('conversation.toolApproval.details');
      expect(details?.getAttribute('aria-expanded')).toBe('false');
      expect(container.querySelector('code')?.textContent).toBe(
        'html is too big',
      );
      expect(text()).not.toContain('STEP');
    },
  );

  it('loads its page and starts it', async () => {
    await render();
    expect(getVisual).toHaveBeenCalledWith('v1', 'tok', undefined);
    expect(hosts).toHaveLength(1);
    expect(hosts[0].options).toMatchObject({
      id: 'v1',
      html: HTML,
      title: 'conversation.visual.frameTitle Late fee',
      scripts: true,
    });
    expect(button('sidePanel.expand')).toBeUndefined();

    await tell({ type: 'loading' }, { type: 'ready' });
    expect(button('sidePanel.expand')).toBeDefined();
    expect(text()).toBe('');
  });

  it('names its frame as the title is written', async () => {
    await render({ ...call, visual: { id: 'v1', title: 'Cost/day' } });
    expect(hosts[0].options.title).toBe(
      'conversation.visual.frameTitle Cost/day',
    );
  });

  it('tells the chat about a moved slider, and to forget it with the visual', async () => {
    const days = { slider: 2, label: 'Days late', value: '12' };
    await draw({ type: 'slider', ...days, moved: true });
    const moved = {
      visualId: 'v1',
      slider: 2,
      value: { visual: 'Late fee', label: 'Days late', value: '12' },
    };
    expect(sliders.move).toHaveBeenCalledExactlyOnceWith(moved);
    expect(sliders.follow).not.toHaveBeenCalled();
    await tell({ type: 'slider', ...days, moved: false });
    expect(sliders.move).toHaveBeenCalledOnce();
    expect(sliders.follow).toHaveBeenCalledExactlyOnceWith(moved);
    const fee = { label: 'Fee', value: '€720' };
    await tell({ type: 'results', results: [fee] });
    expect(sliders.show).toHaveBeenCalledExactlyOnceWith('v1', [
      { visual: 'Late fee', ...fee, result: true },
    ]);
    for (const event of [
      { type: 'loading' },
      { type: 'stopped', reason: 'flood' },
      { type: 'failed', reason: 'load' },
    ] as const) {
      sliders.drop.mockClear();
      await tell(event);
      expect(sliders.drop).toHaveBeenCalledExactlyOnceWith('v1');
    }
    sliders.drop.mockClear();
    await act(async () => root.render(null));
    expect(sliders.drop).toHaveBeenCalledWith('v1');
  });

  it('is opened by the link of the shared chat it is in', async () => {
    await render(call, false, 'link');
    expect(getVisual).toHaveBeenCalledWith('v1', 'tok', 'link');
  });

  it('says that it is being drawn only when that takes a while', async () => {
    vi.useFakeTimers();
    await render();
    await tell({ type: 'loading' });
    expect(text()).toBe('');
    await act(async () => vi.advanceTimersByTime(500));
    expect(text()).toBe('conversation.streamingStatus.drawingVisual');
  });

  it('runs none of its scripts when the server says so, and names what is lost', async () => {
    getVisual.mockResolvedValue(
      answer({ mode: 'no_scripts', html: `${HTML}<script>go()</script>` }),
    );
    await draw();
    expect(hosts[0].options.scripts).toBe(false);
    expect(text()).toBe('conversation.visual.still');
  });

  it('shows a page that has no scripts as usual without them', async () => {
    getVisual.mockResolvedValue(answer({ mode: 'no_scripts' }));
    await draw();
    expect(text()).toBe('');
  });

  it('shows only text when visuals are off, and never as markup', async () => {
    getVisual.mockResolvedValue(
      answer({
        mode: 'off',
        html: null,
        blocks: [
          { kind: 'text', text: '![x](https://a.example/x.png) <b>hi</b>' },
          {
            kind: 'table',
            rows: [
              [
                { text: 'Month', head: true },
                { text: 'Fee', head: true },
              ],
              [
                { text: 'May', head: false },
                { text: '€420', head: false },
              ],
            ],
          },
        ],
      }),
    );
    await render();
    expect(hosts).toHaveLength(0);
    expect(text()).toContain('conversation.visual.off');
    expect(text()).toContain('![x](https://a.example/x.png) <b>hi</b>');
    expect(container.querySelector('img, b')).toBeNull();
    const cells = [...container.querySelectorAll('th, td')];
    expect(cells.map((cell) => cell.className.includes('text-right'))).toEqual([
      false,
      true,
      false,
      true,
    ]);
    expect(button('actions.retry')).toBeUndefined();
  });

  it('shows each step of a timeline on a line of its own', async () => {
    const steps = 'Damage claim\nClaim filed (By day 30)';
    getVisual.mockResolvedValue(
      answer({
        mode: 'off',
        html: null,
        blocks: [{ kind: 'text', text: steps }],
      }),
    );
    await render();
    const line = [...container.querySelectorAll('p')].at(-1);
    expect(line?.textContent).toBe(steps);
    expect(line?.className).toContain('whitespace-pre-line');
  });

  // A visual's text can be written to be slow to read.
  it('lines up numbers, and is quick with a cell of 200,000 marks', async () => {
    const row = (...cells: string[]) =>
      cells.map((cell) => ({ text: cell, head: false }));
    getVisual.mockResolvedValue(
      answer({
        mode: 'off',
        html: null,
        blocks: [
          { kind: 'table', rows: [row('May', '+12 %', '3 km', '')] },
          { kind: 'table', rows: [row('June', `${'. '.repeat(100_000)}a`)] },
        ],
      }),
    );
    const start = performance.now();
    await render();
    expect(performance.now() - start).toBeLessThan(2000);
    const cells = [...container.querySelectorAll('td')];
    expect(cells.map((cell) => cell.className.includes('text-right'))).toEqual([
      false,
      true,
      false,
      false,
      false,
      false,
    ]);
  });

  it('asks for the page again after it could not be read', async () => {
    getVisual.mockResolvedValueOnce({ ok: false, json: async () => ({}) });
    await render();
    expect(text()).toContain('conversation.visual.failed');
    expect(text()).not.toContain('conversation.visual.asText');
    await click('actions.retry');
    expect(getVisual).toHaveBeenCalledTimes(2);
    expect(hosts).toHaveLength(1);
    expect(text()).not.toContain('conversation.visual.failed');
  });

  it('gives the text and Retry when it could not be drawn', async () => {
    await render();
    await tell(
      { type: 'loading' },
      { type: 'error', message: 'x is not defined' },
      { type: 'error', message: 'a later one' },
      { type: 'failed', reason: 'empty' },
    );
    expect(text()).toContain('conversation.visual.failed');
    // On a phone the button wraps, and keeps its distance to the lines around it.
    expect(button('actions.retry')!.parentElement!.className).toMatch(
      /flex-wrap .*gap-y-2 mb-2/,
    );
    expect(text()).toContain('conversation.visual.asText');
    expect(text()).toContain('The fee is 420 euro');
    expect(text()).toContain('conversation.visual.reported');
    expect(text()).toContain('x is not defined');
    expect(text()).not.toContain('a later one');

    await click('actions.retry');
    expect(hosts[0].reload).toHaveBeenCalledOnce();
    expect(getVisual).toHaveBeenCalledOnce();
    await tell({ type: 'loading' });
    expect(text()).not.toContain('420 euro');
  });

  it.each([
    ['left', 'left', true],
    ['loop', 'slow', true],
    ['silent', 'slow', true],
    ['flood', 'slow', true],
    ['froze', 'froze', false],
  ] as const)(
    'offers one that was stopped (%s) again',
    async (reason, line, withText) => {
      await render();
      await tell({ type: 'stopped', reason });
      expect(text()).toContain(`conversation.visual.${line}`);
      expect(text().includes('420 euro')).toBe(withText);
      await click('conversation.visual.again');
      expect(hosts[0].reload).toHaveBeenCalledOnce();
    },
  );

  it('offers no Retry for one that needs the internet', async () => {
    await render();
    await tell(
      { type: 'loading' },
      { type: 'blocked', host: 'cdn.example' },
      { type: 'failed', reason: 'empty' },
    );
    expect(text()).toContain('conversation.visual.internet  (cdn.example)');
    expect(text()).toContain('420 euro');
    expect(button('actions.retry')).toBeUndefined();
  });

  it.each([
    [{ type: 'error', message: 'boom' }, 'conversation.visual.part'],
    [{ type: 'blocked', host: '' }, 'conversation.visual.partInternet '],
    [{ type: 'field' }, 'conversation.visual.field'],
  ] as [VisualEvent, string][])(
    'keeps a visual that works only in part and says so (%o)',
    async (event, line) => {
      await draw(event);
      expect(text()).toContain(line);
      expect(text()).not.toContain('420 euro');
      expect(button('sidePanel.expand')).toBeDefined();
    },
  );

  it('opens the same running frame large, and closes from inside it', async () => {
    await draw();
    const box = hosts[0].box;
    button('sidePanel.expand')!.focus();
    await click('sidePanel.expand');
    const dialog = container.querySelector('dialog');
    expect(dialog?.open).toBe(true);
    expect(dialog?.contains(box)).toBe(true);
    const { vars } = hosts[0].setTheme.mock.lastCall?.[0] ?? {};
    expect(vars['--background']).toBe(vars['--card']);

    await tell({ type: 'key', key: 'Escape' });
    expect(dialog?.open).toBe(false);
    expect(dialog?.contains(box)).toBe(true);
    expect(hosts).toHaveLength(1);
    await act(
      () => new Promise<void>((done) => requestAnimationFrame(() => done())),
    );
    expect(document.activeElement).toBe(button('sidePanel.expand'));

    await click('sidePanel.expand');
    await click('close');
    expect(dialog?.open).toBe(false);
  });

  // Chrome lets Tab go from the modal dialog into a frame behind it.
  it('keeps the keyboard out of the frames behind the large view', async () => {
    await draw();
    await click('sidePanel.expand');
    const dialog = container.querySelector('dialog')!;
    dialog.blur();
    const behind = document.createElement('iframe');
    vi.spyOn(document, 'activeElement', 'get').mockReturnValue(behind);
    window.dispatchEvent(new Event('blur'));
    await new Promise((done) => setTimeout(done));
    vi.restoreAllMocks();
    expect(document.activeElement).toBe(dialog);
  });

  it('closes the large view of one that was stopped', async () => {
    await draw();
    await click('sidePanel.expand');
    await tell({ type: 'stopped', reason: 'silent' });
    expect(container.querySelector('dialog')?.open).toBe(false);
    expect(text()).toContain('conversation.visual.slow');
  });

  it('is out of the way at once for the search', async () => {
    await draw();
    await click('sidePanel.expand');
    const dialog = container.querySelector('dialog')!;
    // On its way out it would still lie over what opens.
    vi.spyOn(dialog, 'getAnimations').mockReturnValue([
      { finished: new Promise(() => {}) } as never,
    ]);
    const wasOpen: boolean[] = [];
    const onKey = () => wasOpen.push(dialog.open);
    window.addEventListener('keydown', onKey);
    await tell({ type: 'key', key: 'Escape' });
    expect(dialog.dataset.state).toBe('closed');
    await tell({ type: 'key', key: 'Search' });
    window.removeEventListener('keydown', onKey);
    expect(wasOpen).toEqual([false]);
    expect(dialog.dataset.state).toBeUndefined();
  });

  // The search gives the keyboard back to where it was.
  it.each([false, true])(
    'takes the keyboard out of the visual for the search, large: %s',
    async (isLarge) => {
      await draw();
      if (isLarge) await click('sidePanel.expand');
      const frame = document.createElement('button');
      hosts[0].box.append(frame);
      frame.focus();
      await tell({ type: 'key', key: 'Escape' });
      expect(document.activeElement).toBe(frame);

      const open = (event: Event) => event.preventDefault();
      window.addEventListener('keydown', open);
      await tell({ type: 'key', key: 'Search' });
      window.removeEventListener('keydown', open);
      // A screen reader says where that is.
      const place = container.querySelector('[role=group]')!;
      expect(document.activeElement).toBe(place);
      expect(place.getAttribute('aria-label')).toBe('Late fee');
    },
  );

  it('leaves the keyboard in the visual where there is no search', async () => {
    await draw();
    const frame = document.createElement('button');
    hosts[0].box.append(frame);
    frame.focus();
    await tell({ type: 'key', key: 'Search' });
    expect(document.activeElement).toBe(frame);
  });

  it('leaves focus with a search that already took it', async () => {
    await draw();
    const frame = hosts[0].box.appendChild(document.createElement('button'));
    const search = document.body.appendChild(document.createElement('input'));
    frame.focus();
    const open = (event: Event) => {
      event.preventDefault();
      search.focus();
    };
    window.addEventListener('keydown', open);
    try {
      await tell({ type: 'key', key: 'Search' });
      expect(document.activeElement).toBe(search);
      expect(hosts).toHaveLength(1);
    } finally {
      window.removeEventListener('keydown', open);
      search.remove();
    }
  });

  it('passes the app its keys and presses', async () => {
    await draw();
    const keys = vi.fn();
    const presses = vi.fn();
    const onKey = (event: KeyboardEvent) => keys(event.key, event.metaKey);
    window.addEventListener('keydown', onKey);
    document.addEventListener('pointerdown', presses);
    await tell(
      { type: 'key', key: 'Escape' },
      { type: 'key', key: 'Search' },
      { type: 'pressed' },
    );
    window.removeEventListener('keydown', onKey);
    document.removeEventListener('pointerdown', presses);
    expect(keys.mock.calls).toEqual([
      ['Escape', false],
      ['k', true],
    ]);
    expect(presses).toHaveBeenCalledOnce();
  });

  it('hides its buttons from a press in it until the reader is elsewhere', async () => {
    await draw();
    const slot = container.querySelector('[data-visual]')!;
    const shows = () => {
      const { classList } = button('sidePanel.expand')!.parentElement!;
      const always = classList.contains('pointer-coarse:opacity-100');
      expect(classList.contains('group-hover/visual:opacity-100')).toBe(always);
      // What can't be seen must let a finger through to the visual.
      expect(classList.contains('pointer-coarse:pointer-events-none')).toBe(
        !always,
      );
      return always;
    };
    const pointer = (type: string, target: Element) =>
      act(async () => {
        target.dispatchEvent(new PointerEvent(type, { bubbles: true }));
      });
    expect(shows()).toBe(true);

    await tell({ type: 'pressed' });
    expect(shows()).toBe(false);
    await pointer('pointerover', slot); // comes in again
    expect(shows()).toBe(true);

    // With the keyboard or a finger: no press tells of it.
    await tell({ type: 'sliding' });
    expect(shows()).toBe(false);
    await pointer('pointerdown', slot);
    expect(shows()).toBe(false);
    await pointer('pointerdown', document.body);
    expect(shows()).toBe(true);
  });

  it('gives its buttons back to a finger whatever the visual says', async () => {
    await draw();
    const shows = () =>
      button('sidePanel.expand')!.parentElement!.classList.contains(
        'pointer-coarse:opacity-100',
      );
    const pressElsewhere = () =>
      act(async () => {
        document.body.dispatchEvent(
          new PointerEvent('pointerdown', { bubbles: true }),
        );
      });
    vi.useFakeTimers();
    await tell({ type: 'sliding' });
    expect(shows()).toBe(false);
    await pressElsewhere();
    // Long enough to reach them: nothing proves that a slider moves.
    vi.advanceTimersByTime(2900);
    await tell({ type: 'sliding' });
    expect(shows()).toBe(true);
    await tell({ type: 'pressed' }); // this the app has checked
    expect(shows()).toBe(false);
    await pressElsewhere();
    vi.advanceTimersByTime(3100);
    await tell({ type: 'sliding' });
    expect(shows()).toBe(false);
  });

  it('stays where it is when a slider was moved with a finger', async () => {
    // The chat stops following its end at a click in a visual.
    const clicks = vi.fn();
    container.addEventListener('click', clicks);
    sliders.move.mockImplementationOnce(() =>
      // Before the values above the message box make the chat shorter.
      expect(clicks).toHaveBeenCalledOnce(),
    );
    const days = { slider: 0, label: 'Days late', value: '12' };
    await draw({ type: 'slider', ...days, moved: true });
    expect(sliders.move).toHaveBeenCalledOnce();
    await tell({ type: 'slider', ...days, moved: false });
    expect(clicks).toHaveBeenCalledOnce();
    await click('sidePanel.expand');
    clicks.mockClear();
    await tell({ type: 'slider', ...days, moved: true });
    expect(clicks).not.toHaveBeenCalled();
  });

  it('has its buttons again after the large view was used', async () => {
    await draw();
    await click('sidePanel.expand');
    await tell({ type: 'pressed' }, { type: 'sliding' });
    await click('close');
    expect(
      button('sidePanel.expand')!.parentElement!.classList.contains(
        'pointer-coarse:opacity-100',
      ),
    ).toBe(true);
  });

  it('has only Reload in the menu when there is no chart', async () => {
    await draw();
    await openMenu();
    expect(menu()).toEqual(['conversation.visual.reload']);
    await choose('conversation.visual.reload');
    expect(hosts[0].reload).toHaveBeenCalledOnce();
  });

  it('shows a chart as a table and back', async () => {
    await draw({ type: 'charts', count: 1 });
    await openMenu();
    expect(menu()).toEqual([
      'conversation.visual.table',
      'conversation.visual.csv',
      'conversation.visual.png',
      'conversation.visual.reload',
    ]);
    await choose('conversation.visual.table');
    expect(hosts[0].showAsTable).toHaveBeenLastCalledWith(true);
    await openMenu();
    expect(menu()[0]).toBe('conversation.visual.chart');
  });

  it.each([0, 1])(
    'has a title above the large view only without a chart, which has its own (%i)',
    async (count) => {
      await draw({ type: 'charts', count });
      await click('sidePanel.expand');
      expect(!!container.querySelector('dialog h2')).toBe(!count);
    },
  );

  it('downloads every chart under the name of the visual', async () => {
    await draw({ type: 'charts', count: 2 });
    hosts[0].exportChart.mockImplementation(async (_, chart) => `a,${chart}`);
    await openMenu();
    await choose('conversation.visual.csv');
    expect(hosts[0].exportChart.mock.calls).toEqual([
      ['csv', 0],
      ['csv', 1],
    ]);
    expect(downloadBlob.mock.calls.map(([, name]) => name)).toEqual([
      'Late fee.csv',
      'Late fee 2.csv',
    ]);
    expect(downloadBlob.mock.calls[0][0].type).toContain('text/csv');
  });

  it('downloads a picture as the bytes the chart was drawn to', async () => {
    await draw({ type: 'charts', count: 1 });
    hosts[0].exportChart.mockResolvedValue('data:image/png;base64,iVBORw==');
    await openMenu();
    await choose('conversation.visual.png');
    const [blob, name] = downloadBlob.mock.calls[0];
    expect(name).toBe('Late fee.png');
    expect(blob.type).toBe('image/png');
    expect([...new Uint8Array(await blob.arrayBuffer())]).toEqual([
      0x89, 0x50, 0x4e, 0x47,
    ]);
  });

  it('says so when a download fails', async () => {
    await draw({ type: 'charts', count: 1 });
    hosts[0].exportChart.mockResolvedValue(null);
    await openMenu();
    await choose('conversation.visual.png');
    expect(downloadBlob).not.toHaveBeenCalled();
    expect(selectActionToast(store.getState())?.message).toBe(
      'common.actionFailed',
    );
  });

  it('starts afresh for another visual in its place', async () => {
    await draw({ type: 'charts', count: 1 });
    getVisual.mockReturnValue(new Promise(() => {}));
    await render({ ...call, visual: { id: 'v2', title: 'Other' } });
    expect(hosts).toHaveLength(1);
    expect(hosts[0].destroy).toHaveBeenCalledOnce();
    expect(button('sidePanel.expand')).toBeUndefined();
  });

  it('ends its frame with the answer', async () => {
    await draw();
    act(() => root.unmount());
    expect(hosts[0].destroy).toHaveBeenCalledOnce();
    root = createRoot(container);
  });
});
