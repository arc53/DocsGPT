import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it } from 'vitest';

import SourceMarkdown, { type SourceLink } from './SourceMarkdown';

const render = (content: string, highlight?: string) =>
  renderToStaticMarkup(
    <SourceMarkdown content={content} highlight={highlight} />,
  );

describe('SourceMarkdown', () => {
  it('renders headings, lists and tables like a chat answer', () => {
    const html = render(
      '# Title\n\n- one\n- two\n\n| A | B |\n|---|---|\n| 1 | 2 |',
    );
    expect(html).toContain('<h1 class="mt-4 mb-2 text-xl font-semibold">');
    expect(html).toContain('list-outside list-disc pl-5');
    expect(html).toContain('<table');
    expect(html).toContain('overflow-x-auto');
  });

  it('marks every case-insensitive match of the highlight in text, not in code', () => {
    const html = render(
      'Nordhaven Logistics B.V. is a carrier; nordhaven logistics b.v. again. `Nordhaven Logistics B.V.`',
      'Nordhaven Logistics B.V.',
    );
    expect(html.match(/<mark/g)).toHaveLength(2);
    expect(html).toContain('>Nordhaven Logistics B.V.</mark>');
    expect(html).toContain('>nordhaven logistics b.v.</mark>');
    expect(html).toContain('<code');
  });

  it('treats the highlight as literal text, not a pattern', () => {
    const html = render('Assured+ tier and Assured tier', 'Assured+');
    expect(html.match(/<mark/g)).toHaveLength(1);
  });

  it('marks a Greek word ending in sigma in any case', () => {
    // A whole word lowercases its last Σ to the final ς, one letter to σ.
    const html = render('ΟΔΟΣ Αθηνάς and οδος', 'ΟΔΟΣ');
    expect(html.match(/<mark/g)).toHaveLength(2);
    expect(html).toContain('>ΟΔΟΣ</mark>');
    expect(html).toContain('>οδος</mark>');
  });

  it('renders no marks without a highlight or for a blank one', () => {
    expect(render('plain text')).not.toContain('<mark');
    expect(render('plain text', '  ')).not.toContain('<mark');
  });

  it('puts fenced code in a scrolling box, and keeps the pill for inline code', () => {
    const html = render(
      'Run `npm ci` first.\n\n```sh\nnpm ci\nnpm run build\n```',
    );
    const host = document.createElement('div');
    host.innerHTML = html;
    const pre = host.querySelector('pre')!;
    expect(pre.className).toContain('overflow-x-auto');
    expect(pre.className).toContain('border');
    expect(pre.textContent).toContain('npm run build');
    // The chip's line folding never reaches a fenced block's lines.
    expect(pre.className).toContain('[&>code]:whitespace-pre');
    expect(pre.querySelector('button')).toBeNull();
    // The shared chat chip (lib/markdown markdownCode), not a source-only look.
    expect(host.querySelector('p code')!.className).toContain('bg-accent');
    expect(host.querySelector('p code')!.className).toContain('rounded-md');
  });

  it('renders links as text-size links that keep the paragraph type', () => {
    const host = document.createElement('div');
    host.innerHTML = render('See [the guide](https://example.com) now.');
    const link = host.querySelector('a')!;
    expect(link.dataset.size).toBe('text');
    expect(link.className).not.toMatch(/\btext-sm\b|font-medium/);
  });

  describe('resolveLink', () => {
    const page =
      'See [leave](/people/leave.md) and [our site](https://arc53.com).';
    const withLinks = (resolve: (href: string) => SourceLink | null) =>
      renderToStaticMarkup(
        <MemoryRouter>
          <SourceMarkdown
            content={page}
            resolveLink={(href) =>
              href.startsWith('/') ? resolve(href) : null
            }
          />
        </MemoryRouter>,
      );

    it('opens an internal link in place as a button', () => {
      const html = withLinks(() => ({ onOpen: () => undefined }));
      expect(html).toMatch(/<button[^>]*type="button"[^>]*>leave<\/button>/);
      expect(html).not.toContain('href="/people/leave.md"');
    });

    it('routes an internal link inside the app, in the same tab', () => {
      const html = withLinks(() => ({ to: '/settings/knowledge?source=s1' }));
      const anchor = html.match(/<a[^>]*>leave<\/a>/)?.[0] ?? '';
      expect(anchor).toContain('href="/settings/knowledge?source=s1"');
      expect(anchor).not.toContain('target=');
    });

    it('reads a dead internal link as text', () => {
      const html = withLinks(() => 'text');
      expect(html).toContain('See leave and');
      expect(html).not.toContain('/people/leave.md');
    });

    it('keeps a web link a new-tab link', () => {
      const html = withLinks(() => 'text');
      expect(html).toContain('href="https://arc53.com" target="_blank"');
    });
  });
});
