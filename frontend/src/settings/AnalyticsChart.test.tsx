import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

type Tooltip = {
  opacity: number;
  caretX: number;
  caretY: number;
  dataPoints: { dataIndex: number; element: { width: number } }[];
};
type Chart = { width: number; height: number };

// What Chart.js would get; a canvas is not needed to read it.
const bar = vi.hoisted(() => ({
  renders: 0,
  props: null as null | {
    data: {
      datasets: {
        label: string;
        hidden: boolean;
        hoverBackgroundColor: string;
      }[];
    };
    options: {
      font: { family: string };
      interaction: { mode: string; intersect: boolean };
      plugins: {
        tooltip: {
          enabled: boolean;
          external: (context: { chart: Chart; tooltip: Tooltip }) => void;
        };
        barMarks: { format: (value: number) => string };
      };
      scales: {
        x: { grid: { display: boolean }; ticks: { maxRotation: number } };
        y: {
          grid: {
            lineWidth: number;
            color: (context: { tick?: { value: number } }) => string;
          };
          ticks: {
            maxTicksLimit: number;
            precision?: number;
            callback: (value: number) => string;
          };
        };
      };
    };
  },
}));
vi.mock('react-chartjs-2', async () => {
  const { memo } = await import('react');
  return {
    // Bar updates its canvas only when its props change.
    Bar: memo((props: NonNullable<typeof bar.props>) => {
      bar.props = props;
      bar.renders += 1;
      return null;
    }),
  };
});

import AnalyticsChart from './AnalyticsChart';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const DATA = {
  labels: ['1 Oct', '2 Oct'],
  datasets: [
    { label: 'Prompt', data: [14000, 0], backgroundColor: '#7d54d1' },
    { label: 'Generated', data: [3, 0], backgroundColor: '#2563eb' },
  ],
};
const ONE = { labels: DATA.labels, datasets: DATA.datasets.slice(0, 1) };

