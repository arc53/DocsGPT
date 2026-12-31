import type * as React from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Tooltip, TooltipContent, TooltipTrigger } from './tooltip';

// Radix keeps collisionPadding off the DOM, so the real Content is wrapped to
// record the props it gets; it still renders as before for the other tests.
const contentProps = vi.hoisted(() => [] as { collisionPadding?: unknown }[]);
vi.mock('radix-ui', async (importOriginal) => {
  const actual = await importOriginal<typeof import('radix-ui')>();
  const { createElement } = await import('react');
  const RealContent = actual.Tooltip.Content;
  const Content = (props: React.ComponentProps<typeof RealContent>) => {
    contentProps.push(props);
    return createElement(RealContent, props);
  };
  return { ...actual, Tooltip: { ...actual.Tooltip, Content } };
});

describe('Tooltip', () => {
  it('renders its trigger without needing an app-level provider', () => {
    const html = renderToStaticMarkup(
      <Tooltip>
        <TooltipTrigger asChild>
          <button type="button">Delete</button>
        </TooltipTrigger>
        <TooltipContent>Delete this source</TooltipContent>
      </Tooltip>,
    );
    expect(html).toContain('data-slot="tooltip-trigger"');
    expect(html).toContain('Delete');
  });
});

describe('Tooltip timing', () => {
  it('opens after 400ms', async () => {
    const { TOOLTIP_DELAY_MS } = await import('./tooltip');
    expect(TOOLTIP_DELAY_MS).toBe(400);
  });

  it('renders inside an app-level provider without adding its own', async () => {
    const { TooltipProvider } = await import('./tooltip');
    const html = renderToStaticMarkup(
      <TooltipProvider>
        <Tooltip>
          <TooltipTrigger asChild>
            <button type="button">Copy</button>
          </TooltipTrigger>
          <TooltipContent>Copy</TooltipContent>
        </Tooltip>
      </TooltipProvider>,
    );
    expect(html).toContain('data-slot="tooltip-trigger"');
  });
});

describe('Tooltip wrapping', () => {
  it('fills its box before wrapping instead of balancing the lines', async () => {
    const { act } = await import('react');
    const { createRoot } = await import('react-dom/client');
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () =>
      root.render(
        <Tooltip open>
          <TooltipTrigger asChild>
            <button type="button">Hover</button>
          </TooltipTrigger>
          <TooltipContent>
            A reason long enough to wrap onto a second line of the tooltip
          </TooltipContent>
        </Tooltip>,
      ),
    );
    const content = document.body.querySelector(
      '[data-slot="tooltip-content"]',
    )!;
    // text-balance evens the lines out but leaves the box at max-w-xs, so a
    // two-line tooltip used half its width; pretty fills each line first.
    expect(content.className).toContain('text-pretty');
    expect(content.className).toContain(
      '--radix-tooltip-content-available-width',
    );
    expect(content.className).not.toContain('text-balance');
    await act(async () => root.unmount());
    host.remove();
  });
});

describe('Tooltip on focus', () => {
  async function focusTrigger(visible: boolean) {
    const { act } = await import('react');
    const { createRoot } = await import('react-dom/client');
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () =>
      root.render(
        <Tooltip>
          <TooltipTrigger asChild>
            <button type="button">Resume</button>
          </TooltipTrigger>
          <TooltipContent>Resume drafting</TooltipContent>
        </Tooltip>,
      ),
    );
    const button = host.querySelector('button')!;
    const matches = button.matches.bind(button);
    Object.defineProperty(button, 'matches', {
      value: (selector: string) =>
        selector === ':focus-visible' ? visible : matches(selector),
    });
    await act(async () => button.focus());
    const state = button.getAttribute('data-state');
    await act(async () => root.unmount());
    host.remove();
    return state;
  }

  it('opens when the keyboard brings focus to its trigger', async () => {
    expect(await focusTrigger(true)).not.toBe('closed');
  });

  it('stays closed when focus returns to its trigger after a tap or click', async () => {
    // A sheet closing on a phone hands focus back to the button that opened it.
    expect(await focusTrigger(false)).toBe('closed');
  });

  // A trigger that wraps the focusable control (a switch or radio, whose own
  // data-state the trigger would overwrite): focus lands on the child, and
  // the wrapper never matches :focus-visible itself.
  async function focusWrappedChild(visible: boolean) {
    const { act } = await import('react');
    const { createRoot } = await import('react-dom/client');
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () =>
      root.render(
        <Tooltip>
          <TooltipTrigger asChild>
            <span>
              <button type="button">Use in my chats</button>
            </span>
          </TooltipTrigger>
          <TooltipContent>In chats: on</TooltipContent>
        </Tooltip>,
      ),
    );
    const wrapper = host.querySelector('[data-slot="tooltip-trigger"]')!;
    const button = host.querySelector('button')!;
    const matches = button.matches.bind(button);
    Object.defineProperty(button, 'matches', {
      value: (selector: string) =>
        selector === ':focus-visible' ? visible : matches(selector),
    });
    await act(async () => button.focus());
    const state = wrapper.getAttribute('data-state');
    await act(async () => root.unmount());
    host.remove();
    return state;
  }

  it('opens when the keyboard focuses a control its trigger wraps', async () => {
    expect(await focusWrappedChild(true)).not.toBe('closed');
  });

  it('stays closed when focus returns to a wrapped control after a tap', async () => {
    expect(await focusWrappedChild(false)).toBe('closed');
  });
});

