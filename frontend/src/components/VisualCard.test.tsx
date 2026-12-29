import { Code } from 'lucide-react';
import { act, useRef, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import { TooltipProvider } from './ui/tooltip';
import VisualCard from './VisualCard';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let root: Root;
let container: HTMLDivElement;
let isMobile: boolean;
/** Ends the animations that run now. */
let finish: () => void;

type Props = { isTitled?: boolean; isDrawn?: boolean; hasView?: boolean };

function Example({ isTitled, isDrawn = true, hasView = true }: Props) {
  const cardRef = useRef<HTMLDialogElement>(null);
  const [expanded, setExpanded] = useState(false);
  return (
    <TooltipProvider>
      <VisualCard
        title="Late fee"
        cardRef={cardRef}
        isTitled={isTitled}
        drawing={isDrawn && <canvas />}
        isReady
        view={
          hasView ? { label: 'code', icon: Code, onClick: () => {} } : undefined
        }
        options={[]}
        expanded={expanded}
        onExpandedChange={setExpanded}
        className="mr-3"
      >
        {null}
      </VisualCard>
    </TooltipProvider>
  );
}

const render = (props: Props = {}) =>
  act(async () => root.render(<Example {...props} />));
const dialog = () => container.querySelector('dialog')!;
const slot = () => container.querySelector<HTMLElement>('[data-visual]')!;
const button = (name: string) =>
  [...container.querySelectorAll('button')].find(
    (each) =>
      each.getAttribute('aria-label') === name || each.textContent === name,
  );
const click = (name: string) => act(async () => button(name)!.click());
const press = (key: string) =>
  act(async () => {
    window.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
  });
/** A press beside the card is one on the dialog itself. */
const pressScrim = () =>
  act(async () => {
    dialog().dispatchEvent(
      new MouseEvent('click', { bubbles: true, clientX: 5, clientY: -5 }),
    );
  });
const open = async () => {
  await click('sidePanel.expand');
  vi.advanceTimersByTime(1000);
};

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['performance'] });
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
  isMobile = false;
  vi.stubGlobal('matchMedia', () => ({
    matches: isMobile,
    addEventListener: () => {},
    removeEventListener: () => {},
  }));
  finish = () => {};
  HTMLDialogElement.prototype.getAnimations = () => [
    { finished: new Promise<void>((done) => (finish = done)) } as never,
  ];
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    if (!this.open) return;
    this.open = false;
    this.dispatchEvent(new Event('close'));
  };
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('VisualCard', () => {
  const ways: [string, () => Promise<void>][] = [
    ['Escape', () => press('Escape')],
    ['the X', () => click('close')],
    ['a press outside', pressScrim],
    [
      "Android's back gesture",
      () =>
        act(async () => {
          const event = new Event('cancel', { cancelable: true });
          dialog().dispatchEvent(event);
          // Or the browser closes it at once.
          expect(event.defaultPrevented).toBe(true);
        }),
    ],
  ];
  it.each(ways)('closes with %s once its way out is over', async (_, close) => {
    await render();
    vi.spyOn(slot(), 'offsetHeight', 'get').mockReturnValue(300);
    await open();
    expect(dialog().open).toBe(true);
    expect(dialog().dataset.state).toBe('open');
    await close();
    expect(dialog().open).toBe(true);
    expect(dialog().dataset.state).toBe('closed');
    // The answer keeps its place until the visual is back in it.
    expect(slot().style.minHeight).toBe('300px');
    // A second one changes nothing.
    await press('Escape');
    // Back in the answer before it closes: Safari paints ahead of the event.
    const states: (string | undefined)[] = [];
    dialog().addEventListener('close', () =>
      states.push(dialog().dataset.state),
    );
    await act(async () => finish());
    expect(states).toEqual([undefined]);
    expect(dialog().open).toBe(false);
    expect(slot().style.minHeight).toBe('');

    await open();
    expect(dialog().dataset.state).toBe('open');
  });

  it('has its buttons on a layer of their own, over a drawing that scrolls', async () => {
    await render();
    const pill = container.querySelector('.rounded-full.border')!;
    expect(pill.className).toContain('will-change-transform');
    expect(slot().className).toContain('isolate');
  });

  it('does nothing more when it goes away on its way out', async () => {
    await render();
    await open();
    const card = dialog();
    const close = vi.spyOn(card, 'close');
    await press('Escape');
    await render({ isDrawn: false });
    await act(async () => finish());
    expect(close).not.toHaveBeenCalled();
    // Another drawing in its place starts in the answer.
    await render();
    expect(dialog().open).toBe(false);
    expect(dialog().dataset.state).toBeUndefined();
    expect(button('sidePanel.expand')).toBeDefined();
  });

  it('is the size of a dialog on a wide screen, with the title and an X', async () => {
    await render();
    await open();
    expect(container.querySelector('h2')?.textContent).toBe('Late fee');
    expect(button('code')).toBeDefined();
    expect(button('close')).toBeDefined();
    expect(button('sidePanel.collapse')).toBeUndefined();
    expect(container.querySelector('[data-slot=sheet-handle]')).toBeNull();
    expect(document.activeElement).toBe(dialog());
  });

  it('is the bottom sheet on a phone, closed by a swipe', async () => {
    isMobile = true;
    // Taller than the first stop of other sheets: this one has a single stop.
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(700);
    await render();
    await open();
    expect(dialog().querySelector('[aria-expanded]')).toBeNull();
    expect(dialog().className).toContain('bottom-sheet');
    expect(container.querySelector('h2')?.textContent).toBe('Late fee');
    expect(button('close')).toBeUndefined();
    expect(button('code')!.dataset.place).toBe('footer');
    expect(container.querySelector('[data-sheet-drag] h2')).not.toBeNull();
    // Pulled at from its start only.
    expect(
      container.querySelector('[data-sheet-scroll] canvas'),
    ).not.toBeNull();
    // The whole width at the top, where a chart has no title to pull at.
    const strip = dialog().querySelector(
      '[data-sheet-drag][aria-hidden]:not([data-slot])',
    )!;
    for (const [type, clientY] of [
      ['pointerdown', 0],
      ['pointermove', 500],
      ['pointerup', 500],
    ] as const)
      await act(async () => {
        strip.dispatchEvent(
          new PointerEvent(type, { bubbles: true, pointerId: 1, clientY }),
        );
      });
    expect(dialog().dataset.state).toBe('closed');
    await act(async () => finish());
    expect(dialog().open).toBe(false);
    // Safari's bar takes the colour of the page again.
    expect(
      document.querySelector('[data-slot=bottom-tint-reset]'),
    ).not.toBeNull();
  });

  it.each([{ metaKey: true }, { ctrlKey: true }])(
    'is out of the way before the search opens (%o)',
    async (held) => {
      await render();
      await open();
      const wasOpen: boolean[] = [];
      const onKey = () => wasOpen.push(dialog().open);
      document.addEventListener('keydown', onKey);
      await act(async () => {
        dialog().dispatchEvent(
          new KeyboardEvent('keydown', { key: 'k', bubbles: true, ...held }),
        );
      });
      document.removeEventListener('keydown', onKey);
      expect(wasOpen).toEqual([false]);
      expect(dialog().dataset.state).toBeUndefined();
    },
  );

  it.each([true, false])(
    'shows no title above a drawing that has its own (phone: %s)',
    async (phone) => {
      isMobile = phone;
      await render({ isTitled: true });
      await open();
      expect(container.querySelector('h2')).toBeNull();
      expect(dialog().getAttribute('aria-label')).toBe('Late fee');
      expect(button('code')).toBeDefined();
    },
  );

  it('stays open at the second of two quick taps', async () => {
    isMobile = true;
    await render();
    await click('sidePanel.expand');
    await pressScrim();
    expect(dialog().dataset.state).toBe('open');
  });

  it('gives the focus back only to a button that had it', async () => {
    await render();
    const close = async () => {
      await press('Escape');
      await act(async () => finish());
      await act(
        () => new Promise<void>((done) => requestAnimationFrame(() => done())),
      );
    };
    await open();
    await close();
    expect(document.activeElement).not.toBe(button('sidePanel.expand'));
    button('sidePanel.expand')!.focus();
    await open();
    await close();
    expect(document.activeElement).toBe(button('sidePanel.expand'));
  });

  it('says how much stands around the drawing', async () => {
    const looks: (() => void)[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(private look: () => void) {}
        observe() {
          looks.push(this.look);
        }
        disconnect() {}
      },
    );
    let height = 700;
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(
      function (this: HTMLElement) {
        return this.tagName === 'DIALOG' ? height : 628;
      },
    );
    await render();
    await open();
    const around = () => dialog().style.getPropertyValue('--around');
    expect(around()).toBe('72px');
    // The title breaks into two lines.
    height = 725;
    looks.forEach((look) => look());
    expect(around()).toBe('97px');
  });
});
