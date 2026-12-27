import { useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import {
  BarController,
  BarElement,
  CategoryScale,
  Chart as ChartJS,
  LineController,
  LineElement,
  LinearScale,
  PointElement,
  Title,
  Tooltip,
  type TooltipItem,
} from 'chart.js';
import { Bar, Line } from 'react-chartjs-2';
import { Download } from 'lucide-react';

import { cn } from '@/lib/utils';

import { hoverColor, readCssVar, useChartPalette } from '../utils/chartUtils';
import { Alert, AlertDescription } from './ui/alert';
import { Button } from './ui/button';
import { CodeBlock, CodeFrame } from './ui/code-block';
import { foldChartDatasets, parseChartSpec } from './chartSpec';
import { ChartRendererProps } from './types';

ChartJS.register(
  BarController,
  BarElement,
  CategoryScale,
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
const SERIES_SWATCHES = [
  'bg-chart-1',
  'bg-chart-2',
  'bg-chart-3',
  'bg-chart-4',
  'bg-chart-5',
];

const ChartContent: React.FC<ChartRendererProps> = ({ code }) => {
  const { t } = useTranslation();
  const palette = useChartPalette();
  const foreground = readCssVar('--foreground', '#0a0a0a');
  const containerRef = useRef<HTMLDivElement>(null);
  const [hiddenSeries, setHiddenSeries] = useState<Set<number>>(new Set());
  const result = useMemo(() => parseChartSpec(code), [code]);

  const chart = useMemo(() => {
    if (!result.ok) return null;
    const { spec } = result;
    const isLine = spec.type === 'line';
    const series = foldChartDatasets(
      spec.datasets.map((dataset, index) => ({
        ...dataset,
        label: dataset.label || t('chart.series', { number: index + 1 }),
      })),
      t('chart.other'),
    );
    if (!series) return null;

    const options = {
      responsive: true,
      animation: false as const,
      maintainAspectRatio: false,
      plugins: {
        legend: { display: false },
        title: {
          display: Boolean(spec.title),
          text: spec.title ?? '',
          color: foreground,
        },
        tooltip: {
          enabled: true,
          callbacks: {
            // Chart.js rounds to three decimals, which shows 0.0004 as 0.
            label: ({ dataset, raw }: TooltipItem<'bar' | 'line'>) =>
              `${dataset.label}: ${Number(raw).toLocaleString(undefined, {
                maximumFractionDigits: 20,
              })}`,
          },
        },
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

    const datasets = series.map((dataset, index) => {
      const color = palette.series[index];
      const common = {
        seriesId: index,
        label: dataset.label,
        data: dataset.data,
      };
      return isLine
        ? {
            ...common,
            borderColor: color,
            backgroundColor: color,
            pointBackgroundColor: color,
            borderWidth: 2,
            pointRadius: 3,
            tension: 0.3,
            fill: false,
          }
        : {
            ...common,
            backgroundColor: color,
            hoverBackgroundColor: hoverColor(color),
            borderRadius: 4,
          };
    });

    return { spec, datasets, options };
  }, [result, palette, foreground, t]);
  const errorMessage = result.ok
    ? t('chart.errors.invalidShape')
    : t(`chart.errors.${result.code}`);

  const toggleSeries = (index: number) => {
    setHiddenSeries((previous) => {
      const next = new Set(previous);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return next;
    });
  };

  const visibleDatasets = useMemo(
    () =>
      chart?.datasets.map((dataset, index) => ({
        ...dataset,
        hidden: hiddenSeries.has(index),
      })) ?? [],
    [chart, hiddenSeries],
  );

  const downloadPng = (): void => {
    const canvas = containerRef.current?.querySelector('canvas');
    if (!canvas || !chart || !canvas.width || !canvas.height) return;
    try {
      // Keep the original theme colours and include only the series shown.
      const legend = visibleDatasets.filter(({ hidden }) => !hidden);
      const scale = canvas.width / (canvas.clientWidth || canvas.width);
      const padding = Math.round(12 * scale);
      const rowHeight = Math.round(21 * scale);
      const swatchSize = Math.round(9 * scale);
      const exportCanvas = document.createElement('canvas');
      exportCanvas.width = canvas.width;
      exportCanvas.height =
        canvas.height +
        (legend.length ? padding + legend.length * rowHeight : 0);
      const context = exportCanvas.getContext('2d');
      if (!context) return;
      context.fillStyle = readCssVar('--card', '#ffffff');
      context.fillRect(0, 0, exportCanvas.width, exportCanvas.height);
      context.drawImage(canvas, 0, 0);
      context.font = `${Math.round(12 * scale)}px sans-serif`;
      context.textBaseline = 'middle';
      legend.forEach(({ label, backgroundColor }, index) => {
        const y = canvas.height + padding + (index + 0.5) * rowHeight;
        context.fillStyle = backgroundColor;
        context.fillRect(padding, y - swatchSize / 2, swatchSize, swatchSize);
        context.fillStyle = foreground;
        context.fillText(
          label ?? '',
          padding * 2 + swatchSize,
          y,
          Math.max(1, canvas.width - padding * 3 - swatchSize),
        );
      });

      const link = document.createElement('a');
      link.href = exportCanvas.toDataURL('image/png');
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
      label={t('chart.label')}
      copyText={String(code).replace(/\n$/, '')}
      actions={
        chart ? (
          <Button
            type="button"
            variant="ghost-muted"
            place="row"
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
          <>
            {chart.datasets.length > 1 && (
              <div className="flex flex-wrap justify-center gap-1 px-4 pt-2">
                {chart.datasets.map(({ label, seriesId }, index) => (
                  <Button
                    key={seriesId}
                    type="button"
                    variant="ghost-muted"
                    place="row"
                    aria-pressed={!hiddenSeries.has(index)}
                    onClick={() => toggleSeries(index)}
                    className="h-auto min-h-7 max-w-full min-w-0"
                  >
                    <span
                      aria-hidden="true"
                      className={cn(
                        'size-2 shrink-0 rounded-full',
                        SERIES_SWATCHES[index],
                      )}
                    />
                    <span
                      className={cn(
                        'min-w-0 wrap-anywhere whitespace-normal',
                        hiddenSeries.has(index) && 'line-through',
                      )}
                    >
                      {label}
                    </span>
                  </Button>
                ))}
              </div>
            )}
            <div
              ref={containerRef}
              role="img"
              aria-label={chart.spec.title ?? t('chart.label')}
              className="h-80 w-full p-4"
            >
              {chart.spec.type === 'bar' ? (
                <Bar
                  data={{
                    labels: chart.spec.labels,
                    datasets: visibleDatasets,
                  }}
                  datasetIdKey="seriesId"
                  options={chart.options}
                />
              ) : (
                <Line
                  data={{
                    labels: chart.spec.labels,
                    datasets: visibleDatasets,
                  }}
                  datasetIdKey="seriesId"
                  options={chart.options}
                />
              )}
            </div>
          </>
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

// A newly streamed specification starts with all of its series visible.
const ChartRenderer: React.FC<ChartRendererProps> = ({ code }) => (
  <ChartContent key={code} code={code} />
);

export default ChartRenderer;
