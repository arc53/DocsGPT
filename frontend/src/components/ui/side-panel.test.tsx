import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const media = { isMobile: false, isDesktop: true };
// Counts the panel's renders: it reads the media query once per render.
const mediaReads = { count: 0 };
vi.mock('../../hooks', () => ({
  useMediaQuery: () => {
    mediaReads.count += 1;
    return media;
  },
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import {
  PanelBody,
  PanelFooter,
  PanelHeader,
  SidePanel,
  type SidePanelProps,
} from './side-panel';
import { TooltipProvider } from './tooltip';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  Object.defineProperty(container, 'clientWidth', {
    value: 1200,
    configurable: true,
  });
  document.body.appendChild(container);
  root = createRoot(container);
  localStorage.clear();
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  media.isMobile = false;
  media.isDesktop = true;
});

const render = async (element: React.ReactElement) => {
  await act(async () =>
    root.render(<TooltipProvider>{element}</TooltipProvider>),
  );
};

const button = (label: string) =>
  document.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);

const aside = () =>
  document.querySelector<HTMLElement>('[data-slot="side-panel"]');

const click = async (el: HTMLElement | null) => {
  await act(async () => el!.click());
};

const panel = (
  props: Partial<SidePanelProps> = {},
  header: Partial<React.ComponentProps<typeof PanelHeader>> = {},
) => (
  <SidePanel
    open
    onOpenChange={() => undefined}
    aria-describedby={undefined}
    {...({
      surface: props.variant === 'docked' ? 'artifact' : undefined,
      ...props,
    } as object)}
  >
    <PanelHeader title="renewal-note.md" {...header} />
    <PanelBody>Body</PanelBody>
  </SidePanel>
);

describe('SidePanel variant="modal"', () => {
  it('is a right Sheet over the blurred scrim, named by its header', async () => {
    await render(panel());
    const content = document.querySelector<HTMLElement>(
      '[data-slot="sheet-content"]',
    )!;
    expect(content.dataset.side).toBe('right');
    expect(
      document.querySelector('[data-slot="sheet-overlay"]')!.className,
    ).toContain('backdrop-blur-xs');
    const labelledBy = content.getAttribute('aria-labelledby')!;
    expect(document.getElementById(labelledBy)?.textContent).toBe(
      'renewal-note.md',
    );
    expect(aside()).toBeNull();
  });

  it('draws one X, in the header row, that closes it', async () => {
    const onOpenChange = vi.fn();
    await render(panel({ onOpenChange }));
    const closes = document.querySelectorAll(
      'button[aria-label="sidePanel.close"]',
    );
    expect(closes).toHaveLength(1);
    expect(closes[0].closest('[data-slot="panel-header"]')).not.toBeNull();
    await click(button('sidePanel.close'));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  describe('Escape with the pointer on a button', () => {
    // Rests the pointer on the button, which opens its tooltip.
    const hover = async (el: HTMLElement | null) => {
      await act(async () => {
        const event = new MouseEvent('pointermove', { bubbles: true });
        Object.defineProperty(event, 'pointerType', { value: 'mouse' });
        el!.dispatchEvent(event);
      });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
      });
    };
    const pressEscape = async () => {
      await act(async () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
      });
    };
    const tooltip = () =>
      document.querySelector('[data-slot="tooltip-content"]');
    // Opened by the pointer: no focus moves in, so no tooltip opens on focus.
    const renderPanel = (
      onOpenChange: (open: boolean) => void,
      props: Partial<SidePanelProps> = {},
    ) =>
      render(
        <TooltipProvider delayDuration={0}>
          {panel(
            {
              onOpenChange,
              onOpenAutoFocus: (event) => event.preventDefault(),
              ...props,
            },
            { onBack: () => undefined },
          )}
        </TooltipProvider>,
      );

    it('closes the X tooltip and the panel in one press', async () => {
      const onOpenChange = vi.fn();
      await renderPanel(onOpenChange);
      await hover(button('sidePanel.close'));
      expect(tooltip()).not.toBeNull();
      await pressEscape();
      expect(onOpenChange).toHaveBeenCalledTimes(1);
      expect(onOpenChange).toHaveBeenCalledWith(false);
    });

    it('closes only the tooltip of another button inside', async () => {
      const onOpenChange = vi.fn();
      await renderPanel(onOpenChange);
      await hover(button('sidePanel.back'));
      expect(tooltip()).not.toBeNull();
      await pressEscape();
      expect(tooltip()).toBeNull();
      expect(onOpenChange).not.toHaveBeenCalled();
    });

    it('leaves a docked panel open, as Escape does without the tooltip', async () => {
      const onOpenChange = vi.fn();
      await renderPanel(onOpenChange, { variant: 'docked' });
      await hover(button('sidePanel.close'));
      expect(tooltip()).not.toBeNull();
      await pressEscape();
      expect(tooltip()).toBeNull();
      expect(onOpenChange).not.toHaveBeenCalled();
    });
  });

  it('draws the X as a 32 pill IconButton with a tooltip, like Back', async () => {
    await render(panel({}, { onBack: () => undefined }));
    const close = button('sidePanel.close')!;
    const back = button('sidePanel.back')!;
    expect(close.dataset.slot).toBe('tooltip-trigger');
    expect(close.dataset.shape).toBe('pill');
    expect(close.dataset.size).toBe('icon-sm');
    expect(close.dataset.size).toBe(back.dataset.size);
    expect(close.dataset.variant).toBe(back.dataset.variant);
  });

  // Live check: a Details panel opened from a ⋯ row lit its Settings pencil
  // (ring and tooltip), and Escape took two presses to close it.
  it('opens with focus on the panel, not on its first header action', async () => {
    await render(
      panel({}, { actions: <button aria-label="settings">Settings</button> }),
    );
    const content = document.querySelector<HTMLElement>(
      '[data-slot="sheet-content"]',
    )!;
    expect(document.activeElement).toBe(content);
    expect(document.activeElement).not.toBe(button('settings'));
  });

  it('never offers Expand, and its types refuse surface', async () => {
    await render(
      // @ts-expect-error surface is docked-only
      <SidePanel open onOpenChange={() => undefined} surface="artifact">
        <PanelHeader title="renewal-note.md" />
      </SidePanel>,
    );
    expect(button('sidePanel.expand')).toBeNull();
  });
});

