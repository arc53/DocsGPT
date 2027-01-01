import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { Alert } from './alert';
import { Command, CommandItem, CommandList } from './command';
import { STATUS_LEVELS, worstStatus } from './status-level';
import { StatusGlyph, StatusMark, StatusTag } from './status-mark';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/** The lucide class an icon renders with (TriangleAlert: `lucide-triangle-exclamation-point`). */
const glyph = (html: string) => html.match(/lucide-([a-z-]+)/)?.[1];

/** A mounted tree, unmounted after each test of the block that calls it. */
function useHost() {
  const ctx = {} as { host: HTMLDivElement; root: Root };
  beforeEach(() => {
    ctx.host = document.createElement('div');
    document.body.appendChild(ctx.host);
    ctx.root = createRoot(ctx.host);
  });
  afterEach(async () => {
    await act(async () => ctx.root.unmount());
    ctx.host.remove();
  });
  return ctx;
}

/** Pretend focus came from the keyboard (happy-dom has no :focus-visible). */
function asKeyboardFocus(el: Element) {
  const matches = el.matches.bind(el);
  Object.defineProperty(el, 'matches', {
    value: (selector: string) =>
      selector === ':focus-visible' ? true : matches(selector),
  });
}

/** A touch tap: down, up and the click the browser fires after them. */
async function touchTap(target: Element) {
  await act(async () => {
    for (const type of ['pointerdown', 'pointerup'])
      target.dispatchEvent(
        new PointerEvent(type, {
          bubbles: true,
          cancelable: true,
          pointerType: 'touch',
        }),
      );
    target.dispatchEvent(
      new MouseEvent('click', { bubbles: true, cancelable: true }),
    );
  });
}

const tooltipText = () =>
  document.querySelector('[data-slot="tooltip-content"]')?.textContent ?? null;

describe('StatusGlyph', () => {
  it.each([
    ['danger', 'text-destructive', 'circle-exclamation-point'],
    ['warning', 'text-warning', 'triangle-exclamation-point'],
    ['info', 'text-info', 'info'],
    ['success', 'text-success', 'circle-check'],
  ] as const)('%s draws a %s %s icon', (level, tone, icon) => {
    const html = renderToStaticMarkup(
      <StatusGlyph level={level} label="Word" />,
    );
    expect(glyph(html)).toBe(icon);
    const svgClass = html.match(/<svg[^>]*class="([^"]*)"/)?.[1] ?? '';
    expect(svgClass.split(' ')).toContain(tone);
  });

  it('in progress is the muted xs spinner', () => {
    const html = renderToStaticMarkup(
      <StatusGlyph level="progress" label="Running" />,
    );
    expect(html).toContain('data-slot="spinner"');
    expect(html).toContain('data-size="xs"');
    expect(html).toContain('text-muted-foreground');
    expect(glyph(html)).toBeUndefined();
  });

  // A timeline column can't have a hole: neutral is a ring, not nothing.
  it('neutral draws a muted ring', () => {
    const html = renderToStaticMarkup(
      <StatusGlyph level="neutral" label="Skipped" />,
    );
    expect(glyph(html)).toBe('circle');
    const svgClass = html.match(/<svg[^>]*class="([^"]*)"/)?.[1] ?? '';
    expect(svgClass.split(' ')).toContain('text-muted-foreground');
  });

  it('is a named 16px box, and no tab stop', () => {
    const html = renderToStaticMarkup(
      <StatusGlyph level="danger" label="Failed" className="mt-0.5" />,
    );
    const box = html.match(/^<span[^>]*>/)?.[0] ?? '';
    expect(box).toContain('role="img"');
    expect(box).toContain('aria-label="Failed"');
    expect(box).toContain('data-slot="status-glyph"');
    expect(box).toContain('data-level="danger"');
    expect(box).toContain('size-4');
    expect(box).toContain('mt-0.5');
    expect(box).not.toContain('tabindex');
    expect(html).not.toContain('tooltip-trigger');
  });

  it('draws the same thing as the row mark', () => {
    for (const level of [
      'danger',
      'warning',
      'progress',
      'info',
      'success',
    ] as const) {
      const inner = (html: string) =>
        html.replace(/^<span[^>]*>/, '').replace(/<\/span>$/, '');
      expect(
        inner(renderToStaticMarkup(<StatusGlyph level={level} label="x" />)),
      ).toBe(
        inner(renderToStaticMarkup(<StatusMark level={level} label="x" />)),
      );
    }
  });
});

