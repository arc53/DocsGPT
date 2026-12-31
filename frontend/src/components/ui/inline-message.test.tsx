import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { InlineMessage } from './inline-message';

/** The lucide class each level's glyph carries, and the level's text colour. */
const LEVELS = [
  { level: 'danger', glyph: 'lucide-circle-alert', colour: 'text-destructive' },
  { level: 'warning', glyph: 'lucide-triangle-alert', colour: 'text-warning' },
  { level: 'info', glyph: 'lucide-info', colour: 'text-info' },
] as const;

describe('InlineMessage', () => {
  it.each(LEVELS)(
    'draws the $level glyph, hidden, before the sentence in $colour',
    ({ level, glyph, colour }) => {
      const html = renderToStaticMarkup(
        <InlineMessage level={level}>Try again in a minute.</InlineMessage>,
      );
      expect(html).toMatch(
        new RegExp(`^<p[^>]*class="[^"]*\\b${colour}\\b[^"]*"`),
      );
      expect(html).toMatch(/^<p[^>]*class="[^"]*\btext-xs\b/);
      expect(html).toMatch(
        new RegExp(
          `<svg[^>]*class="[^"]*${glyph}[^"]*"[^>]*aria-hidden="true"`,
        ),
      );
      expect(html).toMatch(/<svg[^>]*class="[^"]*\bsize-3\.5\b/);
      expect(html.indexOf('<svg')).toBeLessThan(
        html.indexOf('Try again in a minute.'),
      );
    },
  );

  it('is a paragraph with role alert and a slot', () => {
    const html = renderToStaticMarkup(
      <InlineMessage level="danger">Failed to load the list.</InlineMessage>,
    );
    expect(html.startsWith('<p')).toBe(true);
    expect(html).toContain('role="alert"');
    expect(html).toContain('data-slot="inline-message"');
    expect(html).toContain('data-level="danger"');
  });

  it('has no box: no border, background or padding', () => {
    const html = renderToStaticMarkup(
      <InlineMessage level="warning">Too many requests.</InlineMessage>,
    );
    expect(html).not.toMatch(/class="[^"]*\b(border|bg-|p[xy]?-|rounded)/);
  });

  it('lets the caller override the role', () => {
    const html = renderToStaticMarkup(
      <InlineMessage level="info" role="status">
        This link has no secret.
      </InlineMessage>,
    );
    expect(html).toContain('role="status"');
    expect(html).not.toContain('role="alert"');
  });

  it('merges a layout className and forwards other props', () => {
    const html = renderToStaticMarkup(
      <InlineMessage level="danger" className="basis-full" id="reveal-error">
        Couldn&apos;t load the secret.
      </InlineMessage>,
    );
    expect(html).toMatch(/^<p[^>]*class="[^"]*\bbasis-full\b[^"]*"/);
    expect(html).toMatch(/^<p[^>]*class="[^"]*\btext-destructive\b/);
    expect(html).toContain('id="reveal-error"');
  });
});
