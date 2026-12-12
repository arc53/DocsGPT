import { act, createRef, useState } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import * as sheetModule from './sheet';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from './dropdown-menu';
import { Sheet, SheetContent, SheetTitle, SheetTrigger } from './sheet';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const render = async (element: React.ReactElement) => {
  await act(async () => root.render(element));
};

const content = () =>
  document.querySelector<HTMLElement>('[data-slot="sheet-content"]')!;

describe('SheetContent side="bottom"', () => {
  it('is a card-coloured sheet with a rounded top that clears the home indicator', async () => {
    await render(
      <Sheet open>
        <SheetContent
          side="bottom"
          title="Tools"
          aria-describedby={undefined}
        />
      </Sheet>,
    );
    const classes = content().className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining([
        'bottom-sheet',
        'bg-card',
        'rounded-t-2xl',
        'max-h-sheet',
        'pb-safe-0',
      ]),
    );
    expect(classes).not.toContain('bg-background');
    expect(classes).not.toContain('border-t');
    expect(content().dataset.side).toBe('bottom');
    expect(document.querySelector('.bottom-sheet-overlay')).not.toBeNull();
  });

  it('draws a drag target without a tab stop when there is only one height', async () => {
    await render(
      <Sheet open>
        <SheetContent
          side="bottom"
          handle
          title="Tools"
          aria-describedby={undefined}
        >
          <p>Body</p>
        </SheetContent>
      </Sheet>,
    );
    const handle = content().querySelector('[data-slot="sheet-handle"]');
    expect(handle).not.toBeNull();
    expect(handle!.getAttribute('aria-hidden')).toBe('true');
    expect(handle!.hasAttribute('data-sheet-drag')).toBe(true);
    // The sr-only title comes first; the handle is the first visible child.
    const visible = Array.from(content().children).filter(
      (el) => !el.classList.contains('sr-only'),
    );
    expect(visible[0]).toBe(handle);
  });

  it('offers an accessible toggle between stops and forwards the content ref', async () => {
    vi.stubGlobal('innerHeight', 844);
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(
      1200,
    );
    const ref = createRef<HTMLDivElement>();
    await render(
      <Sheet open>
        <SheetContent
          ref={ref}
          side="bottom"
          handle
          title="Tools"
          aria-describedby={undefined}
        >
          <div data-sheet-scroll>Tools list</div>
        </SheetContent>
      </Sheet>,
    );
    expect(ref.current).toBe(content());
    const handle = content().querySelector<HTMLButtonElement>(
      'button[data-sheet-drag]',
    )!;
    expect(handle).not.toBeNull();
    expect(handle.tabIndex).toBe(0);
    expect(handle.classList.contains('h-11')).toBe(true);
    expect(handle.getAttribute('aria-label')).toBe('sidePanel.expand');
    expect(handle.getAttribute('aria-expanded')).toBe('false');
    await act(async () => handle.click());
    expect(handle.getAttribute('aria-label')).toBe('sidePanel.collapse');
    expect(handle.getAttribute('aria-expanded')).toBe('true');
  });

  it('has no handle by default', async () => {
    await render(
      <Sheet open>
        <SheetContent
          side="bottom"
          title="Tools"
          aria-describedby={undefined}
        />
      </Sheet>,
    );
    expect(content().querySelector('[data-slot="sheet-handle"]')).toBeNull();
  });

  it('uses the same change callback as Radix on a downward swipe', async () => {
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(320);
    const change = vi.fn();
    await render(
      <Sheet defaultOpen onOpenChange={change}>
        <SheetContent
          side="bottom"
          handle
          title="Tools"
          aria-describedby={undefined}
        />
      </Sheet>,
    );
    const handle = content().querySelector('[data-sheet-drag]')!;
    await act(async () => {
      for (const [type, y] of [
        ['pointerdown', 0],
        ['pointermove', 200],
        ['pointerup', 200],
      ] as const) {
        handle.dispatchEvent(
          new PointerEvent(type, { bubbles: true, clientY: y, button: 0 }),
        );
      }
    });
    expect(change).toHaveBeenCalledExactlyOnceWith(false);
    expect(content()).toBeNull();
  });

  it('leaves the side sheets on the page background with their border', async () => {
    await render(
      <Sheet open>
        <SheetContent side="right" title="Trace" aria-describedby={undefined} />
      </Sheet>,
    );
    const classes = content().className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining(['bg-background', 'border-l']),
    );
    expect(classes).not.toContain('rounded-t-2xl');
    expect(document.querySelector('.bottom-sheet-overlay')).toBeNull();
  });
});

