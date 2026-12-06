import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';

import { Alert } from './alert';
import { STATUS_LEVELS, worstStatus } from './status-level';
import { StatusMark, StatusTag } from './status-mark';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

/** The lucide class an icon renders with (TriangleAlert: `lucide-triangle-exclamation-point`). */
const glyph = (html: string) => html.match(/lucide-([a-z-]+)/)?.[1];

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
