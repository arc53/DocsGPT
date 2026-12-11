import { useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import {
  BarController,
  BarElement,
  CategoryScale,
  Chart as ChartJS,
  Legend,
  LineController,
  LineElement,
  LinearScale,
  PointElement,
  Title,
  Tooltip,
} from 'chart.js';
import { Bar, Line } from 'react-chartjs-2';
import { Download } from 'lucide-react';

import { hoverColor, readCssVar, useChartPalette } from '../utils/chartUtils';
import { Alert, AlertDescription } from './ui/alert';
import { Button } from './ui/button';
import { CodeBlock, CodeFrame } from './ui/code-block';
import { parseChartSpec, type ChartSpec } from './chartSpec';
import { ChartRendererProps } from './types';

ChartJS.register(
  BarController,
  BarElement,
  CategoryScale,
  Legend,
  LineController,
  LineElement,
  LinearScale,
  PointElement,
  Title,
  Tooltip,
);

/**
 * Renders a ``chart`` fenced block as an interactive Chart.js chart in the
 * answer. An invalid or unsupported spec keeps the original code block and
 * says why, exactly like a Mermaid diagram that fails to draw.
 */
const ChartRenderer: React.FC<ChartRendererProps> = ({ code }) => {
  const { t } = useTranslation();
  const palette = useChartPalette();
  const foreground = readCssVar('--foreground', '#0a0a0a');
  const containerRef = useRef<HTMLDivElement>(null);
  const result = useMemo(() => parseChartSpec(code), [code]);
  const errorMessage = result.ok ? null : t(`chart.errors.${result.code}`);

  const chart = useMemo(() => {
    if (!result.ok) return null;
    const spec: ChartSpec = result.spec;
    const isLine = spec.type === 'line';
    const labelOf = (index: number): string =>
      spec.datasets[index].label ?? t('chart.series', { number: index + 1 });
    const colorOf = (index: number): string =>
      palette.series[index % palette.series.length];

    const options = {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: {
          display: spec.datasets.length > 1,
          labels: { color: palette.mutedForeground },
        },
        title: {
          display: Boolean(spec.title),
          text: spec.title ?? '',
          color: foreground,
        },
        tooltip: { enabled: true },
      },
      scales: {
        x: {
          grid: { lineWidth: 0.2, color: palette.border },
          border: { width: 0.2, color: palette.border },
          ticks: { color: palette.mutedForeground },
        },
        y: {
          beginAtZero: true,
          grid: { lineWidth: 0.2, color: palette.border },
          border: { width: 0.2, color: palette.border },
          ticks: { color: palette.mutedForeground },
          title: {
            display: Boolean(spec.yLabel),
            text: spec.yLabel ?? '',
            color: palette.mutedForeground,
          },
        },
      },
    };

    const datasets = spec.datasets.map((dataset, index) => {
      const color = colorOf(index);
      return isLine
        ? {
            label: labelOf(index),
            data: dataset.data,
            borderColor: color,
            backgroundColor: color,
            pointBackgroundColor: color,
            borderWidth: 2,
            pointRadius: 3,
            tension: 0.3,
            fill: false,
          }
        : {
            label: labelOf(index),
            data: dataset.data,
            backgroundColor: color,
            hoverBackgroundColor: hoverColor(color),
            borderRadius: 4,
          };
    });

    return { spec, datasets, options };
  }, [result, palette, foreground, t]);

  const downloadPng = (): void => {
    const canvas = containerRef.current?.querySelector('canvas');
    if (!canvas) return;
    try {
      const link = document.createElement('a');
      link.href = canvas.toDataURL('image/png');
      link.download = 'chart.png';
      document.body.appendChild(link);
      link.click();
      link.remove();
    } catch (error) {
      console.error('Failed to export chart as PNG:', error);
    }
  };

  return (
    <CodeFrame
      label="chart"
      copyText={String(code).replace(/\n$/, '')}
      actions={
        chart ? (
          <Button
            type="button"
            variant="ghost-muted"
            size="xs"
            onClick={downloadPng}
          >
            <Download aria-hidden="true" />
            {t('chart.downloadPng')}
          </Button>
        ) : undefined
      }
    >
      <div className="bg-card">
        {chart ? (
          <div
            ref={containerRef}
            role="img"
            aria-label={chart.spec.title ?? t('chart.label')}
            className="h-80 w-full p-4"
          >
            {chart.spec.type === 'bar' ? (
              <Bar
                data={{ labels: chart.spec.labels, datasets: chart.datasets }}
                options={chart.options}
              />
            ) : (
              <Line
                data={{ labels: chart.spec.labels, datasets: chart.datasets }}
                options={chart.options}
              />
            )}
          </div>
        ) : (
          <>
            <Alert variant="destructive" className="m-2 w-auto">
              <AlertDescription className="wrap-break-word whitespace-normal">
                {errorMessage}
              </AlertDescription>
            </Alert>
            <div className="p-4">
              <CodeBlock surface="bare" maxHeight="lg">
                {code}
              </CodeBlock>
            </div>
          </>
        )}
      </div>
    </CodeFrame>
  );
};

export default ChartRenderer;