describe('SheetContent side="right" size', () => {
  const widthClasses = async (size?: 'default' | 'wide') => {
    await render(
      <Sheet open>
        <SheetContent
          side="right"
          size={size}
          title="Drawer"
          aria-describedby={undefined}
        />
      </Sheet>,
    );
    return content()
      .className.split(' ')
      .filter((c) => /^(sm:|md:|lg:)?(max-)?w-/.test(c));
  };

  it('fills phones and tablets and caps at 480px from lg by default', async () => {
    expect(await widthClasses()).toEqual(['w-full', 'lg:max-w-120']);
  });

  it('fills phones and tablets and caps at 800px from lg at wide', async () => {
    expect(await widthClasses('wide')).toEqual(['w-full', 'lg:max-w-[800px]']);
  });
});

describe('SheetOverlay', () => {
  it('uses the blurred scrim every Modal uses', async () => {
    await render(
      <Sheet open>
        <SheetContent side="right" title="Trace" aria-describedby={undefined} />
      </Sheet>,
    );
    const classes = document
      .querySelector('[data-slot="sheet-overlay"]')!
      .className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining([
        'bg-black/25',
        'backdrop-blur-xs',
        'dark:bg-black/50',
      ]),
    );
    expect(classes).not.toContain('bg-black/50');
  });

  it('draws no X of its own: the caller brings its close (PanelHeader, the scrim)', async () => {
    await render(
      <Sheet open>
        <SheetContent side="right" title="Trace" aria-describedby={undefined} />
      </Sheet>,
    );
    expect(
      document.querySelector('[data-slot="sheet-content"] button'),
    ).toBeNull();
  });

  it('SheetTitle defaults to the 20px title', async () => {
    await render(
      <Sheet open>
        <SheetContent>
          <SheetTitle>Run details</SheetTitle>
        </SheetContent>
      </Sheet>,
    );
    const title = document.querySelector('[data-slot="sheet-title"]');
    expect(title?.className).toContain('text-xl leading-tight font-semibold');
  });
});