describe('StatusMark', () => {
  it.each([
    ['danger', 'text-destructive', 'circle-exclamation-point'],
    ['warning', 'text-warning', 'triangle-exclamation-point'],
    ['info', 'text-info', 'info'],
    ['success', 'text-success', 'circle-check'],
  ] as const)('%s is a 16px %s %s icon', (level, tone, icon) => {
    const html = renderToStaticMarkup(
      <StatusMark level={level} label="Word" />,
    );
    expect(html).toContain(tone);
    expect(html).toContain('size-4');
    expect(glyph(html)).toBe(icon);
  });

  // A navigator item mutes every svg without a text-* class of its own
  // (command.tsx), so the tone goes on the icon, not only on its wrapper.
  it.each([
    ['danger', 'text-destructive'],
    ['warning', 'text-warning'],
    ['info', 'text-info'],
    ['success', 'text-success'],
  ] as const)('the %s icon carries %s itself', (level, tone) => {
    const html = renderToStaticMarkup(
      <StatusMark level={level} label="Word" />,
    );
    const svgClass = html.match(/<svg[^>]*class="([^"]*)"/)?.[1] ?? '';
    expect(svgClass.split(' ')).toContain(tone);
  });

  it('is named by its word for screen readers, and is a tab stop', () => {
    const html = renderToStaticMarkup(
      <StatusMark level="warning" label="Couldn't fetch" hint="Since 1/12" />,
    );
    expect(html).toContain('role="img"');
    expect(html).toContain('aria-label="Couldn&#x27;t fetch"');
    expect(html).toContain('tabindex="0"');
    expect(html).toContain('data-level="warning"');
  });

  it('is no tab stop inside a list that is one (a navigator)', () => {
    const html = renderToStaticMarkup(
      <StatusMark level="info" label="Retrying" focusable={false} />,
    );
    expect(html).not.toContain('tabindex');
    expect(html).toContain('aria-label="Retrying"');
  });

  it('in progress is a spinner in the muted colour', () => {
    const html = renderToStaticMarkup(
      <StatusMark level="progress" label="Indexing…" />,
    );
    expect(html).toContain('data-slot="spinner"');
    expect(html).toContain('text-muted-foreground');
    expect(glyph(html)).toBeUndefined();
  });

  it('neutral draws no mark in a row', () => {
    expect(
      renderToStaticMarkup(<StatusMark level="neutral" label="Paused" />),
    ).toBe('');
  });

  describe('click', () => {
    const ctx = useHost();

    it('a focusable mark keeps its click, so it never opens its row', async () => {
      const onRow = vi.fn();
      await act(async () =>
        ctx.root.render(
          <div onClick={onRow}>
            <StatusMark level="warning" label="Couldn't fetch" />
          </div>,
        ),
      );
      const mark = ctx.host.querySelector('[data-slot="status-mark"]')!;
      await act(async () => (mark as HTMLElement).click());
      expect(onRow).not.toHaveBeenCalled();
    });

    it('a focusable mark opens its hint on a touch tap', async () => {
      await act(async () =>
        ctx.root.render(
          <StatusMark
            level="warning"
            label="Couldn't fetch"
            hint="Couldn't fetch since 28/11/2026"
          />,
        ),
      );
      const mark = ctx.host.querySelector('[data-slot="status-mark"]')!;
      await touchTap(mark);
      expect(tooltipText()).toContain("Couldn't fetch since 28/11/2026");
    });

    it('a mark that is no tab stop lets its click select the item', async () => {
      const onRow = vi.fn();
      await act(async () =>
        ctx.root.render(
          <div onClick={onRow}>
            <StatusMark level="info" label="Retrying" focusable={false} />
          </div>,
        ),
      );
      const mark = ctx.host.querySelector('[data-slot="status-mark"]')!;
      await act(async () => (mark as HTMLElement).click());
      expect(onRow).toHaveBeenCalledOnce();
    });
  });

  describe('tooltip', () => {
    let host: HTMLDivElement;
    let root: Root;
    beforeEach(() => {
      host = document.createElement('div');
      document.body.appendChild(host);
      root = createRoot(host);
    });
    afterEach(async () => {
      await act(async () => root.unmount());
      host.remove();
    });

    it('says the hint when there is one, else the word', async () => {
      await act(async () =>
        root.render(
          <>
            <StatusMark
              level="warning"
              label="Couldn't fetch"
              hint="Couldn't fetch since 28/11/2026"
              open
            />
          </>,
        ),
      );
      expect(document.body.textContent).toContain(
        "Couldn't fetch since 28/11/2026",
      );
      await act(async () =>
        root.render(<StatusMark level="info" label="Retrying" open />),
      );
      expect(
        document.querySelector('[data-slot="tooltip-content"]')?.textContent,
      ).toContain('Retrying');
    });

    // At the top of a panel there is no room above the mark.
    it('opens under a mark that sits in a header', async () => {
      const side = () =>
        document
          .querySelector('[data-slot="tooltip-content"]')
          ?.getAttribute('data-side');
      await act(async () =>
        root.render(<StatusMark level="info" label="Differs" open />),
      );
      expect(side()).toBe('top');
      await act(async () =>
        root.render(
          <StatusMark level="info" label="Differs" side="bottom" open />,
        ),
      );
      expect(side()).toBe('bottom');
    });
  });
});

