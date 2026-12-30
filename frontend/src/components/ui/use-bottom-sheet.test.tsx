import { act, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { Collapsible } from './collapsible';
import { useBottomSheet } from './use-bottom-sheet';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let root: Root;
let container: HTMLDivElement;
let contentHeight: number;
let viewport: EventTarget & { height: number; offsetTop: number };
const onDismiss = vi.fn();

type Props = Partial<Parameters<typeof useBottomSheet>[0]> & {
  toolsOpen?: boolean;
};

function Example({ toolsOpen, ...props }: Props) {
  const { ref, keyboardOpen, expanded, canExpand, toggle } = useBottomSheet({
    enabled: true,
    onDismiss,
    ...props,
  });
  return (
    <div ref={ref} data-keyboard={keyboardOpen}>
      <button
        data-sheet-drag
        onClick={toggle}
        aria-expanded={canExpand ? expanded : undefined}
      />
      <header data-sheet-drag>
        Title <button>Back</button>
      </header>
      <section data-sheet-scroll>
        <input />
        {toolsOpen !== undefined && (
          <Collapsible open={toolsOpen}>Tools</Collapsible>
        )}
      </section>
    </div>
  );
}

const render = (props: Props = {}) =>
  act(async () => {
    root.render(
      <StrictMode>
        <Example {...props} />
      </StrictMode>,
    );
  });

const sheet = () => container.firstElementChild as HTMLDivElement;
const handle = () => container.querySelector('button')!;
const header = () => container.querySelector('header')!;
const body = () => container.querySelector('section')!;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  onDismiss.mockReset();
  viewport = Object.assign(new EventTarget(), { height: 844, offsetTop: 0 });
  vi.stubGlobal('visualViewport', viewport);
  vi.stubGlobal('innerHeight', 844);
  contentHeight = 1200;
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(
    function (this: HTMLElement) {
      return parseFloat(this.style.height) || contentHeight;
    },
  );
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function drag(target: HTMLElement, touch = false) {
  return (
    type: 'down' | 'move' | 'up' | 'cancel',
    y: number,
    time: number,
    x = 0,
  ) => {
    const point = { clientX: x, clientY: y };
    const name = touch
      ? 'touch' +
        { down: 'start', move: 'move', up: 'end', cancel: 'cancel' }[type]
      : 'pointer' + type;
    const event = new Event(name, { bubbles: true, cancelable: true });
    Object.defineProperty(event, 'timeStamp', { value: time });
    Object.assign(
      event,
      touch
        ? { touches: type === 'up' ? [] : [point], changedTouches: [point] }
        : { ...point, pointerId: 1, pointerType: 'mouse', button: 0 },
    );
    act(() => {
      target.dispatchEvent(event);
    });
    return event;
  };
}

describe('bottom sheet stops', () => {
  it.each([
    [320, 320, null],
    [652, 652, null],
    [653, 557, 'false'],
    [1200, 557, 'false'],
  ])(
    'measures %ipx of content and merges gaps below 96px',
    async (size, height, expanded) => {
      contentHeight = size;
      await render();
      expect(sheet().style.height).toBe(height + 'px');
      expect(handle().getAttribute('aria-expanded')).toBe(expanded);
    },
  );

  it('uses the single highest stop in landscape', async () => {
    vi.stubGlobal('innerHeight', 390);
    viewport.height = 390;
    await render();
    expect(sheet().style.height).toBe('342px');
    expect(handle().hasAttribute('aria-expanded')).toBe(false);
  });

  it('respects the top safe area in the CSS cap and fits a focused short form', async () => {
    const style = document.createElement('style');
    style.textContent = '[data-keyboard] { max-height: 749px }';
    document.head.append(style);
    try {
      await render();
      act(() => handle().click());
      expect(sheet().style.height).toBe('749px');
      contentHeight = 350;
      await act(async () => {
        body().append('A shorter form');
      });
      act(() => body().querySelector('input')!.focus());
      expect(sheet().style.height).toBe('350px');
    } finally {
      style.remove();
    }
  });

  it('starts a long form at full, then toggles between stops', async () => {
    contentHeight = 360;
    await render({ longForm: true });
    expect(sheet().style.height).toBe('796px');
    act(() => handle().click());
    expect(sheet().style.height).toBe('557px');
    act(() => handle().click());
    expect(sheet().style.height).toBe('796px');
  });

  it('expands on text focus, follows the keyboard and keeps filtered results at full', async () => {
    await render({ picker: true });
    const input = body().querySelector('input')!;
    act(() => input.focus());
    expect(sheet().style.height).toBe('796px');
    viewport.height = 500;
    viewport.offsetTop = 24;
    act(() => {
      viewport.dispatchEvent(new Event('resize'));
    });
    expect(sheet().style.bottom).toBe('320px');
    expect(sheet().style.height).toBe('452px');
    expect(sheet().dataset.keyboard).toBe('true');
    expect(handle().hasAttribute('aria-expanded')).toBe(false);
    contentHeight = 260;
    await act(async () => {
      input.value = 'jira';
      body().append('One result');
    });
    viewport.height = 844;
    viewport.offsetTop = 0;
    act(() => {
      input.blur();
      viewport.dispatchEvent(new Event('resize'));
    });
    expect(sheet().style.height).toBe('796px');
    expect(sheet().dataset.keyboard).toBe('false');
  });

  it('remeasures changing form content and cleans up when disabled', async () => {
    contentHeight = 200;
    await render();
    contentHeight = 400;
    await act(async () => {
      body().append('More fields');
    });
    expect(sheet().style.height).toBe('400px');
    await render({ enabled: false });
    act(() => {
      window.dispatchEvent(new Event('resize'));
    });
    expect(sheet().style.height).toBe('');
    expect(sheet().style.maxHeight).toBe('');
  });

  it('updates both stops when a disclosure finishes opening or closing', async () => {
    contentHeight = 280;
    await render({ toolsOpen: false });
    const tools = body().querySelector('[data-slot="collapsible"]')!;
    const finish = (height: number) => {
      contentHeight = height;
      act(() => {
        tools.dispatchEvent(
          Object.assign(new Event('transitionend', { bubbles: true }), {
            propertyName: 'grid-template-rows',
          }),
        );
      });
    };

    await render({ toolsOpen: true });
    finish(1000);
    expect(sheet().style.height).toBe('557px');
    act(() => handle().click());
    expect(sheet().style.height).toBe('796px');
    await render({ toolsOpen: false });
    finish(280);
    expect(sheet().style.height).toBe('280px');
    expect(handle().hasAttribute('aria-expanded')).toBe(false);
  });

  it('fits a disclosure with reduced motion and no transition event', async () => {
    contentHeight = 280;
    await render({ toolsOpen: false });
    contentHeight = 430;
    await render({ toolsOpen: true });
    expect(sheet().style.height).toBe('430px');
    contentHeight = 280;
    await render({ toolsOpen: false });
    expect(sheet().style.height).toBe('280px');
  });

  it('catches up on a disclosure change when the keyboard closes', async () => {
    contentHeight = 280;
    await render({ toolsOpen: false });
    const input = body().querySelector('input')!;
    act(() => {
      input.focus();
      viewport.height = 500;
      viewport.dispatchEvent(new Event('resize'));
    });
    contentHeight = 740;
    await render({ toolsOpen: true });
    act(() => {
      input.blur();
      viewport.height = 844;
      viewport.dispatchEvent(new Event('resize'));
    });
    expect(sheet().style.height).toBe('740px');
  });

  it('waits for the drag to finish before applying a disclosure resize', async () => {
    contentHeight = 280;
    await render({ toolsOpen: false });
    const move = drag(handle());
    move('down', 100, 0);
    move('move', 120, 100);
    contentHeight = 430;
    await render({ toolsOpen: true });
    expect(sheet().style.transform).toBe('translateY(20px)');
    move('up', 120, 200);
    expect(sheet().style.height).toBe('430px');
  });
});

describe('a drawing in a bottom sheet', () => {
  it('has one stop, as high as it is, and follows what grows in it', async () => {
    let grow = () => {};
    const observed: Element[] = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(look: () => void) {
          grow = look;
        }
        observe = (element: Element) => observed.push(element);
        disconnect() {}
      },
    );
    contentHeight = 700;
    await render({ fitContent: true });
    expect(sheet().style.height).toBe('700px');
    expect(handle().hasAttribute('aria-expanded')).toBe(false);
    expect(observed.at(-1)).toBe(body().firstElementChild);
    contentHeight = 1200;
    act(() => grow());
    expect(sheet().style.height).toBe('796px');
    observed.length = 0;
    await render();
    expect(observed).toEqual([]);
  });

  it.each([
    [true, false],
    [false, true],
  ])(
    'moves the view and not the sheet while zoomed in (a drawing: %s)',
    async (fitContent, moves) => {
      await render({ fitContent });
      Object.assign(viewport, { scale: 2 });
      const move = drag(body(), true);
      move('down', 0, 0);
      expect(move('move', 100, 20).defaultPrevented).toBe(moves);
      move('up', 100, 30);
      expect(onDismiss).toHaveBeenCalledTimes(moves ? 1 : 0);
    },
  );

  it('lets a mouse select its text, and a finger pull at it', async () => {
    await render();
    const text = document.createElement('p');
    text.dataset.sheetText = '';
    await act(async () => {
      body().append(text);
    });
    const mouse = drag(text);
    mouse('down', 0, 0);
    mouse('move', 100, 20);
    mouse('up', 100, 30);
    expect(onDismiss).not.toHaveBeenCalled();
    const finger = drag(text, true);
    finger('down', 0, 100);
    finger('move', 100, 120);
    finger('up', 100, 130);
    expect(onDismiss).toHaveBeenCalledOnce();
  });
});

