import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const chartProps = vi.hoisted(() => ({
  bar: null as Record<string, unknown> | null,
  line: null as Record<string, unknown> | null,
}));

vi.mock('react-chartjs-2', () => {
  const chart = (kind: 'bar' | 'line') => {
    const Component = (props: Record<string, unknown>) => {
      chartProps[kind] = props;
      return null;
    };
    Component.displayName = kind;
    return Component;
  };
  return { Bar: chart('bar'), Line: chart('line') };
});

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { number?: number }) =>
      opts?.number ? `${key} ${opts.number}` : key,
  }),
}));

import ChartRenderer from './ChartRenderer';

const BAR_SPEC = JSON.stringify({
  type: 'bar',
  title: 'Revenue',
  labels: ['Q1', 'Q2'],
  datasets: [{ label: '2025', data: [12, 18] }],
  yLabel: 'EUR',
});

describe('ChartRenderer', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    chartProps.bar = null;
    chartProps.line = null;
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  });

  const render = async (code: string) => {
    await act(async () => {
      root.render(<ChartRenderer code={code} />);
    });
  };

  it('renders a valid bar spec with the app theme colours', async () => {
    await render(BAR_SPEC);

    expect(chartProps.bar).not.toBeNull();
    expect(chartProps.bar?.data).toEqual({
      labels: ['Q1', 'Q2'],
      datasets: [
        expect.objectContaining({
          label: '2025',
          data: [12, 18],
          backgroundColor: '#7d54d1',
        }),
      ],
    });
    const options = chartProps.bar?.options as {
      plugins: { title: { text: string }; tooltip: { enabled: boolean } };
    };
    expect(options).toHaveProperty('animation', false);
    expect(options.plugins.title.text).toBe('Revenue');
    expect(options.plugins.tooltip.enabled).toBe(true);
    expect(container.textContent).not.toContain('chart.errors');
  });

  it('shows small values in full in the tooltip', async () => {
    await render(BAR_SPEC);
    const { label } = (
      chartProps.bar?.options as {
        plugins: {
          tooltip: { callbacks: { label: (item: unknown) => string } };
        };
      }
    ).plugins.tooltip.callbacks;
    expect(label({ dataset: { label: 'USD' }, raw: 0.0004 })).toBe(
      `USD: ${(0.0004).toLocaleString(undefined, { maximumFractionDigits: 20 })}`,
    );
  });

  it('renders a line spec through the line chart', async () => {
    await render(JSON.stringify({ ...JSON.parse(BAR_SPEC), type: 'line' }));
    expect(chartProps.line).not.toBeNull();
    expect(chartProps.bar).toBeNull();
  });

  it('keeps the code and shows an error for an unsupported spec', async () => {
    const code = '{"type":"pie","labels":["A"],"datasets":[{"data":[1]}]}';
    await render(code);

    expect(chartProps.bar).toBeNull();
    expect(container.textContent).toContain('chart.errors.unsupportedType');
    expect(container.querySelector('pre')?.textContent).toContain('"pie"');
  });

  it('keeps the code and shows an error for malformed JSON', async () => {
    await render('{not json');
    expect(container.textContent).toContain('chart.errors.invalidJson');
    expect(container.querySelector('pre')?.textContent).toContain('{not json');
  });

  it('shows the original code instead of plotting an overflowing aggregate', async () => {
    const code = JSON.stringify({
      type: 'bar',
      labels: ['A', 'B'],
      datasets: [
        ...Array.from({ length: 4 }, () => ({ data: [1.6e308, 0] })),
        { data: [1e308, 0] },
        { data: [1e308, 0] },
      ],
    });
    await render(code);
    expect(chartProps.bar).toBeNull();
    expect(container.textContent).toContain('chart.errors.invalidShape');
    expect(container.querySelector('pre')?.textContent).toContain(code);
  });

  it('downloads a PNG with a background and the visible series legend', async () => {
    const fillRect = vi.fn();
    const drawImage = vi.fn();
    const fillText = vi.fn();
    const context = { fillRect, drawImage, fillText };
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
      context as unknown as CanvasRenderingContext2D,
    );
    const toDataURL = vi
      .spyOn(HTMLCanvasElement.prototype, 'toDataURL')
      .mockReturnValue('data:image/png;base64,abc');
    const click = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {});

    await render(
      JSON.stringify({
        ...JSON.parse(BAR_SPEC),
        datasets: [
          { label: 'Sales', data: [10, 8] },
          { label: 'Services', data: [15, 16] },
        ],
      }),
    );
    const source = document.createElement('canvas');
    container.querySelector('[role="img"]')?.appendChild(source);
    const hidden = container.querySelector<HTMLButtonElement>(
      'button[aria-pressed]',
    );
    await act(async () => hidden?.click());
    const button = Array.from(container.querySelectorAll('button')).find(
      (element) => element.textContent === 'chart.downloadPng',
    );
    expect(button).not.toBeUndefined();

    await act(async () => button?.click());

    expect(fillRect).toHaveBeenNthCalledWith(
      1,
      0,
      0,
      source.width,
      expect.any(Number),
    );
    expect(drawImage).toHaveBeenCalledWith(source, 0, 0);
    expect(fillText).toHaveBeenCalledTimes(1);
    expect(fillText).toHaveBeenCalledWith(
      'Services',
      expect.any(Number),
      expect.any(Number),
      expect.any(Number),
    );
    expect(toDataURL).toHaveBeenCalledTimes(1);
    expect(click).toHaveBeenCalledTimes(1);
  });

  it('draws its header on answer-surface like a chat code block', async () => {
    await render(BAR_SPEC);
    const frame = container.firstElementChild as HTMLElement;
    const header = frame.firstElementChild as HTMLElement;
    expect(header.textContent).toContain('chart.label');
    expect(header.className).toContain('bg-answer-surface');
  });
  it('offers native legend toggles outside the image and tracks each dataset', async () => {
    await render(
      JSON.stringify({
        ...JSON.parse(BAR_SPEC),
        datasets: [
          { label: 'Sales', data: [10, 8] },
          { label: 'Services', data: [15, 16] },
        ],
      }),
    );
    const buttons = [
      ...container.querySelectorAll<HTMLButtonElement>('button[aria-pressed]'),
    ];
    const [sales] = buttons;
    expect(buttons.map((button) => button.textContent)).toEqual([
      'Sales',
      'Services',
    ]);
    expect(sales.closest('[role="img"]')).toBeNull();
    expect(sales.getAttribute('aria-pressed')).toBe('true');
    sales.focus();
    expect(document.activeElement).toBe(sales);

    await act(async () => sales.click());
    expect(sales.getAttribute('aria-pressed')).toBe('false');
    expect(chartProps.bar?.data).toMatchObject({
      datasets: [{ hidden: true }, { hidden: false }],
    });
    await act(async () => sales.click());
    expect(sales.getAttribute('aria-pressed')).toBe('true');
    expect(chartProps.bar?.data).toMatchObject({
      datasets: [{ hidden: false }, { hidden: false }],
    });
  });
});