describe('SidePanel variant="docked"', () => {
  it('sits in the page beside the content, with no scrim', async () => {
    await render(panel({ variant: 'docked' }));
    const el = aside()!;
    expect(el.tagName).toBe('ASIDE');
    expect(el.className.split(' ')).toEqual(
      expect.arrayContaining(['bg-background', 'border-l']),
    );
    // Above the app's floating top actions (Share, account), which it covers.
    expect(el.className.split(' ')).toEqual(
      expect.arrayContaining(['relative', 'z-20']),
    );
    expect(document.querySelector('[data-slot="sheet-overlay"]')).toBeNull();
    const labelledBy = el.getAttribute('aria-labelledby')!;
    expect(document.getElementById(labelledBy)?.textContent).toBe(
      'renewal-note.md',
    );
  });

  it('renders nothing while closed', async () => {
    await render(panel({ variant: 'docked', open: false }));
    expect(aside()).toBeNull();
  });

  it('closes from its X', async () => {
    const onOpenChange = vi.fn();
    await render(panel({ variant: 'docked', onOpenChange }));
    await click(button('sidePanel.close'));
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  // Live check [#16]: closing left focus on <body>.
  it('gives focus back to what opened it when it closes', async () => {
    const opener = document.createElement('button');
    document.body.appendChild(opener);
    try {
      opener.focus();
      await render(panel({ variant: 'docked', open: false }));
      await render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open
          onOpenChange={() => undefined}
        >
          <PanelHeader title="renewal-note.md" />
          <PanelBody>
            <input data-testid="field" />
          </PanelBody>
        </SidePanel>,
      );
      const field = document.querySelector<HTMLInputElement>(
        '[data-testid="field"]',
      )!;
      field.focus();
      expect(document.activeElement).toBe(field);
      await render(panel({ variant: 'docked', open: false }));
      expect(document.activeElement).toBe(opener);
    } finally {
      opener.remove();
    }
  });

  // Live check C07: a strip's Next opened it, then went away.
  it('focuses its fallback when what opened it is gone', async () => {
    const opener = document.createElement('button');
    const wand = document.createElement('button');
    document.body.append(opener, wand);
    try {
      opener.focus();
      await render(panel({ variant: 'docked', open: false }));
      await render(panel({ variant: 'docked', focusFallback: () => wand }));
      button('sidePanel.close')!.focus();
      opener.remove();
      await render(
        panel({ variant: 'docked', open: false, focusFallback: () => wand }),
      );
      expect(document.activeElement).toBe(wand);
    } finally {
      opener.remove();
      wand.remove();
    }
  });

  it('leaves focus alone on close when it is outside the panel', async () => {
    const opener = document.createElement('button');
    const elsewhere = document.createElement('input');
    document.body.append(opener, elsewhere);
    try {
      opener.focus();
      await render(panel({ variant: 'docked', open: false }));
      await render(panel({ variant: 'docked' }));
      elsewhere.focus();
      await render(panel({ variant: 'docked', open: false }));
      expect(document.activeElement).toBe(elsewhere);
    } finally {
      opener.remove();
      elsewhere.remove();
    }
  });

  it('defaults to 480px and refuses the modal-only wide size', async () => {
    await render(
      <SidePanel
        variant="docked"
        surface="artifact"
        open
        onOpenChange={() => undefined}
        // @ts-expect-error a docked panel has no size
        size="wide"
      >
        <PanelHeader title="renewal-note.md" />
      </SidePanel>,
    );
    const classes = aside()!.className.split(' ');
    expect(aside()!.dataset.width).toBe('480');
    expect(classes).not.toContain('w-[800px]');
  });

  it('grows in from the right edge without overflowing its host', async () => {
    await render(panel({ variant: 'docked' }));
    const classes = aside()!.className.split(' ');
    // Width, not a transform: an offscreen transform overflows the host,
    // which then scrolls sideways when the panel focuses a field.
    expect(classes).toContain('starting:w-0');
    expect(aside()!.querySelector('.overflow-clip')).not.toBeNull();
    expect(aside()!.className).not.toContain('slide-in');
    const content = aside()!.querySelector<HTMLElement>(
      '[data-slot="side-panel-content"]',
    )!;
    // The content keeps its width, pinned right, so it slides rather than
    // reflowing while the panel grows.
    expect(content.className.split(' ')).toEqual(
      expect.arrayContaining(['absolute', 'right-0', 'min-w-(--panel-width)']),
    );
  });

  describe('closing', () => {
    beforeEach(() => vi.useFakeTimers());
    afterEach(() => vi.useRealTimers());

    it('shrinks out, inert, then unmounts', async () => {
      await render(panel({ variant: 'docked' }));
      await render(panel({ variant: 'docked', open: false }));
      const el = aside()!;
      expect(el.dataset.state).toBe('closed');
      expect(el.className.split(' ')).toContain('w-0');
      expect(el.hasAttribute('inert')).toBe(true);
      await act(async () => vi.advanceTimersByTime(300));
      expect(aside()).toBeNull();
    });

    it('keeps its last content while it shrinks out', async () => {
      await render(panel({ variant: 'docked' }));
      await render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open={false}
          onOpenChange={() => {}}
        >
          {null}
        </SidePanel>,
      );
      expect(aside()!.textContent).toContain('renewal-note.md');
    });

    it('keeps the content it last showed open, not what it first opened with', async () => {
      await render(panel({ variant: 'docked' }));
      await render(panel({ variant: 'docked' }, { title: 'later-note.md' }));
      await render(
        <SidePanel
          variant="docked"
          surface="artifact"
          open={false}
          onOpenChange={() => {}}
        >
          {null}
        </SidePanel>,
      );
      expect(aside()!.textContent).toContain('later-note.md');
    });

    it('fills itself once grown in, so a narrow host never clips it', async () => {
      const content = () =>
        aside()!
          .querySelector<HTMLElement>('[data-slot="side-panel-content"]')!
          .className.split(' ');
      await render(panel({ variant: 'docked' }));
      // While it moves the content keeps the opening width and slides.
      expect(content()).toContain('min-w-(--panel-width)');
      await act(async () => vi.advanceTimersByTime(300));
      // At rest it is the panel's width: a host narrower than 480px, or the
      // panel's own border, would clip its left side.
      expect(content()).toContain('w-full');
      expect(content()).not.toContain('min-w-(--panel-width)');
      await render(panel({ variant: 'docked', open: false }));
      expect(content()).toContain('min-w-(--panel-width)');
    });

    it('tells the page once it has shrunk out', async () => {
      const onClosed = vi.fn();
      await render(panel({ variant: 'docked', onClosed }));
      await render(panel({ variant: 'docked', open: false, onClosed }));
      await act(async () => vi.advanceTimersByTime(200));
      // A page render mid-exit, with a new callback, doesn't restart it.
      const latest = vi.fn();
      await render(panel({ variant: 'docked', open: false, onClosed: latest }));
      await act(async () => vi.advanceTimersByTime(99));
      expect(latest).not.toHaveBeenCalled();
      await act(async () => vi.advanceTimersByTime(1));
      expect(aside()).toBeNull();
      expect(latest).toHaveBeenCalledTimes(1);
      expect(onClosed).not.toHaveBeenCalled();
    });

    it('unmounts without the shrink under reduced motion', async () => {
      vi.stubGlobal('matchMedia', (query: string) => ({
        matches: query === '(prefers-reduced-motion: reduce)',
      }));
      try {
        await render(panel({ variant: 'docked' }));
        await render(panel({ variant: 'docked', open: false }));
        await act(async () => vi.advanceTimersByTime(0));
        expect(aside()).toBeNull();
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('renders once per page render while open', async () => {
      // A new content element on every page render must not re-render the
      // panel a second time to remember it.
      await render(panel({ variant: 'docked' }));
      mediaReads.count = 0;
      await render(panel({ variant: 'docked' }));
      expect(mediaReads.count).toBe(1);
    });

    it('stays open when reopened mid-exit', async () => {
      await render(panel({ variant: 'docked' }));
      await render(panel({ variant: 'docked', open: false }));
      await render(panel({ variant: 'docked' }));
      await act(async () => vi.advanceTimersByTime(300));
      expect(aside()!.dataset.state).toBe('open');
      expect(aside()!.hasAttribute('inert')).toBe(false);
    });
  });

  describe('resizing', () => {
    const key = 'docsgpt-side-panel:artifact';
    const dock = (
      props: Pick<
        Partial<SidePanelProps>,
        'open' | 'surface' | 'startWidth' | 'atLeast'
      > = {},
    ) => render(panel({ variant: 'docked', ...props }));
    const edge = () =>
      container.querySelector<HTMLElement>('[aria-label="sidePanel.resize"]');
    const width = () => aside()!.style.getPropertyValue('--panel-width');
    const reserved = () => aside()!.style.getPropertyValue('--panel-space');
    const press = async (key: string, shiftKey = false) => {
      await act(async () => {
        edge()!.dispatchEvent(
          new KeyboardEvent('keydown', { bubbles: true, key, shiftKey }),
        );
      });
    };
    const reset = () =>
      act(async () => {
        edge()!.dispatchEvent(new MouseEvent('dblclick', { bubbles: true }));
      });
    const drag = async (type: string, clientX: number, pointerId = 1) => {
      await act(async () => {
        edge()!.dispatchEvent(
          new PointerEvent(type, { bubbles: true, pointerId, clientX }),
        );
      });
    };

    it('lets the separator resize with the keyboard and resets on double-click', async () => {
      await dock();
      expect(edge()!.getAttribute('role')).toBe('separator');
      expect(edge()!.getAttribute('aria-orientation')).toBe('vertical');
      expect(edge()!.getAttribute('aria-controls')).toBe(aside()!.id);
      expect(edge()!.getAttribute('aria-valuemin')).toBe('360');
      expect(edge()!.getAttribute('aria-valuemax')).toBe('800');
      expect(edge()!.getAttribute('aria-valuenow')).toBe('480');
      await press('ArrowLeft');
      expect(width()).toBe('496px');
      await press('ArrowRight', true);
      expect(width()).toBe('432px');
      await press('Home');
      expect(width()).toBe('360px');
      await press('End');
      expect(width()).toBe('800px');
      await reset();
      expect(width()).toBe('480px');
      expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
        w: 'start',
        full: false,
      });
    });

    it('expands over the page, then returns to the last free width', async () => {
      const show = (open: boolean) =>
        render(
          <>
            <main />
            {panel({ variant: 'docked', open })}
          </>,
        );
      await show(true);
      await press('ArrowLeft', true);
      edge()!.focus();
      await press('Enter');
      expect(aside()!.dataset.width).toBe('full');
      expect(width()).toBe('1200px');
      expect(reserved()).toBe('544px');
      expect(container.querySelector('main')!.inert).toBe(true);
      expect(edge()).toBeNull();
      expect(document.activeElement).toBe(button('sidePanel.collapse'));
      await click(button('sidePanel.collapse'));
      expect(width()).toBe('544px');
      expect(container.querySelector('main')!.inert).toBe(false);
      await click(button('sidePanel.expand'));
      expect(aside()!.dataset.width).toBe('full');
      expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
        w: 544,
        full: true,
      });
      await show(false);
      expect(container.querySelector('main')!.inert).toBe(false);
    });

    it('tracks a single pointer, clamps at min and saves only on release', async () => {
      await dock();
      const released = vi.fn(reserved);
      container.addEventListener('panelresizeend', released);
      await drag('pointerdown', 720);
      expect(container.hasAttribute('data-resizing-panel')).toBe(true);
      expect(
        container.querySelector<HTMLElement>(
          '[data-slot="panel-resize-cover"]',
        )!.hidden,
      ).toBe(false);
      mediaReads.count = 0;
      await drag('pointermove', 1060);
      expect(width()).toBe('360px');
      await drag('pointermove', 600);
      expect(width()).toBe('600px');
      expect(reserved()).toBe('600px');
      await drag('pointerup', 800, 2);
      expect(mediaReads.count).toBe(0);
      expect(localStorage.getItem(key)).toBeNull();
      await drag('pointerup', 580);
      expect(width()).toBe('620px');
      expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
        w: 620,
        full: false,
      });
      expect(container.hasAttribute('data-resizing-panel')).toBe(false);
      expect(
        container.querySelector<HTMLElement>(
          '[data-slot="panel-resize-cover"]',
        )!.hidden,
      ).toBe(true);
      expect(released).toHaveBeenCalledTimes(1);
      expect(released).toHaveReturnedWith('620px');
    });

    it('keeps focus and the saved width on a click mid-open', async () => {
      await dock();
      const close = button('sidePanel.close')!;
      close.focus();
      vi.spyOn(aside()!, 'getBoundingClientRect').mockReturnValue(
        new DOMRect(0, 0, 180, 600),
      );
      await drag('pointerdown', 1020);
      await drag('pointerup', 1020);
      expect(document.activeElement).toBe(close);
      expect(width()).toBe('480px');
      expect(localStorage.getItem(key)).toBeNull();
    });

    it('resists past max, snaps after 96px and reverses after 32px in one drag', async () => {
      await dock();
      await drag('pointerdown', 720);
      await drag('pointermove', 305);
      expect(parseFloat(width())).toBeCloseTo(815, 0);
      expect(reserved()).toBe('800px');
      await drag('pointermove', 304);
      expect(width()).toBe('1200px');
      expect(reserved()).toBe('800px');
      await drag('pointermove', 335);
      expect(width()).toBe('1200px');
      await drag('pointermove', 336);
      expect(parseFloat(width())).toBeLessThan(815);
      expect(localStorage.getItem(key)).toBeNull();
      await drag('pointerup', 320);
      expect(width()).toBe('800px');
      expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
        w: 800,
        full: false,
      });
    });

    it.each(['resize', 'body', 'close'])(
      'keeps focus in the panel when a drag snaps to full from %s',
      async (from) => {
        await dock();
        const close = button('sidePanel.close')!;
        if (from === 'resize') edge()!.focus();
        if (from === 'close') close.focus();

        await drag('pointerdown', 720);
        await drag('pointermove', 300);
        await drag('pointerup', 300);
        expect(edge()).toBeNull();
        expect(document.activeElement).toBe(from === 'close' ? close : aside());
      },
    );

    it('restores max after a drag to full and remembers the result per surface', async () => {
      await dock();
      await drag('pointerdown', 720);
      await drag('pointerup', 300);
      expect(edge()).toBeNull();
      expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
        w: 800,
        full: true,
      });
      await dock({ surface: 'drafter' });
      expect(width()).toBe('480px');
      await dock();
      expect(width()).toBe('1200px');
      await click(button('sidePanel.collapse'));
      expect(width()).toBe('800px');
    });

    it.each(['pointercancel', 'lostpointercapture'])(
      'cancels a resize on %s',
      async (type) => {
        await dock();
        await drag('pointerdown', 720);
        await drag('pointermove', 300);
        await drag(type, 300);
        expect(width()).toBe('480px');
        expect(container.hasAttribute('data-resizing-panel')).toBe(false);
        expect(localStorage.getItem(key)).toBeNull();
      },
    );

    it('removes the cover and clears the host on close during a drag', async () => {
      await dock();
      await drag('pointerdown', 720);
      await drag('pointermove', 450);
      await dock({ open: false });
      expect(container.hasAttribute('data-resizing-panel')).toBe(false);
      expect(localStorage.getItem(key)).toBeNull();
    });

    const mockHostResize = () => {
      let resize!: () => void;
      vi.stubGlobal(
        'ResizeObserver',
        class {
          observe: (target: Element) => void;
          constructor(callback: () => void) {
            this.observe = (target) => {
              if (target === container) resize = callback;
            };
          }
          disconnect() {}
          unobserve() {}
        },
      );
      return async (value: number) => {
        Object.defineProperty(container, 'clientWidth', { value });
        await act(async () => resize());
      };
    };

    it.each(['resize', 'expand', 'collapse', 'close'])(
      'moves focus only if the focused %s control disappears below 760px',
      async (control) => {
        const setHost = mockHostResize();
        try {
          await render(
            <>
              <main />
              {panel({ variant: 'docked' })}
            </>,
          );
          await setHost(760);
          if (control === 'collapse') await click(button('sidePanel.expand'));
          const target =
            control === 'resize' ? edge()! : button(`sidePanel.${control}`)!;
          await act(async () => target.focus());
          expect(document.activeElement).toBe(target);
          await setHost(759);
          expect(document.activeElement).toBe(
            control === 'close' ? target : aside(),
          );
        } finally {
          vi.unstubAllGlobals();
        }
      },
    );

    it('temporarily clamps the remembered width and forces full below 760px', async () => {
      const setHost = mockHostResize();
      try {
        localStorage.setItem(key, JSON.stringify({ w: 750, full: false }));
        await dock();
        await setHost(900);
        expect(width()).toBe('500px');
        await setHost(760);
        expect(width()).toBe('360px');
        expect(edge()).not.toBeNull();
        await setHost(759);
        expect(width()).toBe('759px');
        expect(reserved()).toBe('0px');
        expect(edge()).toBeNull();
        expect(button('sidePanel.expand')).toBeNull();
        expect(button('sidePanel.collapse')).toBeNull();
        await setHost(1200);
        expect(width()).toBe('750px');
        expect(JSON.parse(localStorage.getItem(key)!)).toEqual({
          w: 750,
          full: false,
        });
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('preserves the saved width when a drag cannot move past the subview minimum', async () => {
      const saved = JSON.stringify({ w: 480, full: false });
      localStorage.setItem(key, saved);
      await dock({ atLeast: 'half' });
      expect(width()).toBe('600px');
      await drag('pointerdown', 600);
      await drag('pointermove', 601);
      await drag('pointerup', 601);
      expect(container.hasAttribute('data-resizing-panel')).toBe(false);
      expect(localStorage.getItem(key)).toBe(saved);
      await dock();
      expect(width()).toBe('480px');
    });

    it('uses the half floor only for the current subview', async () => {
      await dock({ atLeast: 'half' });
      expect(width()).toBe('600px');
      expect(edge()!.getAttribute('aria-valuemin')).toBe('600');
      expect(localStorage.getItem(key)).toBeNull();
      await click(button('sidePanel.expand'));
      await click(button('sidePanel.collapse'));
      expect(width()).toBe('600px');
      await dock();
      expect(width()).toBe('480px');
    });

    describe('startWidth="half"', () => {
      const files = { surface: 'file', startWidth: 'half' } as const;
      const fileKey = 'docsgpt-side-panel:file';

      it('opens at half of the host, 480px or more when there is room', async () => {
        const setHost = mockHostResize();
        try {
          await dock(files);
          expect(width()).toBe('600px');
          await setHost(1101);
          expect(width()).toBe('551px');
          await setHost(900);
          expect(width()).toBe('480px');
          // The page keeps its 400px.
          await setHost(800);
          expect(width()).toBe('400px');
          await setHost(759);
          expect(width()).toBe('759px');
          expect(edge()).toBeNull();
          await setHost(1400);
          expect(width()).toBe('700px');
          // Following the host is no choice of the reader's.
          expect(localStorage.getItem(fileKey)).toBeNull();
        } finally {
          vi.unstubAllGlobals();
        }
      });

      // Live check: with its transition restarted on every step, the panel
      // stood still until the sidebar had closed, and only then grew.
      it('follows the host at once, and eases into any other width', async () => {
        const setHost = mockHostResize();
        // The transition in force each time the panel's width is laid out.
        const laidOut: string[] = [];
        vi.spyOn(
          HTMLElement.prototype,
          'offsetWidth',
          'get',
        ).mockImplementation(function (this: HTMLElement) {
          if (this === aside()) laidOut.push(this.style.transition);
          return 0;
        });
        vi.useFakeTimers();
        try {
          await dock(files);
          // It is still growing in: the host's size must not cut that short.
          await setHost(1300);
          expect(laidOut).toEqual([]);
          await act(async () => vi.advanceTimersByTime(300));
          await setHost(1400);
          expect(width()).toBe('700px');
          expect(laidOut).toEqual(['none']);
          expect(aside()!.style.transition).toBe('');
          await dock();
          expect(width()).toBe('480px');
          expect(laidOut).toHaveLength(1);
        } finally {
          vi.useRealTimers();
          vi.restoreAllMocks();
          vi.unstubAllGlobals();
        }
      });

      it('keeps a dragged width in pixels, for its own surface', async () => {
        const setHost = mockHostResize();
        try {
          await dock(files);
          await drag('pointerdown', 600);
          await drag('pointerup', 550);
          expect(width()).toBe('650px');
          await setHost(1400);
          expect(width()).toBe('650px');
          expect(JSON.parse(localStorage.getItem(fileKey)!)).toEqual({
            w: 650,
            full: false,
          });
          await dock();
          expect(width()).toBe('480px');
          await dock(files);
          expect(width()).toBe('650px');
        } finally {
          vi.unstubAllGlobals();
        }
      });

      it('goes back to half on a double-click, and follows the host again', async () => {
        const setHost = mockHostResize();
        try {
          localStorage.setItem(
            fileKey,
            JSON.stringify({ w: 650, full: false }),
          );
          await dock(files);
          expect(width()).toBe('650px');
          await reset();
          expect(width()).toBe('600px');
          await setHost(1400);
          expect(width()).toBe('700px');
          await dock({ ...files, open: false });
          await dock(files);
          expect(width()).toBe('700px');
        } finally {
          vi.unstubAllGlobals();
        }
      });

      it('comes back from Expand to half, not to the pixels it had', async () => {
        const setHost = mockHostResize();
        try {
          await dock(files);
          await click(button('sidePanel.expand'));
          await dock({ ...files, open: false });
          await dock(files);
          expect(aside()!.dataset.width).toBe('full');
          await setHost(1400);
          await click(button('sidePanel.collapse'));
          expect(width()).toBe('700px');
        } finally {
          vi.unstubAllGlobals();
        }
      });
    });

    it.each([
      ['compact', '480px'],
      ['half', '600px'],
      ['full', '1200px'],
      ['invalid', '480px'],
      ['{"w":"oops","full":true}', '480px'],
    ])('reads old or invalid storage (%s)', async (value, expected) => {
      localStorage.setItem(key, value);
      await dock();
      expect(width()).toBe(expected);
    });

    it('collapses an old full preference to the start width', async () => {
      localStorage.setItem(key, 'full');
      await dock();
      await click(button('sidePanel.collapse'));
      expect(width()).toBe('480px');
    });

    it('keeps the current width if storage becomes unavailable on reopen', async () => {
      await dock();
      await press('ArrowLeft');
      await dock({ open: false });
      vi.stubGlobal('localStorage', undefined);
      try {
        await dock();
        expect(width()).toBe('496px');
      } finally {
        vi.unstubAllGlobals();
      }
    });

    it('still resizes when storage is blocked', async () => {
      const surface = 'blocked-storage';
      vi.stubGlobal('localStorage', {
        getItem: () => {
          throw new Error('blocked');
        },
        setItem: () => {
          throw new Error('blocked');
        },
      });
      try {
        await dock({ surface });
        expect(width()).toBe('480px');
        await press('ArrowLeft');
        expect(width()).toBe('496px');
        await dock({ surface, open: false });
        await dock({ surface });
        expect(width()).toBe('496px');
      } finally {
        vi.unstubAllGlobals();
      }
    });
  });

  it('is a full-width right sheet on a phone', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    await render(panel({ variant: 'docked', surface: 'artifact' }));
    expect(aside()).toBeNull();
    const content = document.querySelector<HTMLElement>(
      '[data-slot="sheet-content"]',
    )!;
    expect(content.dataset.side).toBe('right');
    expect(content.className.split(' ')).toContain('w-full');
    expect(button('sidePanel.expand')).toBeNull();
  });

  it('opens on a phone without a focus ring on its first control', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    await render(panel({ variant: 'docked' }));
    expect(document.activeElement).not.toBe(button('sidePanel.close'));
  });

  // Live check: focus stayed on the wand behind the sheet (an aria-hidden
  // page), or on <body> when the sheet came back.
  it('takes focus on the sheet itself on a phone', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    const wand = document.createElement('button');
    document.body.appendChild(wand);
    try {
      wand.focus();
      await render(panel({ variant: 'docked' }));
      const content = document.querySelector<HTMLElement>(
        '[data-slot="sheet-content"]',
      )!;
      expect(document.activeElement).toBe(content);
    } finally {
      wand.remove();
    }
  });

  // Live check: the sheet the page brought back after the last one-by-one
  // choice had no opener, so closing it dropped focus to <body>.
  it('gives focus to its fallback on a phone when nothing opened it', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    const wand = document.createElement('button');
    document.body.appendChild(wand);
    try {
      (document.activeElement as HTMLElement | null)?.blur();
      await render(panel({ variant: 'docked', focusFallback: () => wand }));
      await render(
        panel({ variant: 'docked', open: false, focusFallback: () => wand }),
      );
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
      });
      expect(document.activeElement).toBe(wand);
    } finally {
      wand.remove();
    }
  });

  it('leaves focus on a control inside that took it as the sheet opened', async () => {
    media.isMobile = true;
    media.isDesktop = false;
    await render(
      <SidePanel
        variant="docked"
        surface="artifact"
        open
        onOpenChange={() => undefined}
      >
        <PanelHeader title="renewal-note.md" />
        <PanelBody>
          <input data-testid="field" autoFocus />
        </PanelBody>
      </SidePanel>,
    );
    expect(document.activeElement).toBe(
      document.querySelector('[data-testid="field"]'),
    );
  });
});

