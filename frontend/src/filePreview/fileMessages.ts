// Checks for what the frame of a file says. Nothing from there is used before it
// went through one of these.

import { cleanLabel } from '../conversation/visualMessages';

export type FileKind = 'docx' | 'xlsx' | 'pptx' | 'pdf';
export type FileFit = 'page' | 'text';
export type FileSheet = { id: string; name: string; current: boolean };
export type FileState = {
  /**
   * The page or slide in view; null for a workbook, and while the pages of a
   * long file are still being counted.
   */
  place: { at: number; count: number } | null;
  /** A workbook's sheets in order; null for the others. */
  sheets: FileSheet[] | null;
  /** Total pages or sheets in the file, only when the preview stops short. */
  originalCount?: number;
  /**
   * `fit` is null once the reader chose a size. `canFitText`: false when
   * fitting the text wouldn't help or can't be done.
   */
  zoom: { percent: number; fit: FileFit | null; canFitText: boolean };
};

const MAX_PAGES = 1_000_000;
const MAX_PDF_PAGES = 5000; // the scroll limit in the frame's pdf.js
const MAX_SHEETS = 1000;
const MAX_SHEET_ID = 200;
const MAX_SHEET_NAME = 100;
const MAX_PERCENT = 1000;
const MAX_ADDRESS = 8192;

type Claim = Record<string, unknown>;
const isObject = (value: unknown): value is Claim =>
  typeof value === 'object' && value !== null;

function checkedPlace(place: unknown): FileState['place'] {
  if (!isObject(place)) return null;
  const at = place.at as number;
  const count = place.count as number;
  if (!Number.isInteger(at) || !Number.isInteger(count)) return null;
  return at >= 1 && at <= count && count <= MAX_PAGES ? { at, count } : null;
}

function checkedSheets(sheets: unknown): FileSheet[] {
  if (!Array.isArray(sheets)) return [];
  const byId = new Map<string, FileSheet>();
  sheets.slice(0, MAX_SHEETS).forEach((sheet: unknown, index) => {
    if (!isObject(sheet) || typeof sheet.id !== 'string') return;
    if (sheet.id.length > MAX_SHEET_ID || byId.has(sheet.id)) return;
    byId.set(sheet.id, {
      id: sheet.id,
      name: cleanLabel(sheet.name ?? '', MAX_SHEET_NAME) || String(index + 1),
      current: sheet.current === true,
    });
  });
  return [...byId.values()];
}

/** Where the reader is in the file and how large it is, or null. */
export function checkedState(kind: FileKind, state: unknown): FileState | null {
  if (!isObject(state) || !isObject(state.zoom)) return null;
  const { percent, fit, canFitText } = state.zoom;
  if (typeof percent !== 'number' || !(percent >= 1 && percent <= MAX_PERCENT))
    return null;
  // Not by the name: a file can be of another kind than it says.
  const isBook = kind !== 'pdf' && !!state.sheets;
  const hasColumn = !isBook && kind !== 'pptx';
  const fits: unknown[] = isBook ? [] : hasColumn ? ['page', 'text'] : ['page'];
  const result: FileState = {
    place: isBook ? null : checkedPlace(state.place),
    sheets: isBook ? checkedSheets(state.sheets) : null,
    zoom: {
      percent: Math.round(percent),
      fit: fits.includes(fit) ? (fit as FileFit) : null,
      canFitText: hasColumn && canFitText === true,
    },
  };
  // Older frames send the full count or tab list. Never offer more than
  // the reader can reach, even when the frame hasn't applied the limit.
  let total = state.originalCount;
  if (kind === 'pdf' && result.place && result.place.count > MAX_PDF_PAGES) {
    total = result.place.count;
    result.place =
      result.place.at <= MAX_PDF_PAGES
        ? { at: result.place.at, count: MAX_PDF_PAGES }
        : null;
  } else if (
    isBook &&
    Array.isArray(state.sheets) &&
    state.sheets.length > MAX_SHEETS
  ) {
    total = state.sheets.length;
  }
  const shown = kind === 'pdf' ? result.place?.count : result.sheets?.length;
  const limit = kind === 'pdf' ? MAX_PDF_PAGES : MAX_SHEETS;
  if (
    shown === limit &&
    typeof total === 'number' &&
    Number.isInteger(total) &&
    total > limit &&
    total <= MAX_PAGES
  )
    result.originalCount = total;
  return result;
}

/** A web or mail address the app may ask the reader about, or null. */
export function checkedLink(address: unknown): string | null {
  if (typeof address !== 'string' || address.length > MAX_ADDRESS) return null;
  let url: URL;
  try {
    url = new URL(address);
  } catch {
    return null;
  }
  if (url.protocol === 'mailto:') return url.pathname ? url.href : null;
  if (!/^https?:$/.test(url.protocol) || !url.hostname) return null;
  // The reader sees only where the address leads.
  url.username = '';
  url.password = '';
  return url.href;
}

/** The name of a font or data file the frame asks for, or null. */
export function checkedName(name: unknown): string | null {
  return typeof name === 'string' &&
    name.length <= 100 &&
    /^(font|pdf\/(cmaps|standard_fonts|iccs|wasm))\/\w[\w.-]*$/.test(name)
    ? name
    : null;
}
