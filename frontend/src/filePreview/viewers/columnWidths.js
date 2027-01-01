// Our patch to office-engine: how wide a column of a workbook is.
//
// A file gives the width of a column in digits of the workbook's default
// font, the font of its Normal style. Excel draws that digit on whole pixels:
// 7 for Calibri 11, 8 for Arial 11, 9 for Arial 12. office-engine 0.24.0 takes
// 7 for every font. In a workbook in Arial 12 the columns are then 22% too
// narrow, and a number that is cut reads as another number.
//
// scripts/build-viewers.mjs puts this file into office-engine's two scripts
// and calls it at the places listed there. So it must stay plain JavaScript
// that runs by itself: no imports. It isn't part of the app.

/** The digit that office-engine takes. No column gets narrower than with it. */
const SMALLEST = 7;

/** Points: the size when a file gives none, and the largest that Excel has. */
const USUAL_SIZE = 11;
const LARGEST_SIZE = 409;

/**
 * The width of the widest digit in ems, by font, read from the font files.
 * The names are matched in lower case.
 */
const DIGIT_EMS = new Map([
  ['aptos', 0.534],
  ['aptos narrow', 0.515],
  ['arial', 0.5562],
  ['arial narrow', 0.4561],
  ['caladea', 0.554],
  ['calibri', 0.5068],
  ['calibri light', 0.5068],
  ['cambria', 0.554],
  ['carlito', 0.5068],
  ['century gothic', 0.554],
  ['comic sans ms', 0.6104],
  ['consolas', 0.55],
  ['corbel', 0.524],
  ['courier new', 0.6001],
  ['georgia', 0.6138],
  ['helvetica', 0.5562],
  ['liberation mono', 0.6001],
  ['liberation sans', 0.5562],
  ['liberation serif', 0.5],
  ['segoe ui', 0.539],
  ['tahoma', 0.5459],
  ['times new roman', 0.5],
  ['trebuchet ms', 0.5244],
  ['verdana', 0.6357],
  ['yu gothic ui', 0.539],
  ['nsimsun', 0.5],
  ['pmingliu', 0.5],
  ['simsun', 0.5],
  ['宋体', 0.5],
  ['新細明體', 0.5],
]);

/** A font that isn't in the table: 8 px at 11 pt, like most of them. */
const USUAL_EMS = 0.556;

/**
 * Where a font's own instructions for small sizes give another width than the
 * outline does: the digit in px, by the size of the font in px.
 */
const EXCEPTIONS = new Map([
  ['aptos narrow', { 15: 7 }],
  ['calibri', { 15: 7 }],
  ['calibri light', { 15: 7 }],
  ['carlito', { 15: 7 }],
  ['georgia', { 11: 8, 12: 8, 13: 9 }],
  ['nsimsun', { 15: 8 }],
  ['pmingliu', { 15: 8 }],
  ['simsun', { 15: 8 }],
  ['宋体', { 15: 8 }],
  ['新細明體', { 15: 8 }],
]);

const pxOf = (points) => (points * 96) / 72;

/**
 * The width of a digit in a column of Excel.
 *
 * @param {string} font The name of the workbook's default font.
 * @param {number} px Its size in CSS px.
 * @returns {number} Whole px, 7 or more.
 */
export function digitWidth(font, px) {
  const name = font.trim().toLowerCase();
  const size = px > 0 && Number.isFinite(px) ? px : pxOf(USUAL_SIZE);
  // Windows draws a font at whole pixels only.
  const drawn = Math.floor(Math.min(size, pxOf(LARGEST_SIZE)) + 0.5);
  const digit =
    EXCEPTIONS.get(name)?.[drawn] ??
    Math.ceil((DIGIT_EMS.get(name) ?? USUAL_EMS) * drawn - 0.5);
  return Math.max(SMALLEST, digit);
}

const childrenOf = (el, name) => el?.c.filter((c) => c.n === name) ?? [];
const childOf = (el, name) => childrenOf(el, name)[0];

/**
 * Select the same font for column layout and for measuring a zero in the
 * grid and in print. Normal needn't use the first font in the workbook.
 *
 * @param {object | undefined} styles The root of its styles.xml, parsed.
 * @returns {{index: number, digit: number}} Font index and digit width in px.
 */
export function normalFont(styles) {
  const fonts = childrenOf(childOf(styles, 'fonts'), 'font');
  const normal = childrenOf(childOf(styles, 'cellStyles'), 'cellStyle').find(
    (style) => style.a.builtinId === '0',
  );
  const formats = childrenOf(childOf(styles, 'cellStyleXfs'), 'xf');
  const format = formats[Number(normal?.a.xfId)];
  const id = Number(format?.a.fontId);
  const index = fonts[id] ? id : 0;
  const font = fonts[index];
  const digit = digitWidth(
    childOf(font, 'name')?.a.val ?? 'Calibri',
    pxOf(Number(childOf(font, 'sz')?.a.val)),
  );
  return { index, digit };
}

/**
 * The width of a column that a file says nothing about.
 *
 * @param {number} chars How many digits it holds, 8 by default.
 * @param {number} digit The width of a digit in px.
 * @returns {number} Whole px.
 */
export function defaultColumn(chars, digit) {
  // office-engine's own rule, so that nothing moves in Calibri 11.
  if (digit === SMALLEST) return Math.round(chars * digit + 8);
  // Excel adds the space at the sides and goes up to a multiple of 8.
  const sides = 2 * Math.ceil(digit / 4) + 1;
  return Math.ceil((chars * digit + sides) / 8) * 8;
}

/**
 * Gives a sheet the widths of its workbook, before its XML is read.
 *
 * @param {object} sheet office-engine's SheetData.
 * @param {object} workbook office-engine's workbook.
 * @returns {object} The same sheet.
 */
export function sheetWidths(sheet, workbook) {
  // office-engine turns .xls and .ods into .xlsx itself, at 7 px a digit.
  sheet.digit = workbook.converted
    ? SMALLEST
    : (workbook.styles.digit ?? SMALLEST);
  sheet.defaultColW = defaultColumn(8, sheet.digit);
  return sheet;
}

/**
 * office-engine draws a number narrower when a digit of the font in use is
 * wider than a digit of the column, and takes 7 px for the second one. This
 * gives the first one in such units that its 7 comes out right.
 *
 * @param {number | undefined} drawn A digit's width in the font in use, in px.
 * @param {string} families CSS families, or a CSS font with its size in px.
 * @param {number} [px] The size, when `families` doesn't hold it.
 * @returns {number | undefined} The width to compare with 7.
 */
export function numberDigit(drawn, families, px) {
  if (drawn === undefined) return undefined;
  const [, name = families] = /"([^"]*)"/.exec(families) ?? [];
  const size = px ?? parseFloat(/([\d.]+)px/.exec(families)?.[1]);
  return (drawn * SMALLEST) / digitWidth(name, size);
}