describe('PanelHeader', () => {
  it('moves metadata below the title and controls in a narrow panel', async () => {
    await render(
      panel(
        { variant: 'docked' },
        { metadata: 'Mögliche Übereinstimmung', onBack: vi.fn() },
      ),
    );
    const header = document.querySelector('[data-slot="panel-header"]')!;
    const meta = header.querySelector('[data-slot="panel-metadata"]')!;
    expect(header.className.split(' ')).toContain('@container');
    expect(meta.parentElement!.className.split(' ')).toContain('flex-wrap');
    expect(meta.className.split(' ')).toEqual(
      expect.arrayContaining(['@max-sm:order-last', '@max-sm:basis-full']),
    );
    expect(header.querySelectorAll('button')).toHaveLength(3);
  });

  it('puts leading, actions and a Back button in the one row', async () => {
    const onBack = vi.fn();
    await render(
      panel(
        { variant: 'docked' },
        {
          description: 'Note · updated just now',
          leading: <span data-testid="tile" />,
          actions: <button type="button">Download</button>,
          onBack,
        },
      ),
    );
    const header = document.querySelector('[data-slot="panel-header"]')!;
    expect(header.querySelector('[data-testid="tile"]')).not.toBeNull();
    expect(header.textContent).toContain('Note · updated just now');
    expect(header.textContent).toContain('Download');
    await click(button('sidePanel.back'));
    expect(onBack).toHaveBeenCalled();
  });

  it('is followed by a separator and never scrolls with the body', async () => {
    await render(panel({ variant: 'docked' }));
    const header = document.querySelector('[data-slot="panel-header"]')!;
    expect(header.className.split(' ')).toContain('shrink-0');
    expect(header.nextElementSibling?.getAttribute('data-slot')).toBe(
      'separator',
    );
    const body = document.querySelector('[data-slot="panel-body"]')!;
    expect(body.className.split(' ')).toEqual(
      expect.arrayContaining([
        'min-h-0',
        'flex-1',
        'overflow-y-auto',
        'flex-col',
        'gap-6',
      ]),
    );
  });
});

