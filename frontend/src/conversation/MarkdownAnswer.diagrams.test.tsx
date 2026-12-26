import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const mocks = vi.hoisted(() => ({
  dark: false,
  renderDiagram: vi.fn(),
}));

vi.mock('../hooks', () => ({ useDarkTheme: () => [mocks.dark] }));
vi.mock('react-redux', () => ({ useSelector: () => 'idle' }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../components/mermaidSecurity', () => ({
  renderMermaidDiagram: mocks.renderDiagram,
}));
vi.mock('react-chartjs-2', () => ({ Bar: () => null, Line: () => null }));

import MarkdownAnswer from './MarkdownAnswer';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const chart = [
  '```chart',
  JSON.stringify({
    type: 'bar',
    labels: ['A'],
    datasets: [
      { label: 'Sales', data: [1] },
      { label: 'Services', data: [2] },
    ],
  }),
  '```',
].join('\n');

describe('diagram view state in Markdown answers', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    mocks.dark = false;
    mocks.renderDiagram.mockResolvedValue({ svg: '<svg></svg>' });
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  async function render(content: string, isStreaming = false) {
    await act(async () => {
      root.render(
        <MarkdownAnswer content={content} isStreaming={isStreaming} />,
      );
    });
  }

  it('preserves Mermaid code view and zoom when a later chart arrives', async () => {
    const content = 'Intro\n\n```mermaid\nflowchart LR\nA --> B\n```';
    await render(content);
    const codeButton = () =>
      container.querySelector<HTMLButtonElement>(
        'button[aria-label="mermaid.code"]',
      )!;
    await act(async () => codeButton().click());
    expect(codeButton().getAttribute('aria-pressed')).toBe('true');

    const host = () =>
      container.querySelector<HTMLElement>('pre[id^="mermaid-"]')!;
    const hover = async () => {
      await act(async () => {
        host().parentElement!.dispatchEvent(
          new MouseEvent('mouseover', { bubbles: true }),
        );
      });
    };
    await hover();
    const zoomButton = container.querySelector<HTMLButtonElement>(
      'button[aria-label="mermaid.increaseZoom"]',
    )!;
    await act(async () => zoomButton.click());
    expect(host().style.transform).toBe('scale(2.5)');

    // If a response resumes streaming, its Mermaid controls are hidden
    // until it finishes. A later chart must not replace the diagram instance.
    await render(content + '\n\n' + chart, true);
    await render(content + '\n\n' + chart);
    expect(codeButton().getAttribute('aria-pressed')).toBe('true');
    await hover();
    expect(host().style.transform).toBe('scale(2.5)');
    expect(container.textContent).toContain('Sales');
  });

  it.each(['- ', '1. '])(
    'preserves chart selection after a theme change in a %s list',
    async (marker) => {
      const indent = ' '.repeat(marker.length);
      const content =
        marker +
        'Results\n\n' +
        chart
          .split('\n')
          .map((line) => indent + line)
          .join('\n');
      await render(content);
      const sales = () =>
        [
          ...container.querySelectorAll<HTMLButtonElement>(
            'li button[aria-pressed]',
          ),
        ].find((button) => button.textContent === 'Sales')!;
      expect(sales().getAttribute('aria-pressed')).toBe('true');
      await act(async () => sales().click());
      expect(sales().getAttribute('aria-pressed')).toBe('false');
      mocks.dark = true;
      await render(content);
      expect(sales().getAttribute('aria-pressed')).toBe('false');
    },
  );
});