describe('Tooltip on tap', () => {
  type Mounted = Awaited<ReturnType<typeof mount>>;

  async function mount(
    props: Partial<React.ComponentProps<typeof Tooltip>> = {},
  ) {
    const { act } = await import('react');
    const { createRoot } = await import('react-dom/client');
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    const render = (next: Partial<React.ComponentProps<typeof Tooltip>>) =>
      act(async () =>
        root.render(
          <>
            <Tooltip {...next}>
              <TooltipTrigger asChild>
                <span tabIndex={0}>Paused</span>
              </TooltipTrigger>
              <TooltipContent>Paused after 3 failed runs</TooltipContent>
            </Tooltip>
            <p>Elsewhere</p>
          </>,
        ),
      );
    await render(props);
    const trigger = host.querySelector<HTMLElement>(
      '[data-slot="tooltip-trigger"]',
    )!;
    const outside = host.querySelector('p')!;
    return {
      act,
      trigger,
      outside,
      render,
      isOpen: () =>
        document.querySelector('[data-slot="tooltip-content"]') !== null,
      async cleanup() {
        await act(async () => root.unmount());
        host.remove();
      },
    };
  }

  /** A tap: down, up and the click the browser fires after them. */
  async function tap(
    { act }: Mounted,
    target: Element,
    pointerType: 'touch' | 'pen' | 'mouse' = 'touch',
  ) {
    await act(async () => {
      target.dispatchEvent(
        new PointerEvent('pointerdown', {
          bubbles: true,
          cancelable: true,
          pointerType,
          button: 0,
        }),
      );
      target.dispatchEvent(
        new PointerEvent('pointerup', {
          bubbles: true,
          cancelable: true,
          pointerType,
          button: 0,
        }),
      );
      target.dispatchEvent(
        new MouseEvent('click', { bubbles: true, cancelable: true }),
      );
    });
    // The outside-tap listener arms on the next tick after opening.
    await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));
  }

  let t: Mounted | undefined;
  afterEach(async () => {
    await t?.cleanup();
    t = undefined;
  });

  it('opens on a touch tap, and a second tap closes it', async () => {
    t = await mount({ openOnTap: true });
    await tap(t, t.trigger);
    expect(t.isOpen()).toBe(true);
    await tap(t, t.trigger);
    expect(t.isOpen()).toBe(false);
  });

  it('opens on a pen tap, and a second tap closes it', async () => {
    t = await mount({ openOnTap: true });
    await tap(t, t.trigger, 'pen');
    expect(t.isOpen()).toBe(true);
    await tap(t, t.trigger, 'pen');
    expect(t.isOpen()).toBe(false);
  });

  it('closes on a tap outside', async () => {
    t = await mount({ openOnTap: true });
    await tap(t, t.trigger);
    expect(t.isOpen()).toBe(true);
    await tap(t, t.outside);
    expect(t.isOpen()).toBe(false);
  });

  it('closes on Escape', async () => {
    t = await mount({ openOnTap: true });
    await tap(t, t.trigger);
    expect(t.isOpen()).toBe(true);
    await t.act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    expect(t.isOpen()).toBe(false);
  });

  it('closes on a scroll', async () => {
    t = await mount({ openOnTap: true });
    await tap(t, t.trigger);
    expect(t.isOpen()).toBe(true);
    await t.act(async () => {
      document.dispatchEvent(new Event('scroll'));
    });
    expect(t.isOpen()).toBe(false);
  });

  it('a mouse click does not toggle it', async () => {
    t = await mount({ openOnTap: true });
    await tap(t, t.trigger, 'mouse');
    expect(t.isOpen()).toBe(false);
  });

  it('ignores taps without openOnTap', async () => {
    t = await mount();
    await tap(t, t.trigger);
    expect(t.isOpen()).toBe(false);
  });

  it('a tap tells a caller that controls it, and follows its open', async () => {
    const onOpenChange = vi.fn();
    t = await mount({ openOnTap: true, open: false, onOpenChange });
    await tap(t, t.trigger);
    expect(onOpenChange).toHaveBeenLastCalledWith(true);
    expect(t.isOpen()).toBe(false);
    await t.render({ openOnTap: true, open: true, onOpenChange });
    expect(t.isOpen()).toBe(true);
    await tap(t, t.trigger);
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
  });
});

describe('Tooltip near the screen edge', () => {
  async function paddingOf(content: React.ReactElement) {
    const { act } = await import('react');
    const { createRoot } = await import('react-dom/client');
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    contentProps.length = 0;
    await act(async () =>
      root.render(
        <Tooltip open>
          <TooltipTrigger asChild>
            <button type="button">Hover</button>
          </TooltipTrigger>
          {content}
        </Tooltip>,
      ),
    );
    const padding = contentProps.at(-1)?.collisionPadding;
    await act(async () => root.unmount());
    host.remove();
    return padding;
  }

  it('keeps 8px from the screen edge', async () => {
    expect(await paddingOf(<TooltipContent>Hint</TooltipContent>)).toBe(8);
  });

  it('takes a caller padding instead', async () => {
    expect(
      await paddingOf(
        <TooltipContent collisionPadding={16}>Hint</TooltipContent>,
      ),
    ).toBe(16);
  });
});