describe('PanelBody scroll={false}', () => {
  it('lets the content own its scroller', async () => {
    await render(
      <SidePanel
        open
        onOpenChange={() => undefined}
        variant="docked"
        surface="artifact"
      >
        <PanelHeader title="Artifact" />
        <PanelBody scroll={false}>Body</PanelBody>
      </SidePanel>,
    );
    const body = document.querySelector('[data-slot="panel-body"]')!;
    expect(body.className.split(' ')).toContain('overflow-hidden');
    expect(body.className.split(' ')).not.toContain('overflow-y-auto');
  });
});

describe('PanelFooter', () => {
  it('wraps long localized actions and keeps them right-aligned', async () => {
    await render(
      <SidePanel
        open
        onOpenChange={() => undefined}
        variant="docked"
        surface="artifact"
      >
        <PanelHeader title="Details" />
        <PanelBody>Body</PanelBody>
        <PanelFooter>
          <button type="button">Ouvrir le lien</button>
          <button type="button">Ouvrir dans Connaissances</button>
        </PanelFooter>
      </SidePanel>,
    );
    const footer = document.querySelector('[data-slot="panel-footer"]')!;
    expect(footer.previousElementSibling?.getAttribute('data-slot')).toBe(
      'separator',
    );
    expect(footer.className.split(' ')).toEqual(
      expect.arrayContaining(['flex-wrap', 'justify-end', 'px-6', 'py-4']),
    );
  });
});
