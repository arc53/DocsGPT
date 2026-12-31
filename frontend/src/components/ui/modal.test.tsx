import { FolderPlus, PlugZap, Undo2 } from 'lucide-react';
import { act, createRef } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const media = { isMobile: false, isDesktop: true };
vi.mock('../../hooks', () => ({
  useMediaQuery: () => media,
}));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => `t:${key}` }),
}));

import { Button } from './button';
import { Modal, ModalActions } from './modal';
import { TooltipProvider } from './tooltip';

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
});

const render = async (element: React.ReactElement) => {
  await act(async () => root.render(element));
};

const settle = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });

const content = () =>
  document.querySelector<HTMLElement>('[data-slot="modal-content"]')!;

describe('Modal close button', () => {
  it('names the corner X through the shared close key', async () => {
    await render(
      <Modal open onOpenChange={() => undefined} title="Rename">
        Body
      </Modal>,
    );
    const close = document.querySelector<HTMLButtonElement>(
      '[data-slot="modal-content"] button[aria-label]:not([data-slot=modal-footer] *)',
    )!;
    expect(close.getAttribute('aria-label')).toBe('t:close');
  });

  it('is a 32 pill IconButton with a tooltip, like the Back beside it', async () => {
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Upload"
        onBack={() => undefined}
      >
        Body
      </Modal>,
    );
    const close = document.querySelector<HTMLButtonElement>(
      'button[aria-label="t:close"]',
    )!;
    const back = document.querySelector<HTMLButtonElement>(
      'button[aria-label="t:sidePanel.back"]',
    )!;
    // DialogClose names the slot; the tooltip trigger's state shows it.
    expect(close.dataset.slot).toBe('dialog-close');
    expect(close.dataset.state).toBe('closed');
    expect(close.dataset.shape).toBe('pill');
    expect(close.dataset.size).toBe(back.dataset.size);
    expect(close.dataset.shape).toBe(back.dataset.shape);
    expect(close.hasAttribute('title')).toBe(false);
  });
});