describe('StatusTag', () => {
  it.each([
    ['danger', 'destructive', 'circle-exclamation-point'],
    ['warning', 'warning', 'triangle-exclamation-point'],
    ['info', 'info', 'info'],
    ['success', 'success', 'circle-check'],
  ] as const)(
    '%s is a %s Badge with the row icon and the word',
    (level, variant, icon) => {
      const html = renderToStaticMarkup(
        <StatusTag level={level} label="Word" />,
      );
      expect(html).toContain(`data-variant="${variant}"`);
      expect(glyph(html)).toBe(icon);
      expect(html).toContain('Word');
    },
  );

  it('in progress is an info tag with a pulsing dot', () => {
    const html = renderToStaticMarkup(
      <StatusTag level="progress" label="Indexing…" />,
    );
    expect(html).toContain('data-variant="info"');
    expect(html).toContain('animate-pulse');
  });

  it('neutral is a grey tag with no icon', () => {
    const html = renderToStaticMarkup(
      <StatusTag level="neutral" label="Paused" />,
    );
    expect(html).toContain('data-variant="neutral"');
    expect(glyph(html)).toBeUndefined();
  });

  it('without a hint is a plain tag: no tooltip, no tab stop', () => {
    const html = renderToStaticMarkup(
      <StatusTag level="warning" label="Needs reconnecting" />,
    );
    expect(html).not.toContain('tabindex');
    expect(html).not.toContain('tooltip-trigger');
    expect(html).toContain('data-status-level="warning"');
  });

  // A long word cuts off instead of pushing the row; the site sets the cap.
  it('truncates a long word inside the max width the site passes', () => {
    const html = renderToStaticMarkup(
      <StatusTag
        level="warning"
        label="Waiting for an approval from the workspace owner"
        className="max-w-56"
      />,
    );
    const badge = html.match(/^<span[^>]*>/)?.[0] ?? '';
    expect(badge).toContain('max-w-56');
    expect(html).toMatch(
      /<span class="[^"]*\btruncate\b[^"]*">Waiting for an approval from the workspace owner<\/span>/,
    );
  });

  // A picker row mutes and sizes any svg without its own text-* and size-*
  // class; the tag's glyph keeps the 12px and the level's colour there.
  it.each([
    ['danger', 'text-destructive'],
    ['warning', 'text-warning'],
    ['info', 'text-info'],
    ['success', 'text-success'],
  ] as const)(
    'a %s tag keeps a 12px glyph in its colour inside a picker row',
    (level, text) => {
      const html = renderToStaticMarkup(
        <Command>
          <CommandList>
            <CommandItem value="row">
              <StatusTag level={level} label="Word" />
            </CommandItem>
          </CommandList>
        </Command>,
      );
      const svg = html.match(/<svg[^>]*class="([^"]*)"/)?.[1] ?? '';
      expect(svg.split(' ')).toEqual(expect.arrayContaining(['size-3', text]));
    },
  );

  describe('click', () => {
    const ctx = useHost();

    it('a tag with a tab stop keeps its click, so it never opens its row', async () => {
      const onRow = vi.fn();
      await act(async () =>
        ctx.root.render(
          <div onClick={onRow}>
            <StatusTag level="warning" label="Overdue" hint="Due 3 hours ago" />
          </div>,
        ),
      );
      const tag = ctx.host.querySelector('[data-status-level="warning"]')!;
      await act(async () => (tag as HTMLElement).click());
      expect(onRow).not.toHaveBeenCalled();
    });

    it.each([
      ['without a hint', {}],
      ['with focusable={false}', { hint: 'Due 3 hours ago', focusable: false }],
    ] as const)(
      'a tag %s lets its click through to the row',
      async (_, props) => {
        const onRow = vi.fn();
        await act(async () =>
          ctx.root.render(
            <div onClick={onRow}>
              <StatusTag level="warning" label="Overdue" {...props} />
            </div>,
          ),
        );
        const tag = ctx.host.querySelector('[data-status-level="warning"]')!;
        await act(async () => (tag as HTMLElement).click());
        expect(onRow).toHaveBeenCalledOnce();
      },
    );
  });

  describe('hint', () => {
    const ctx = useHost();

    it('makes the tag a tab stop with a focus ring that shows the hint', async () => {
      await act(async () =>
        ctx.root.render(
          <StatusTag
            level="danger"
            label="Paused"
            hint="Paused after 3 failed runs"
          />,
        ),
      );
      const tag = ctx.host.querySelector<HTMLElement>(
        '[data-status-level="danger"]',
      )!;
      expect(tag.getAttribute('tabindex')).toBe('0');
      expect(tag.className).toContain('focus-visible:ring-3');
      expect(tag.getAttribute('data-slot')).toBe('tooltip-trigger');
      asKeyboardFocus(tag);
      await act(async () => tag.focus());
      expect(tooltipText()).toContain('Paused after 3 failed runs');
    });

    it('opens on a touch tap', async () => {
      await act(async () =>
        ctx.root.render(
          <StatusTag level="warning" label="Overdue" hint="Due 3 hours ago" />,
        ),
      );
      const tag = ctx.host.querySelector('[data-status-level="warning"]')!;
      await touchTap(tag);
      expect(tooltipText()).toContain('Due 3 hours ago');
    });

    // A tap inside a row that is a button or a picker item belongs to the row.
    it('focusable={false} leaves a tap to the row', async () => {
      await act(async () =>
        ctx.root.render(
          <StatusTag
            level="neutral"
            label="Paused"
            hint="Paused by you"
            focusable={false}
          />,
        ),
      );
      const tag = ctx.host.querySelector('[data-status-level="neutral"]')!;
      await touchTap(tag);
      expect(tooltipText()).toBeNull();
    });

    it('focusable={false} drops the tab stop but still opens on hover', async () => {
      vi.useFakeTimers();
      try {
        await act(async () =>
          ctx.root.render(
            <StatusTag
              level="neutral"
              label="Paused"
              hint="Paused by you"
              focusable={false}
            />,
          ),
        );
        const tag = ctx.host.querySelector<HTMLElement>(
          '[data-status-level="neutral"]',
        )!;
        expect(tag.hasAttribute('tabindex')).toBe(false);
        expect(tag.className).not.toContain('focus-visible:ring-3');
        await act(async () => {
          tag.dispatchEvent(
            new PointerEvent('pointermove', {
              bubbles: true,
              pointerType: 'mouse',
            }),
          );
          vi.advanceTimersByTime(500);
        });
        expect(tooltipText()).toContain('Paused by you');
      } finally {
        vi.useRealTimers();
      }
    });
  });
});

describe('status levels', () => {
  it('a row shows its worst state: danger, warning, in progress, info', () => {
    expect(worstStatus(['info', 'warning'])).toBe('warning');
    expect(worstStatus(['info', 'progress'])).toBe('progress');
    expect(worstStatus(['success', 'danger', 'warning'])).toBe('danger');
    expect(worstStatus(['neutral', 'success'])).toBe('success');
    expect(worstStatus([])).toBeNull();
  });

  it('a mark, its tag and its Alert draw the same icon', () => {
    for (const level of ['danger', 'warning', 'info', 'success'] as const) {
      const { badge } = STATUS_LEVELS[level];
      const variant = badge as 'destructive' | 'warning' | 'info' | 'success';
      const alert = renderToStaticMarkup(<Alert variant={variant}>x</Alert>);
      const mark = renderToStaticMarkup(<StatusMark level={level} label="x" />);
      expect(glyph(alert)).toBe(glyph(mark));
    }
  });
});
