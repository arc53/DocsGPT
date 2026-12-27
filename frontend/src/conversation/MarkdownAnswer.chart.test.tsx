import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('../hooks', () => ({ useDarkTheme: () => [false, vi.fn()] }));
vi.mock('../components/MermaidRenderer', () => ({
  default: () => null,
}));
vi.mock('react-chartjs-2', () => ({
  Bar: () => null,
  Line: () => null,
}));

import MarkdownAnswer from './MarkdownAnswer';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const chart = [
  '```chart',
  JSON.stringify({
    type: 'bar',
    labels: ['Q1', 'Q2'],
    datasets: [
      { label: 'Sales', data: [12, 18] },
      { label: 'Services', data: [8, 10] },
    ],
  }),
  '```',
].join('\n');

describe('MarkdownAnswer chart interactions', () => {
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

  const render = (content: string, isStreaming: boolean) => {
    act(() =>
      root.render(
        <MarkdownAnswer content={content} isStreaming={isStreaming} />,
      ),
    );
  };

  it.each([false, true])(
    'preserves a legend selection when more of the answer arrives (nested: %s)',
    (nested) => {
      const diagram = nested
        ? chart
            .split('\n')
            .map((line) => '> ' + line)
            .join('\n')
        : chart;
      const content = ['Intro.', diagram, 'More text.'].join('\n\n');

      render(content, true);
      const legend = () =>
        container.querySelector<HTMLButtonElement>('button[aria-pressed]')!;
      expect(legend().getAttribute('aria-pressed')).toBe('true');
      act(() => legend().click());
      expect(legend().getAttribute('aria-pressed')).toBe('false');

      const complete = [content, chart, 'The end.'].join('\n\n');
      render(complete, true);
      expect(
        container.querySelectorAll('button[aria-pressed]').length,
      ).toBeGreaterThan(2);
      expect(legend().getAttribute('aria-pressed')).toBe('false');

      render(complete, false);
      expect(legend().getAttribute('aria-pressed')).toBe('false');
    },
  );
});