describe('bottom sheet gestures', () => {
  it('keeps the handle tap eligible for a click on touch screens', async () => {
    await render();
    const down = new PointerEvent('pointerdown', {
      bubbles: true,
      cancelable: true,
      pointerType: 'touch',
    });
    handle().dispatchEvent(down);
    expect(down.defaultPrevented).toBe(false);
  });

  it('tracks the pointer, settles at the nearest stop and ignores the click after a drag', async () => {
    await render();
    const move = drag(handle());
    move('down', 200, 0);
    move('move', 195, 10);
    expect(sheet().style.height).toBe('557px');
    move('move', 50, 300);
    expect(sheet().style.height).toBe('707px');
    expect(sheet().hasAttribute('data-sheet-dragging')).toBe(true);
    move('up', 50, 500);
    act(() => {
      handle().dispatchEvent(
        new MouseEvent('click', { bubbles: true, detail: 1 }),
      );
    });
    expect(sheet().style.height).toBe('796px');
    expect(sheet().hasAttribute('data-sheet-dragging')).toBe(false);
    expect(sheet().hasAttribute('data-sheet-interacted')).toBe(true);
  });

  it('moves one stop at a time on a flick and ignores old velocity samples', async () => {
    await render();
    const move = drag(header());
    move('down', 50, 0);
    move('move', 20, 50);
    move('up', 20, 60);
    expect(sheet().style.height).toBe('796px');
    move('down', 50, 100);
    move('move', 100, 120);
    move('up', 100, 220);
    expect(sheet().style.height).toBe('796px');
    move('down', 50, 300);
    move('move', 100, 340);
    move('up', 100, 350);
    expect(sheet().style.height).toBe('557px');
    expect(onDismiss).not.toHaveBeenCalled();
    move('down', 50, 400);
    move('move', 100, 440);
    move('up', 100, 450);
    expect(onDismiss).toHaveBeenCalledOnce();
  });

  it('slides below the lowest stop and dismisses after a slow 40% pull', async () => {
    contentHeight = 300;
    await render();
    const move = drag(header());
    move('down', 0, 0);
    move('move', 119, 300);
    expect(sheet().style.height).toBe('300px');
    expect(sheet().style.transform).toBe('translateY(119px)');
    move('up', 119, 400);
    expect(onDismiss).not.toHaveBeenCalled();
    move('down', 0, 500);
    move('move', 120, 800);
    move('up', 120, 900);
    expect(onDismiss).toHaveBeenCalledOnce();
  });

  it('resists past full and bounces back when busy or cancelled', async () => {
    await render({ dismissible: false, longForm: true });
    const move = drag(header());
    move('down', 0, 0);
    move('move', -300, 30);
    expect(parseFloat(sheet().style.height)).toBeGreaterThan(796);
    expect(parseFloat(sheet().style.height)).toBeLessThan(836);
    move('cancel', -300, 40);
    expect(sheet().style.height).toBe('796px');
    expect(sheet().style.maxHeight).toBe('');
    move('down', 0, 100);
    move('move', 800, 140);
    expect(parseFloat(sheet().style.height)).toBeGreaterThan(756);
    move('up', 800, 150);
    expect(sheet().style.height).toBe('796px');
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it('leaves controls, sideways swipes and native scrolling alone', async () => {
    await render();
    const back = drag(header().querySelector('button')!);
    back('down', 0, 0);
    back('move', 100, 20);
    back('up', 100, 30);
    const move = drag(body(), true);
    move('down', 0, 50);
    expect(move('move', 100, 70, 200).defaultPrevented).toBe(false);
    move('up', 100, 80);
    move('down', 100, 100);
    expect(move('move', 0, 120).defaultPrevented).toBe(false);
    move('up', 0, 130);
    body().scrollTop = 10;
    move('down', 0, 150);
    body().scrollTop = 0;
    expect(move('move', 100, 170).defaultPrevented).toBe(false);
    move('up', 100, 180);
    expect(onDismiss).not.toHaveBeenCalled();
    expect(sheet().style.height).toBe('557px');
    move('down', 0, 200);
    expect(move('move', 100, 220).defaultPrevented).toBe(true);
    move('up', 100, 230);
    expect(onDismiss).toHaveBeenCalledOnce();
  });

  it('hands a downward pull to a scrolled outer area when the list is at the top', async () => {
    await render();
    const list = document.createElement('div');
    list.dataset.sheetScroll = '';
    await act(async () => {
      body().append(list);
    });
    body().scrollTop = 90;
    const move = drag(list, true);
    move('down', 0, 0);
    expect(move('move', 60, 30).defaultPrevented).toBe(false);
    move('up', 60, 50);
    expect(onDismiss).not.toHaveBeenCalled();
  });

  it('scrolls a list by mouse and cancels an interrupted drag', async () => {
    await render();
    const move = drag(body());
    const capture = vi.fn();
    body().setPointerCapture = capture;
    move('down', 100, 0);
    expect(capture).toHaveBeenCalledWith(1);
    move('move', 50, 20);
    move('up', 50, 50);
    expect(body().scrollTop).toBe(50);
    body().scrollTop = 0;
    move('down', 0, 100);
    move('move', 100, 150);
    act(() => {
      window.dispatchEvent(new Event('blur'));
    });
    expect(sheet().hasAttribute('data-sheet-dragging')).toBe(false);
    expect(sheet().style.transform).toBe('');
    expect(onDismiss).not.toHaveBeenCalled();
  });
});
