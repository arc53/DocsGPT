import i18next, { type TFunction } from 'i18next';

import {
  formatCount,
  formatDateOnly,
  intlLocale,
} from '../utils/dateTimeUtils';

/**
 * What a source's remote OCR was billed (sources API, `ocr`): the last
 * ingest or sync that was billed any, and the running total of the current
 * quota period.
 */
export type SourceOcr = {
  pages: number;
  cost_usd: number;
  last_run_at: string | null;
  period_start: string;
  period_pages: number;
  period_cost_usd: number;
};

/**
 * A USD amount for an OCR total: cents from a dollar up, and enough digits
 * below it that a few pages' fraction of a cent is not shown as $0.00.
 *
 * @param usd The amount.
 * @param language An app language code; defaults to the current one.
 * @returns The formatted amount.
 */
export function formatOcrCost(
  usd: number,
  language: string = i18next.language,
): string {
  return new Intl.NumberFormat(intlLocale(language), {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 2,
    maximumFractionDigits: usd >= 1 || usd === 0 ? 2 : 4,
  }).format(usd);
}

/**
 * The source page's OCR line: the pages billed this period and what they
 * cost, as "OCR since 1 Nov 2026: 1,240 pages · $4.96".
 *
 * @param t The translate function.
 * @param ocr The source's OCR totals.
 * @returns The line, or null when no page was billed this period.
 */
export function ocrUsageLine(
  t: TFunction,
  ocr: SourceOcr | null | undefined,
): string | null {
  if (!ocr || !(ocr.period_pages > 0)) return null;
  return t('settings.sources.ocrUsage', {
    count: ocr.period_pages,
    pages: formatCount(ocr.period_pages),
    cost: formatOcrCost(ocr.period_cost_usd),
    date: formatDateOnly(ocr.period_start),
    interpolation: { escapeValue: false },
  });
}
