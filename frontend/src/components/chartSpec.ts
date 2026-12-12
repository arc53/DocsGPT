/**
 * The ``chart`` fenced block: a small JSON chart specification a model can
 * write reliably. Validation is deliberately literal — the renderer shows the
 * fence plus an error rather than guessing what the model meant.
 *
 * ```chart
 * {"type":"bar","title":"Revenue","labels":["Q1","Q2"],
 *  "datasets":[{"label":"2025","data":[12,18]}],"yLabel":"EUR"}
 * ```
 *
 * Only bar and line charts are supported. Every dataset carries one number per
 * label; optional strings are the title, a dataset label and the y-axis label.
 */

export const CHART_TYPES = ['bar', 'line'] as const;

export type ChartType = (typeof CHART_TYPES)[number];

export type ChartDataset = {
  label?: string;
  data: number[];
};

export type ChartSpec = {
  type: ChartType;
  title?: string;
  labels: string[];
  datasets: ChartDataset[];
  yLabel?: string;
};

export type ChartSpecErrorCode =
  | 'invalidJson'
  | 'unsupportedType'
  | 'invalidShape'
  | 'dataLengthMismatch'
  | 'tooLarge';

export type ChartSpecResult =
  { ok: true; spec: ChartSpec } | { ok: false; code: ChartSpecErrorCode };

/** A chart is a thumbnail beside a table, not a data viewer. */
const MAX_LABELS = 200;
const MAX_DATASETS = 20;

const fail = (code: ChartSpecErrorCode): ChartSpecResult => ({
  ok: false,
  code,
});

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isLabel(value: unknown): value is string | number {
  return (
    typeof value === 'string' ||
    (typeof value === 'number' && Number.isFinite(value))
  );
}

function isNumberArray(value: unknown): value is number[] {
  return Array.isArray(value) && value.every((item) => Number.isFinite(item));
}

/**
 * Parses and validates one ``chart`` fence body.
 *
 * @param source The fence's body, as written by the model.
 * @returns The normalised spec, or the first error code met.
 */
export function parseChartSpec(source: string): ChartSpecResult {
  let parsed: unknown;
  try {
    parsed = JSON.parse(source);
  } catch {
    return fail('invalidJson');
  }

  if (!isRecord(parsed)) return fail('invalidShape');

  const { type, title, labels, datasets, yLabel } = parsed;
  if (type !== 'bar' && type !== 'line') return fail('unsupportedType');
  if (title !== undefined && typeof title !== 'string') {
    return fail('invalidShape');
  }
  if (yLabel !== undefined && typeof yLabel !== 'string') {
    return fail('invalidShape');
  }
  if (!Array.isArray(labels) || labels.length === 0 || !labels.every(isLabel)) {
    return fail('invalidShape');
  }
  if (!Array.isArray(datasets) || datasets.length === 0) {
    return fail('invalidShape');
  }
  if (labels.length > MAX_LABELS || datasets.length > MAX_DATASETS) {
    return fail('tooLarge');
  }

  const chartDatasets: ChartDataset[] = [];
  for (const dataset of datasets) {
    if (!isRecord(dataset)) return fail('invalidShape');
    if (dataset.label !== undefined && typeof dataset.label !== 'string') {
      return fail('invalidShape');
    }
    if (!isNumberArray(dataset.data)) return fail('invalidShape');
    if (dataset.data.length !== labels.length) {
      return fail('dataLengthMismatch');
    }
    chartDatasets.push({
      ...(dataset.label !== undefined ? { label: dataset.label } : {}),
      data: dataset.data,
    });
  }

  return {
    ok: true,
    spec: {
      type,
      ...(title !== undefined ? { title } : {}),
      labels: labels.map(String),
      datasets: chartDatasets,
      ...(yLabel !== undefined ? { yLabel } : {}),
    },
  };
}

/**
 * Fit generic chart datasets into the five palette slots. Keep the four
 * largest by total in their original order and sum the rest point by point.
 */
export function foldChartDatasets(
  datasets: ChartDataset[],
  otherLabel: string,
): ChartDataset[] | null {
  if (datasets.length <= 5) return datasets;

  const ranked = datasets.map(({ data }, index) => ({
    index,
    total: data.reduce((sum, value) => sum + value, 0),
  }));
  if (ranked.some(({ total }) => !Number.isFinite(total))) return null;

  const retained = new Set(
    ranked
      .sort((a, b) => b.total - a.total)
      .slice(0, 4)
      .map(({ index }) => index),
  );
  const other = datasets[0].data.map((_value, point) =>
    datasets.reduce(
      (sum, { data }, index) => (retained.has(index) ? sum : sum + data[point]),
      0,
    ),
  );
  if (other.some((value) => !Number.isFinite(value))) return null;
  return [
    ...datasets.filter((_dataset, index) => retained.has(index)),
    { label: otherLabel, data: other },
  ];
}
