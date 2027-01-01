import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('../hooks', () => ({ useDarkTheme: () => [false, vi.fn()] }));
vi.mock('../components/MermaidRenderer', () => ({ default: () => null }));
vi.mock('../components/CopyButton', () => ({ default: () => null }));

import MarkdownAnswer from './MarkdownAnswer';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const artifacts = [
  {
    id: '9d28fc58-f02f-4d78-a45d-143f60d580e4',
    label: 'summer_sweep_up.pdf',
    filename: 'summer_sweep_up.pdf',
    toolName: 'artifact_generator',
    ref: 'A3',
  },
  { id: 'n1', label: 'Notes', toolName: 'notes', ref: 'A4' },
];

describe('MarkdownAnswer sandbox: links', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  function render(content: string, onOpenArtifact = vi.fn()) {
    act(() => {
      root.render(
        <MarkdownAnswer
          content={content}
          artifacts={artifacts}
          onOpenArtifact={onOpenArtifact}
        />,
      );
    });
    return onOpenArtifact;
  }

  it('renders an artifact sandbox link as a button that opens the artifact', () => {
    const onOpenArtifact = render(
      '[Download the PDF](sandbox:/artifact/A3)',
      vi.fn(),
    );

    expect(container.querySelector('a')).toBeNull();
    const button = container.querySelector('button');
    expect(button?.textContent).toBe('Download the PDF');

    act(() => {
      button?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(onOpenArtifact).toHaveBeenCalledWith({
      id: '9d28fc58-f02f-4d78-a45d-143f60d580e4',
      toolName: 'artifact_generator',
      kind: 'pdf',
    });
  });

  // It has no file name, so its tool says what it is.
  it('opens a linked note as a note', () => {
    const onOpenArtifact = render('[my notes](artifact:A4)');
    act(() => container.querySelector('button')!.click());
    expect(onOpenArtifact).toHaveBeenCalledWith({
      id: 'n1',
      toolName: 'notes',
      kind: 'note',
    });
  });

  it('updates links and images when only the saved version changes', () => {
    const onOpenArtifact = vi.fn();
    for (const version of [1, 2]) {
      act(() => {
        root.render(
          <MarkdownAnswer
            content="[PDF](artifact:A3) ![preview](sandbox:/mnt/data/summer_sweep_up.pdf)"
            artifacts={[{ ...artifacts[0], version }]}
            onOpenArtifact={onOpenArtifact}
          />,
        );
      });
      const buttons = container.querySelectorAll('button');
      expect(buttons).toHaveLength(2);
      act(() => buttons.forEach((button) => button.click()));
      const request = {
        id: artifacts[0].id,
        toolName: 'artifact_generator',
        kind: 'pdf',
        version,
      };
      expect(onOpenArtifact.mock.calls).toEqual([[request], [request]]);
      onOpenArtifact.mockClear();
    }
  });

  it('keeps generated links inert in a read-only chat', () => {
    act(() => {
      root.render(
        <MarkdownAnswer content="[PDF](artifact:A3)" artifacts={artifacts} />,
      );
    });
    expect(container.textContent).toContain('PDF');
    expect(container.querySelector('a, button')).toBeNull();
  });

  // Observed live against gpt-5.6-terra with no prompt rule in place.
  it('renders an artifact: ref as the chip button too', () => {
    const onOpenArtifact = render(
      'Your report is ready: [Download **Q3 Notes**](artifact:A3)',
      vi.fn(),
    );
    expect(container.querySelector('a')).toBeNull();
    act(() => {
      container
        .querySelector('button')
        ?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(onOpenArtifact).toHaveBeenCalledOnce();
  });

  it('recovers a fabricated /mnt/data path by filename', () => {
    const onOpenArtifact = render(
      '[Download](sandbox:/mnt/data/summer_sweep_up.pdf)',
      vi.fn(),
    );
    act(() => {
      container
        .querySelector('button')
        ?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(onOpenArtifact).toHaveBeenCalledOnce();
  });

  // Before the fix this rendered `<a href="" target="_blank">`, which reopens
  // the app in a new tab — the "the download failed" experience.
  it('renders an unresolvable sandbox link as plain text, never an anchor', () => {
    render('[Download the PDF](sandbox:/tmp/never_existed.pdf)');

    expect(container.querySelector('a')).toBeNull();
    expect(container.querySelector('button')).toBeNull();
    expect(container.textContent).toContain('Download the PDF');
  });

  // Renders mid-sentence, so it must not become a filled 36px pill with
  // violet text on a violet background, and must wrap with the prose.
  it('renders the artifact link inline, not as a filled pill', () => {
    render('Here is [the report](artifact:A3) for you.');
    const button = container.querySelector('button');
    const className = button?.getAttribute('class') ?? '';
    expect(className).not.toMatch(/\bbg-primary\b/);
    expect(className).not.toMatch(/\bh-9\b/);
    // size="text" makes a bare label inline text that wraps.
    expect(className).toContain('not-has-[>svg]:inline');
    expect(className).toContain('not-has-[>svg]:whitespace-normal');
  });

  it('leaves ordinary links alone', () => {
    render('[docs](https://docs.docsgpt.cloud/)');

    const anchor = container.querySelector('a');
    expect(anchor?.getAttribute('href')).toBe('https://docs.docsgpt.cloud/');
    expect(anchor?.getAttribute('target')).toBe('_blank');
  });

  // Tailwind's preflight leaves a bare <a> looking like the text around it.
  it('draws an ordinary link as a text link that says it opens a new tab', () => {
    render('See the [Docker setup](https://docs.docsgpt.cloud/) first.');

    const anchor = container.querySelector('a');
    expect(anchor?.dataset.slot).toBe('button');
    expect(anchor?.dataset.variant).toBe('link');
    expect(anchor?.dataset.size).toBe('text');
    expect(anchor?.textContent).toBe('Docker setup');

    // A hidden description: read by screen readers, never copied with the text.
    const hintId = anchor?.getAttribute('aria-describedby') ?? '';
    const hint = hintId ? document.getElementById(hintId) : null;
    expect(hint?.hidden).toBe(true);
    expect(hint?.textContent).toBe('conversation.opensInNewTab');
  });

  // Links with no URL text in the markdown: email autolinks (GFM links a bare
  // address too) and shortcut references.
  it.each([
    ['an email autolink', 'Write to <user@example.com> today.'],
    ['a bare email address', 'Write to user@example.com today.'],
    ['a shortcut reference', 'See [the docs].\n\n[the docs]: /docs'],
  ])('points %s at a hint that exists', (_, content) => {
    render(content);

    const anchor = container.querySelector('a');
    const hintId = anchor?.getAttribute('aria-describedby') ?? '';
    expect(hintId).not.toBe('');
    expect(document.getElementById(hintId)?.textContent).toBe(
      'conversation.opensInNewTab',
    );
  });

  it('still blocks javascript: urls', () => {
    render('[click](javascript:alert&#40;1&#41;)');
    expect(container.querySelector('a')?.getAttribute('href')).toBe('');
  });
});

describe('MarkdownAnswer sandbox: images and scheme-less paths', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  function render(content: string, onOpenArtifact = vi.fn()) {
    act(() => {
      root.render(
        <MarkdownAnswer
          content={content}
          artifacts={artifacts}
          onOpenArtifact={onOpenArtifact}
        />,
      );
    });
    return onOpenArtifact;
  }

  // `![chart](sandbox:...)` is how models announce a plot. urlTransform runs
  // over `src` too, so without an `img` renderer the scheme reached the DOM.
  it('turns a sandbox image into the chip instead of a broken image', () => {
    const onOpenArtifact = render(
      '![the sweep](sandbox:/mnt/data/summer_sweep_up.pdf)',
    );

    expect(container.querySelector('img')).toBeNull();
    const button = container.querySelector('button');
    expect(button?.textContent).toBe('the sweep');

    act(() => {
      button?.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(onOpenArtifact).toHaveBeenCalledWith({
      id: '9d28fc58-f02f-4d78-a45d-143f60d580e4',
      toolName: 'artifact_generator',
      kind: 'pdf',
    });
  });

  it('drops an unresolvable sandbox image rather than rendering a broken one', () => {
    render('![missing](sandbox:/mnt/data/nope.png)');

    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).toContain('missing');
  });

  it('leaves a real image URL alone', () => {
    render('![logo](https://example.com/logo.png)');

    expect(container.querySelector('img')?.getAttribute('src')).toBe(
      'https://example.com/logo.png',
    );
  });

  it('resolves a bare /mnt/data path to the chip', () => {
    render('[the report](/mnt/data/summer_sweep_up.pdf)');

    expect(container.querySelector('a')).toBeNull();
    expect(container.querySelector('button')?.textContent).toBe('the report');
  });

  it('resolves a file: URL to the chip instead of a blank href', () => {
    render('[the report](file:///mnt/data/summer_sweep_up.pdf)');

    expect(container.querySelector('a')).toBeNull();
    expect(container.querySelector('button')?.textContent).toBe('the report');
  });

  it('leaves an ordinary relative link untouched', () => {
    render('[docs](/docs/getting-started)');

    const anchor = container.querySelector('a');
    expect(anchor?.getAttribute('href')).toBe('/docs/getting-started');
  });

  it('still blocks javascript: URLs', () => {
    render('[click](javascript:alert(1))');

    expect(container.querySelector('a')?.getAttribute('href')).toBe('');
  });
});