describe('Modal Escape with the pointer on a button', () => {
  // Rests the pointer on the button, which opens its tooltip.
  const hover = async (el: HTMLElement) => {
    await act(async () => {
      const event = new MouseEvent('pointermove', { bubbles: true });
      Object.defineProperty(event, 'pointerType', { value: 'mouse' });
      el.dispatchEvent(event);
    });
    await settle();
  };
  const pressEscape = async () => {
    await act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    await settle();
  };
  const tooltip = () => document.querySelector('[data-slot="tooltip-content"]');
  // Opened by the pointer: no focus moves in, so no tooltip opens on focus.
  const renderModal = (onOpenChange: (open: boolean) => void) =>
    render(
      <TooltipProvider delayDuration={0}>
        <Modal
          open
          onOpenChange={onOpenChange}
          title="Upload"
          onBack={() => undefined}
          onOpenAutoFocus={(event) => event.preventDefault()}
        >
          Body
        </Modal>
      </TooltipProvider>,
    );

  it('closes the X tooltip and the dialog in one press', async () => {
    const onOpenChange = vi.fn();
    await renderModal(onOpenChange);
    await hover(
      document.querySelector<HTMLButtonElement>(
        'button[aria-label="t:close"]',
      )!,
    );
    expect(tooltip()).not.toBeNull();
    await pressEscape();
    expect(onOpenChange).toHaveBeenCalledTimes(1);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('closes once on Escape with no tooltip open', async () => {
    const onOpenChange = vi.fn();
    await renderModal(onOpenChange);
    expect(tooltip()).toBeNull();
    await pressEscape();
    expect(onOpenChange).toHaveBeenCalledTimes(1);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('closes only the tooltip of another button inside', async () => {
    const onOpenChange = vi.fn();
    await renderModal(onOpenChange);
    await hover(
      document.querySelector<HTMLButtonElement>(
        'button[aria-label="t:sidePanel.back"]',
      )!,
    );
    expect(tooltip()).not.toBeNull();
    await pressEscape();
    expect(tooltip()).toBeNull();
    expect(onOpenChange).not.toHaveBeenCalled();
  });
});

describe('Modal header', () => {
  it('draws the title at 20px with the description 8px under it', async () => {
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Create access token"
        description="The token acts as you."
      >
        Body
      </Modal>,
    );
    const title = document.querySelector('[data-slot="dialog-title"]')!;
    expect(title.className).toContain('text-xl');
    expect(title.className).toContain('leading-tight');
    expect(title.className).not.toContain('text-lg');
    const description = document.querySelector(
      '[data-slot="dialog-description"]',
    )!;
    expect(description.className).toContain('mt-2');
    // One flex item for both, so the column's gap-4 doesn't add to mt-2.
    expect(title.parentElement).toBe(description.parentElement);
    expect(title.parentElement).not.toBe(content());
  });
});

describe('Modal leading', () => {
  it('puts the leading node beside the title and description', async () => {
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Connect GitHub"
        description="Sync repositories into Knowledge."
        leading={<span data-testid="tile">G</span>}
      >
        Body
      </Modal>,
    );
    const header = document.querySelector('[data-slot="modal-header"]')!;
    const tile = document.querySelector('[data-testid="tile"]')!;
    const title = document.querySelector('[data-slot="dialog-title"]')!;
    const description = document.querySelector(
      '[data-slot="dialog-description"]',
    )!;
    expect(header.className).toContain('flex');
    expect(header.className).toContain('gap-3');
    expect(header.firstElementChild).toBe(tile);
    // Title and description still share one column, 8px apart.
    expect(title.parentElement).toBe(description.parentElement);
    expect(title.parentElement).not.toBe(header);
    expect(title.parentElement!.className).toContain('min-w-0');
  });

  it('keeps the plain header without it', async () => {
    await render(
      <Modal open onOpenChange={() => undefined} title="Create a team">
        Body
      </Modal>,
    );
    const header = document.querySelector('[data-slot="modal-header"]')!;
    expect(header.className).not.toContain('gap-3');
  });
});

describe('Modal onBack', () => {
  it('draws an icon Back beside the real title and description', async () => {
    const onBack = vi.fn();
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="People with access"
        description="HR Policy Bot · Teams: 6"
        onBack={onBack}
      >
        Body
      </Modal>,
    );
    const header = document.querySelector('[data-slot="modal-header"]')!;
    const back = header.firstElementChild as HTMLButtonElement;
    expect(back.tagName).toBe('BUTTON');
    expect(back.getAttribute('aria-label')).toBe('t:sidePanel.back');
    expect(back.className).toContain('-ml-2');
    expect(header.className).toContain('flex');
    expect(header.className).toContain('gap-3');
    const title = document.querySelector('[data-slot="dialog-title"]')!;
    const description = document.querySelector(
      '[data-slot="dialog-description"]',
    )!;
    expect(title.textContent).toBe('People with access');
    expect(description.textContent).toBe('HR Policy Bot · Teams: 6');
    expect(title.parentElement).toBe(description.parentElement);
    expect(title.closest('[data-slot="modal-header"]')).toBe(header);
    await act(async () => back.click());
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('takes a backLabel and keeps a leading tile after the arrow', async () => {
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Upload new document"
        onBack={() => undefined}
        backLabel="Back to sources"
        leading={<span data-testid="tile">G</span>}
      >
        Body
      </Modal>,
    );
    const header = document.querySelector('[data-slot="modal-header"]')!;
    const back = header.firstElementChild as HTMLButtonElement;
    expect(back.getAttribute('aria-label')).toBe('Back to sources');
    expect(back.nextElementSibling).toBe(
      document.querySelector('[data-testid="tile"]'),
    );
  });

  it('renders no Back without onBack', async () => {
    await render(
      <Modal open onOpenChange={() => undefined} title="Create a team">
        Body
      </Modal>,
    );
    const header = document.querySelector('[data-slot="modal-header"]')!;
    expect(header.querySelector('button')).toBeNull();
  });
});

describe('Modal footer', () => {
  it('stacks on phones and sits in a right-aligned row from sm up', async () => {
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Create a team"
        footer={<Button>Create</Button>}
      >
        Body
      </Modal>,
    );
    const footer = document.querySelector('[data-slot="modal-footer"]')!;
    const classes = footer.className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining([
        'flex-col-reverse',
        'gap-3',
        'sm:flex-row',
        'sm:justify-end',
      ]),
    );
  });
});