describe('SheetContent focus', () => {
  const pressEscape = async () => {
    await act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    // Radix moves focus once the closed content has unmounted.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
  };

  const renderWithTrigger = () =>
    render(
      <Sheet>
        <SheetTrigger data-testid="trigger">Tools</SheetTrigger>
        {/* Like the phone pickers: no autofocus, so the keyboard stays down. */}
        <SheetContent
          side="bottom"
          title="Tools"
          aria-describedby={undefined}
          onOpenAutoFocus={(event) => event.preventDefault()}
        >
          <button type="button">Inside</button>
        </SheetContent>
      </Sheet>,
    );

  const trigger = () =>
    document.querySelector<HTMLButtonElement>('[data-testid="trigger"]')!;

  it('never draws the browser outline around the panel', async () => {
    await render(
      <Sheet open>
        <SheetContent
          side="bottom"
          title="Tools"
          aria-describedby={undefined}
        />
      </Sheet>,
    );
    expect(content().className.split(' ')).toContain('outline-none');
  });

  it('leaves the trigger unfocused when a tap opened the sheet', async () => {
    await renderWithTrigger();
    // iOS doesn't focus a tapped button: the click lands with body focused.
    await act(async () => trigger().click());
    expect(content()).not.toBeNull();
    await pressEscape();
    expect(document.activeElement).not.toBe(trigger());
  });

  it('returns focus to the trigger when it had focus on open', async () => {
    await renderWithTrigger();
    trigger().focus();
    await act(async () => trigger().click());
    await pressEscape();
    expect(document.activeElement).toBe(trigger());
  });

  // Live check 100: Review one by one closes the phone sheet and focuses
  // change 1's Accept; the sheet's return mustn't take that back.
  it('leaves focus where the page moved it as the sheet closed', async () => {
    const elsewhere = document.createElement('button');
    document.body.appendChild(elsewhere);
    try {
      await renderWithTrigger();
      trigger().focus();
      await act(async () => trigger().click());
      await act(async () => {
        document.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
        elsewhere.focus();
      });
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 20));
      });
      expect(document.activeElement).toBe(elsewhere);
    } finally {
      elsewhere.remove();
    }
  });

  // Live check I03: Preview from a toolbar ⋯ left focus on <body>.
  it("returns focus to a menu's trigger when one of its items opened the sheet", async () => {
    function Harness() {
      const [menuOpen, setMenuOpen] = useState(true);
      const [sheetOpen, setSheetOpen] = useState(false);
      return (
        <>
          <DropdownMenu open={menuOpen} onOpenChange={setMenuOpen}>
            <DropdownMenuTrigger data-testid="menu-trigger">
              More
            </DropdownMenuTrigger>
            <DropdownMenuContent>
              <DropdownMenuItem
                data-testid="preview"
                onSelect={() => {
                  setMenuOpen(false);
                  setSheetOpen(true);
                }}
              >
                Preview
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
          <Sheet open={sheetOpen} onOpenChange={setSheetOpen}>
            <SheetContent title="Preview" aria-describedby={undefined}>
              <button type="button">Inside</button>
            </SheetContent>
          </Sheet>
        </>
      );
    }
    await render(<Harness />);
    const item = document.querySelector<HTMLElement>(
      '[data-testid="preview"]',
    )!;
    item.focus();
    await act(async () => item.click());
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(content()).not.toBeNull();
    await pressEscape();
    expect(document.activeElement).toBe(
      document.querySelector('[data-testid="menu-trigger"]'),
    );
  });
});

describe('SheetContent bottom-bar reset', () => {
  // Earlier tests close bottom sheets on unmount, which leaves strips behind.
  beforeEach(() => {
    document
      .querySelectorAll('[data-slot="bottom-tint-reset"]')
      .forEach((node) => node.remove());
  });

  const wait = (ms: number) =>
    act(async () => {
      await new Promise((resolve) => setTimeout(resolve, ms));
    });
  const strip = () =>
    document.querySelector<HTMLElement>('[data-slot="bottom-tint-reset"]');

  const renderSheet = (open: boolean, side: 'bottom' | 'right') =>
    render(
      <Sheet open={open}>
        <SheetContent side={side} title="Tools" aria-describedby={undefined} />
      </Sheet>,
    );

  it('shows a 6px page-coloured strip on the bottom edge for one frame after a bottom sheet closes', async () => {
    await renderSheet(true, 'bottom');
    expect(strip()).toBeNull();
    await renderSheet(false, 'bottom');
    const classes = strip()!.className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining(['bg-background', 'fixed', 'bottom-0', 'h-1.5']),
    );
    expect(strip()!.getAttribute('aria-hidden')).toBe('true');
    await wait(120);
    expect(strip()).toBeNull();
  });

  it('adds no strip for a side sheet', async () => {
    await renderSheet(true, 'right');
    await renderSheet(false, 'right');
    await wait(20);
    expect(strip()).toBeNull();
  });
});

describe('ui/sheet surface', () => {
  it('keeps only the parts app code uses', () => {
    expect(Object.keys(sheetModule).sort()).toEqual([
      'Sheet',
      'SheetContent',
      'SheetHandle',
      'SheetTitle',
      'SheetTrigger',
      'sheetBottomShape',
    ]);
  });

  it('offers only the right and bottom sides, with no built-in close', () => {
    const props = { title: 'Tools', 'aria-describedby': undefined };
    // @ts-expect-error left drawers were never used
    void (<SheetContent side="left" {...props} />);
    // @ts-expect-error top sheets were never used
    void (<SheetContent side="top" {...props} />);
    // @ts-expect-error the built-in X is gone, and its label with it
    void (<SheetContent closeLabel="Close" {...props} />);
    // @ts-expect-error the built-in X is gone
    void (<SheetContent showCloseButton {...props} />);
  });
});