describe('AnalyticsChart', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    bar.renders = 0;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = (
    props: Partial<React.ComponentProps<typeof AnalyticsChart>> = {},
  ) =>
    act(() => root.render(<AnalyticsChart data={DATA} isStacked {...props} />));
  const point = (over: Partial<Tooltip> = {}) =>
    act(() =>
      bar.props!.options.plugins.tooltip.external({
        chart: { width: 400, height: 200 },
        tooltip: {
          opacity: 1,
          caretX: 100,
          caretY: 50,
          dataPoints: [{ dataIndex: 0, element: { width: 20 } }],
          ...over,
        },
      }),
    );
  const tip = () =>
    container.querySelector<HTMLElement>('[data-slot="chart-tooltip"]');
  const legend = () => Array.from(container.querySelectorAll('ul button'));

  it('draws clear lines across only, few numbers and level labels', () => {
    render();
    const { x, y } = bar.props!.options.scales;
    expect(x.grid.display).toBe(false);
    expect(x.ticks.maxRotation).toBe(0);
    expect(y.grid.lineWidth).toBe(1);
    // The line the bars stand on is stronger than the others.
    expect(y.grid.color({ tick: { value: 0 } })).toBe('#d9d9d9');
    expect(y.grid.color({ tick: { value: 5 } })).not.toBe('#d9d9d9');
    expect(y.ticks.maxTicksLimit).toBe(6);
    expect(y.ticks.precision).toBe(0);
    expect(y.ticks.callback(14000)).toBe('14,000');
    expect(bar.props!.options.plugins.barMarks.format(14000)).toBe('14,000');
  });

  it("draws the axes in the app's font", () => {
    document.body.style.setProperty('--font-sans', 'Inter');
    render();
    expect(bar.props!.options.font.family).toBe('Inter');
    document.body.style.removeProperty('--font-sans');
  });

  it('lets long names on the x axis turn', () => {
    render({ turnLabels: true });
    expect(bar.props!.options.scales.x.ticks.maxRotation).toBe(50);
  });

  it('writes the axis its own way, in parts of one where a value has them', () => {
    render({ formatTick: (value) => `$${value}` });
    const { ticks } = bar.props!.options.scales.y;
    expect(ticks.callback(0.5)).toBe('$0.5');
    expect(ticks.precision).toBeUndefined();
  });

  it('reads a diverging chart as counts either side of a marked zero line', () => {
    render({ diverging: true });
    const { y } = bar.props!.options.scales;
    expect(y.ticks.callback(-3)).toBe('3');
    expect(y.grid.color({ tick: { value: 0 } })).toBe('#6b6b6b');
  });

  it('names the series in a legend that hides and shows them', () => {
    render();
    expect(legend().map((item) => item.textContent)).toEqual([
      'Prompt',
      'Generated',
    ]);
    act(() => (legend()[0] as HTMLButtonElement).click());
    expect(legend()[0].getAttribute('aria-pressed')).toBe('false');
    expect(bar.props!.data.datasets.map(({ hidden }) => hidden)).toEqual([
      true,
      false,
    ]);
    point();
    expect(tip()!.textContent).toBe('1 OctGenerated3');
    act(() => (legend()[0] as HTMLButtonElement).click());
    expect(bar.props!.data.datasets[0].hidden).toBe(false);
  });

  it('tells a series called like the folded one apart from it', () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const [prompt, generated] = DATA.datasets;
    render({
      data: {
        ...DATA,
        datasets: [
          { ...prompt, label: 'Other' },
          { ...generated, label: 'Other' },
        ],
      },
    });
    act(() => (legend()[1] as HTMLButtonElement).click());
    expect(bar.props!.data.datasets.map(({ hidden }) => hidden)).toEqual([
      false,
      true,
    ]);
    act(() => (legend()[1] as HTMLButtonElement).click());
    point();
    expect(tip()!.textContent).toBe('1 OctOther14,000Other3');
    expect(error).not.toHaveBeenCalled();
    error.mockRestore();
  });

  it('shows a series again when the chart draws others in its place', () => {
    render();
    act(() => (legend()[0] as HTMLButtonElement).click());
    render({
      data: {
        ...ONE,
        datasets: [{ ...ONE.datasets[0], label: 'Cost' }],
      },
    });
    expect(bar.props!.data.datasets[0].hidden).toBe(false);
  });

  it('gives a name that is cut off in full on hover', () => {
    render();
    expect(
      legend().map((item) =>
        item.querySelector('.truncate')!.getAttribute('title'),
      ),
    ).toEqual(['Prompt', 'Generated']);
  });

  it('draws no legend for one series, or when the caller names them', () => {
    render({ data: ONE });
    expect(legend()).toHaveLength(0);
    render({ legend: false });
    expect(legend()).toHaveLength(0);
  });

  it('names the only series of a grouping', () => {
    render({ data: ONE, grouped: true });
    expect(legend().map((item) => item.textContent)).toEqual([
      ONE.datasets[0].label,
    ]);
  });

  it('lists every series of the column under the pointer', () => {
    render({ tooltipFooter: (index) => `footer ${index}` });
    const { interaction, plugins } = bar.props!.options;
    expect(interaction).toEqual({ mode: 'index', intersect: false });
    expect(plugins.tooltip.enabled).toBe(false);
    expect(tip()).toBeNull();

    const renders = bar.renders;
    point();
    expect(tip()!.textContent).toBe('1 OctPrompt14,000Generated3footer 0');
    // The canvas is not drawn again for it.
    expect(bar.renders).toBe(renders);
    point({ opacity: 0 });
    expect(tip()).toBeNull();
  });

  it('leaves out series that are zero, unless the whole column is', () => {
    render({
      data: {
        labels: ['a', 'b'],
        datasets: [
          { ...DATA.datasets[0], data: [0, 0] },
          { ...DATA.datasets[1], data: [2, 0] },
        ],
      },
    });
    point();
    expect(tip()!.textContent).toBe('aGenerated2');
    point({ dataPoints: [{ dataIndex: 1, element: { width: 20 } }] });
    expect(tip()!.textContent).toBe('bPrompt0Generated0');
  });

  it('keeps the tooltip beside the column, on the side with more room', () => {
    const side = (name: string) =>
      tip()!.style.getPropertyValue(`--tip-${name}`);
    render();
    point();
    expect([side('left'), side('right')]).toEqual(['118px', 'auto']);
    point({ caretX: 300 });
    expect([side('left'), side('right')]).toEqual(['auto', '118px']);
  });
});