describe('ModalActions', () => {
  const renderActions = async (
    props: Partial<React.ComponentProps<typeof ModalActions>> = {},
  ) =>
    render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Create access token"
        footer={
          <ModalActions
            cancelLabel="Cancel"
            onCancel={() => undefined}
            submitLabel="Create token"
            onSubmit={() => undefined}
            {...props}
          />
        }
      >
        Body
      </Modal>,
    );

  const footerButtons = () =>
    Array.from(
      document.querySelectorAll<HTMLButtonElement>(
        '[data-slot="modal-footer"] button',
      ),
    );

  it('renders a ghost Cancel and a primary submit, both lg pills', async () => {
    await renderActions();
    const [cancel, submit] = footerButtons();
    expect(cancel.textContent).toBe('Cancel');
    expect(cancel.dataset.variant).toBe('ghost');
    expect(submit.textContent).toBe('Create token');
    expect(submit.dataset.variant).toBe('default');
    for (const button of [cancel, submit]) {
      expect(button.dataset.size).toBe('lg');
      expect(button.dataset.shape).toBe('pill');
      expect(button.type).toBe('button');
    }
  });

  it('draws a lone button as the Main', async () => {
    await renderActions({ cancelLabel: 'Close', submitLabel: undefined });
    const buttons = footerButtons();
    expect(buttons).toHaveLength(1);
    expect(buttons[0].textContent).toBe('Close');
    expect(buttons[0].dataset.variant).toBe('default');
    expect(buttons[0].dataset.size).toBe('lg');
    expect(buttons[0].dataset.shape).toBe('pill');
  });

  it('turns the submit red when destructive', async () => {
    await renderActions({ destructive: true });
    expect(footerButtons()[1].dataset.variant).toBe('destructive');
  });

  it('shows the spinner while pending and disables submit', async () => {
    await renderActions({ pending: true });
    const submit = footerButtons()[1];
    expect(submit.disabled).toBe(true);
    expect(submit.getAttribute('aria-busy')).toBe('true');
  });

  it('disables submit without a spinner when disabled', async () => {
    await renderActions({ disabled: true });
    const submit = footerButtons()[1];
    expect(submit.disabled).toBe(true);
    expect(submit.hasAttribute('aria-busy')).toBe(false);
  });

  it('pushes the extra to the left edge from sm up', async () => {
    await renderActions({ extra: { kind: 'note', text: 'Run the test' } });
    const start = document.querySelector('[data-slot="modal-footer-start"]')!;
    expect(start.className).toContain('sm:mr-auto');
    // A note, shorter than the buttons, centres on their row.
    expect(start.className).toContain('sm:justify-center');
    expect(start.textContent).toBe('Run the test');
  });

  const start = () =>
    document.querySelector<HTMLElement>('[data-slot="modal-footer-start"]')!;

  it('draws the extra action Quiet with its icon at the start', async () => {
    const onClick = vi.fn();
    await renderActions({
      extra: { kind: 'action', label: 'Test', icon: PlugZap, onClick },
    });
    const [extra, cancel, submit] = footerButtons();
    expect(start().contains(extra)).toBe(true);
    expect(start().className).toContain('sm:mr-auto');
    expect(extra.textContent).toBe('Test');
    expect(extra.dataset.variant).toBe('ghost');
    expect(extra.dataset.variant).not.toBe('outline');
    expect(extra.dataset.size).toBe('lg');
    expect(extra.dataset.shape).toBe('pill');
    expect(extra.querySelector('svg.lucide-plug-zap')).not.toBeNull();
    expect(cancel.textContent).toBe('Cancel');
    expect(submit.dataset.variant).toBe('default');
    await act(async () => extra.click());
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('turns a destructive extra red Quiet', async () => {
    await renderActions({
      extra: {
        kind: 'action',
        label: "Don't save",
        icon: Undo2,
        onClick: () => undefined,
        destructive: true,
      },
    });
    expect(footerButtons()[0].dataset.variant).toBe('ghost-destructive');
  });

  it('spins the extra while it runs', async () => {
    await renderActions({
      extra: {
        kind: 'action',
        label: 'Test',
        icon: PlugZap,
        onClick: () => undefined,
        loading: true,
      },
    });
    const extra = footerButtons()[0];
    expect(extra.getAttribute('aria-busy')).toBe('true');
    expect(extra.disabled).toBe(true);
  });

  it('says why a disabled extra is off in its tooltip', async () => {
    await render(
      <TooltipProvider delayDuration={0}>
        <Modal
          open
          onOpenChange={() => undefined}
          title="Move"
          footer={
            <ModalActions
              cancelLabel="Cancel"
              onCancel={() => undefined}
              submitLabel="Move"
              onSubmit={() => undefined}
              extra={{
                kind: 'action',
                label: 'New folder',
                icon: FolderPlus,
                onClick: () => undefined,
                disabled: true,
                disabledReason: 'Folders go three levels deep.',
              }}
            />
          }
        >
          Body
        </Modal>
      </TooltipProvider>,
    );
    const extra = footerButtons()[0];
    expect(extra.disabled).toBe(true);
    // A disabled button gets no pointer events: the tooltip hangs on a
    // focusable wrapper.
    const trigger = start().querySelector<HTMLElement>(
      '[data-slot="tooltip-trigger"]',
    )!;
    expect(trigger.contains(extra)).toBe(true);
    await act(async () => trigger.focus());
    expect(
      document.querySelector('[data-slot="tooltip-content"]')?.textContent,
    ).toContain('Folders go three levels deep.');
  });

  it('adds no tooltip while the extra is on', async () => {
    await renderActions({
      extra: {
        kind: 'action',
        label: 'New folder',
        icon: FolderPlus,
        onClick: () => undefined,
        disabledReason: 'Folders go three levels deep.',
      },
    });
    expect(start().querySelector('[data-slot="tooltip-trigger"]')).toBeNull();
    expect(footerButtons()[0].disabled).toBe(false);
  });

  describe('order', () => {
    // Below 640px (Tailwind's sm) the footer stacks; the screen width is
    // read through matchMedia.
    const setSmallScreen = (small: boolean) =>
      vi.spyOn(window, 'matchMedia').mockImplementation(
        (query: string) =>
          ({
            matches: small && query === '(max-width: 639.98px)',
            media: query,
            onchange: null,
            addEventListener: () => undefined,
            removeEventListener: () => undefined,
            addListener: () => undefined,
            removeListener: () => undefined,
            dispatchEvent: () => false,
          }) as MediaQueryList,
      );

    afterEach(() => {
      vi.restoreAllMocks();
    });

    const renderWithExtra = () =>
      renderActions({
        extra: {
          kind: 'action',
          label: 'Test',
          icon: PlugZap,
          onClick: () => undefined,
        },
      });

    const footer = () =>
      document.querySelector<HTMLElement>('[data-slot="modal-footer"]')!;

    // Any CSS `order` class (order-1, max-sm:order-2) inside the footer.
    const orderClasses = () =>
      Array.from(footer().querySelectorAll('*'))
        .flatMap((el) => el.getAttribute('class')?.split(' ') ?? [])
        .filter((name) => /(^|:)order-/.test(name));

    // What each footer part draws, keyed by its text, so the two widths
    // can be compared part by part.
    const looks = () =>
      Object.fromEntries(
        Array.from(footer().children).map((el) => [
          el.textContent,
          [el.className, (el as HTMLElement).dataset.variant],
        ]),
      );

    it('puts Main, the extra, then Cancel in the DOM below 640px', async () => {
      setSmallScreen(true);
      await renderWithExtra();
      // DOM order is Tab and screen-reader order: it follows the stack.
      expect(footerButtons().map((button) => button.textContent)).toEqual([
        'Create token',
        'Test',
        'Cancel',
      ]);
      const classes = footer().className.split(' ');
      expect(classes).toContain('flex-col');
      expect(classes).not.toContain('flex-col-reverse');
      expect(orderClasses()).toEqual([]);
    });

    it('keeps the extra, Cancel, then Main from 640px up', async () => {
      setSmallScreen(false);
      await renderWithExtra();
      expect(footerButtons().map((button) => button.textContent)).toEqual([
        'Test',
        'Cancel',
        'Create token',
      ]);
      expect(footer().className.split(' ')).toEqual(
        expect.arrayContaining(['gap-3', 'sm:flex-row', 'sm:justify-end']),
      );
      expect(orderClasses()).toEqual([]);
    });

    it('draws every part the same at both widths', async () => {
      setSmallScreen(false);
      await renderWithExtra();
      const wide = looks();
      vi.restoreAllMocks();
      await act(async () => root.unmount());
      root = createRoot(container);
      setSmallScreen(true);
      await renderWithExtra();
      expect(looks()).toEqual(wide);
    });

    // A lone Main (no submitLabel) with a link: Done and "Open in Knowledge".
    const renderLoneMain = () =>
      render(
        <MemoryRouter>
          <Modal
            open
            onOpenChange={() => undefined}
            title="GitHub is connected"
            footer={
              <ModalActions
                cancelLabel="Done"
                onCancel={() => undefined}
                extra={{ kind: 'link', label: 'Open in Knowledge', to: '/kb' }}
              />
            }
          >
            Body
          </Modal>
        </MemoryRouter>,
      );

    // The footer's Tab stops, in DOM order.
    const tabStops = () =>
      Array.from(footer().querySelectorAll('a, button')).map(
        (el) => el.textContent,
      );

    it('keeps a lone Main above its extra below 640px', async () => {
      setSmallScreen(true);
      await renderLoneMain();
      expect(tabStops()).toEqual(['Done', 'Open in Knowledge']);
    });

    it('keeps the extra before a lone Main from 640px up', async () => {
      setSmallScreen(false);
      await renderLoneMain();
      expect(tabStops()).toEqual(['Open in Knowledge', 'Done']);
    });

    it('keeps a footer that is not ModalActions reversed', async () => {
      setSmallScreen(true);
      await render(
        <Modal
          open
          onOpenChange={() => undefined}
          title="New agent"
          footer={<Button>Build</Button>}
        >
          Body
        </Modal>,
      );
      expect(footer().className.split(' ')).toContain('flex-col-reverse');
    });
  });

  it('draws a note as muted text, not a button', async () => {
    await renderActions({
      extra: { kind: 'note', text: 'Run the test to save.' },
    });
    expect(footerButtons()).toHaveLength(2);
    const note = start().querySelector('p')!;
    expect(note.textContent).toBe('Run the test to save.');
    expect(note.className).toContain('text-muted-foreground');
  });

  it('draws a link inline with a trailing arrow', async () => {
    await render(
      <MemoryRouter>
        <Modal
          open
          onOpenChange={() => undefined}
          title="GitHub is connected"
          footer={
            <ModalActions
              cancelLabel="Done"
              onCancel={() => undefined}
              extra={{ kind: 'link', label: 'Open in Knowledge', to: '/kb' }}
            />
          }
        >
          Body
        </Modal>
      </MemoryRouter>,
    );
    const link = start().querySelector('a')!;
    expect(link.getAttribute('href')).toBe('/kb');
    expect(link.textContent).toBe('Open in Knowledge');
    expect(link.dataset.variant).toBe('link');
    expect(link.dataset.size).toBe('inline');
    expect(link.querySelector('svg.lucide-arrow-right')).not.toBeNull();
  });

  it('passes extra props to the buttons', async () => {
    await renderActions({
      submitProps: { type: 'submit', form: 'token-form' },
      cancelProps: { 'aria-label': 'Close dialog' },
    });
    const [cancel, submit] = footerButtons();
    expect(submit.type).toBe('submit');
    expect(submit.getAttribute('form')).toBe('token-form');
    expect(cancel.getAttribute('aria-label')).toBe('Close dialog');
  });
});

describe('Modal mobile sheet', () => {
  afterEach(() => {
    media.isMobile = false;
    vi.unstubAllGlobals();
  });

  it('takes the bottom-sheet shape and handle from ui/sheet on phones', async () => {
    media.isMobile = true;
    await render(
      <Modal open onOpenChange={() => undefined} title="Test retrieval">
        Body
      </Modal>,
    );
    const sheet = content();
    expect(sheet.hasAttribute('data-mobile-sheet')).toBe(true);
    const classes = sheet.className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining([
        'bottom-sheet',
        'bg-card',
        'rounded-t-2xl',
        'max-h-sheet',
        'pb-safe',
        'gap-3',
        'px-4',
      ]),
    );
    expect(sheet.className).not.toContain('env(');
    // Every bottom sheet has the sheet elevation, like SheetContent.
    expect(classes).toContain('shadow-lg');
    expect(classes).not.toContain('shadow-modal');
    expect(sheet.firstElementChild!.getAttribute('data-slot')).toBe(
      'sheet-handle',
    );
    expect(
      sheet
        .querySelector('[data-slot=modal-header]')
        ?.hasAttribute('data-sheet-drag'),
    ).toBe(true);
    expect(sheet.querySelector('[data-sheet-scroll]')?.textContent).toBe(
      'Body',
    );
    expect(document.querySelector('.bottom-sheet-overlay')).not.toBeNull();
  });

  it('keeps form selections when a tablet rotates across the desktop breakpoint', async () => {
    const show = (mobile: boolean) => {
      media.isMobile = mobile;
      return render(
        <Modal open onOpenChange={() => undefined} title="Connect">
          <input type="checkbox" />
        </Modal>,
      );
    };
    await show(true);
    const file = content().querySelector('input')!;
    file.click();
    expect(file.checked).toBe(true);

    await show(false);
    expect(content().hasAttribute('data-mobile-sheet')).toBe(false);
    expect(content().querySelector('input')!.checked).toBe(true);
    await show(true);
    expect(content().hasAttribute('data-mobile-sheet')).toBe(true);
    expect(content().querySelector('input')).toBe(file);
  });

  it('starts a long form at full, then scrolls its actions with the fields while typing', async () => {
    media.isMobile = true;
    const ref = createRef<HTMLDivElement>();
    const viewport = Object.assign(new EventTarget(), {
      height: 844,
      offsetTop: 0,
    });
    vi.stubGlobal('innerHeight', 844);
    vi.stubGlobal('visualViewport', viewport);
    await render(
      <Modal
        ref={ref}
        open
        longForm
        onOpenChange={() => undefined}
        title="Custom model"
        footer={<Button>Save</Button>}
      >
        <input />
      </Modal>,
    );
    const sheet = content();
    expect(ref.current).toBe(sheet);
    expect(sheet.style.height).toBe('796px');
    const footer = sheet.querySelector('[data-slot=modal-footer]')!;
    const input = sheet.querySelector('input')!;
    expect(footer.closest('[data-sheet-scroll]')).toBeNull();
    await act(async () => {
      input.focus();
      viewport.height = 504;
      viewport.dispatchEvent(new Event('resize'));
    });
    expect(footer.closest('[data-sheet-scroll]')?.contains(input)).toBe(true);
    expect(document.activeElement).toBe(input);
    await act(async () => {
      input.blur();
      viewport.height = 844;
      viewport.dispatchEvent(new Event('resize'));
    });
    expect(footer.isConnected).toBe(true);
    expect(footer.closest('[data-sheet-scroll]')).toBeNull();
  });

  it('is a sheet on phones by default', async () => {
    media.isMobile = true;
    await render(
      <Modal open onOpenChange={() => undefined} title="Rename">
        Body
      </Modal>,
    );
    expect(content().hasAttribute('data-mobile-sheet')).toBe(true);
    expect(
      content().querySelector('[data-slot="sheet-handle"]'),
    ).not.toBeNull();
  });

  it('blocks swipe dismissal while busy and still allows Escape', async () => {
    media.isMobile = true;
    vi.stubGlobal('innerHeight', 390);
    const change = vi.fn();
    const form = (busy: boolean) => (
      <Modal
        open
        onOpenChange={change}
        isPerformingTask={busy}
        title="Connect"
        longForm
      >
        Body
      </Modal>
    );
    const swipe = () =>
      act(async () => {
        const header = content().querySelector('[data-slot=modal-header]')!;
        for (const [type, y] of [
          ['pointerdown', 0],
          ['pointermove', 220],
          ['pointerup', 220],
        ] as const) {
          header.dispatchEvent(
            new PointerEvent(type, { bubbles: true, clientY: y, button: 0 }),
          );
        }
      });

    await render(form(true));
    await swipe();
    expect(change).not.toHaveBeenCalled();
    await act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', {
          bubbles: true,
          cancelable: true,
          key: 'Escape',
        }),
      );
    });
    expect(change).toHaveBeenCalledExactlyOnceWith(false);
    change.mockClear();
    await render(form(false));
    await swipe();
    expect(change).toHaveBeenCalledExactlyOnceWith(false);
  });

  it('stays a centred dialog on phones with mobileVariant="dialog"', async () => {
    media.isMobile = true;
    await render(
      <Modal
        open
        onOpenChange={() => undefined}
        title="Delete?"
        mobileVariant="dialog"
      >
        Body
      </Modal>,
    );
    expect(content().hasAttribute('data-mobile-sheet')).toBe(false);
    expect(content().className).toContain('rounded-2xl');
    expect(content().querySelector('[data-slot="sheet-handle"]')).toBeNull();
  });

  it('caps the desktop dialog at 85dvh and scrolls only its body', async () => {
    await render(
      <Modal open onOpenChange={() => undefined} title="Add tool" size="xl">
        Body
      </Modal>,
    );
    const classes = content().className.split(' ');
    expect(classes).toEqual(
      expect.arrayContaining([
        'flex',
        'flex-col',
        'max-h-[85dvh]',
        'sm:max-w-4xl',
      ]),
    );
    expect(classes).not.toContain('grid');
    const body = content().querySelector('[data-slot="modal-body"]')!;
    expect(body.className).toContain('overflow-y-auto');
    expect(body.className).toContain('min-h-0');
    expect(body.className).toContain('grow');
  });

  it('keeps the centred dialog on desktop', async () => {
    await render(
      <Modal open onOpenChange={() => undefined} title="Test retrieval">
        Body
      </Modal>,
    );
    expect(content().hasAttribute('data-mobile-sheet')).toBe(false);
    expect(content().className).toContain('rounded-2xl');
    expect(content().querySelector('[data-slot="sheet-handle"]')).toBeNull();
  });
});

describe('Modal focus return', () => {
  const opener = () =>
    document.querySelector<HTMLButtonElement>('[data-testid="opener"]')!;

  const renderModal = (open: boolean) =>
    render(
      <>
        <button type="button" data-testid="opener">
          Open
        </button>
        <Modal open={open} onOpenChange={() => undefined} title="Upload">
          Body
        </Modal>
      </>,
    );

  it('returns focus to the element that had it on open', async () => {
    await renderModal(false);
    opener().focus();
    await renderModal(true);
    await renderModal(false);
    await settle();
    expect(document.activeElement).toBe(opener());
  });

  it('moves focus nowhere when nothing had it on open', async () => {
    await renderModal(false);
    await renderModal(true);
    await renderModal(false);
    await settle();
    expect(document.activeElement).toBe(document.body);
  });
});

describe('Modal bottom-bar reset', () => {
  // Earlier tests close bottom sheets on unmount, which leaves strips behind.
  beforeEach(() => {
    document
      .querySelectorAll('[data-slot="bottom-tint-reset"]')
      .forEach((node) => node.remove());
  });

  afterEach(() => {
    media.isMobile = false;
  });

  const strip = () =>
    document.querySelector<HTMLElement>('[data-slot="bottom-tint-reset"]');

  const renderModal = (open: boolean) =>
    render(
      <Modal open={open} onOpenChange={() => undefined} title="Upload">
        Body
      </Modal>,
    );

  it('resets the bottom bar when the phone sheet closes', async () => {
    media.isMobile = true;
    await renderModal(true);
    await renderModal(false);
    expect(strip()).not.toBeNull();
  });

  it('leaves the bar alone for the centred dialog', async () => {
    await renderModal(true);
    await renderModal(false);
    await settle();
    expect(strip()).toBeNull();
  });
});
