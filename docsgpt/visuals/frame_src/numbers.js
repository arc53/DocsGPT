// Reads numbers as people write them in a table, and writes new ones the same way:
// €4,200 · 4.200 € · 1 234,5 · −3% · 4.2k · (120). An empty cell or a dash is a gap.

const DIGITS = /(?:\d+|(?=[.,]\d))(?:[ '’](?=\d{3}(?!\d))\d{3}|[.,]\d+)*/;
const UNITS = [
  [1e3, /^(k\b|tsd|тыс|mil\b|千)/i],
  [1e4, /^[万萬]/],
  [1e6, /^(M\b|[Mm]io|[Mm]ln|mn\b|[Mm]illion|[Mm]illones|млн)/],
  [1e8, /^[億亿]/],
  [1e9, /^([Bb]n\b|[Mm]rd|[Bb]illion|[Mm]illiard|млрд)/],
];

// 4500, 4,500 or 12,34,567, but no date (12.05.2026), no version (1.10.100) and no zero in front (0012).
const WHOLE_NUMBER = /^(?:0|[1-9]\d*|[1-9]\d{0,2}([., '’])\d{3}(?:\1\d{3})*|[1-9]\d?(?:,\d\d)+,\d{3})?$/;
// These look like thousands too: 192.168.100.200, +49 170 123 456 and, where nobody writes thousands so, 800 555 123.
const IP_ADDRESS = /^(?:\d\d?|1\d\d|2[0-4]\d|25[0-5])(?:\.(?:1\d\d|2[0-4]\d|25[0-5])){3}$/;
const PHONE_WITH_COUNTRY = /^\+\d{1,3}(?: \d{3}){3}$/;
const PHONE = /^\d{3} \d{3} \d{3}$/;

const LONGEST_CELL = 100; // a longer one is a text, and would hold the browser in the expressions below

const trimText = (text) => (text || '').replace(/\s+/g, ' ').trim();
const plainSpaces = (text) => trimText(text.replace(/[\u00a0\u2000-\u200a\u202f]/g, ' '));
const sum = (values) => values.reduce((total, value) => total + (value || 0), 0);
const otherSeparator = (separator) => (separator === ',' ? '.' : ',');

function languageSeparators(lang) {
  let parts;
  try {
    parts = new Intl.NumberFormat(lang).formatToParts(1234567.8);
  } catch {
    parts = new Intl.NumberFormat('en').formatToParts(1234567.8); // not a language the browser knows
  }
  const find = (type) => parts.find((part) => part.type === type)?.value;
  return { decimal: find('decimal') || '.', group: find('group') || ',' };
}

// Which signs separate decimals and thousands in this table. "4,200" alone can be both: other cells decide, then the
// language of the page.
function numberSeparators(cells, lang) {
  const usual = languageSeparators(lang);
  let decimal;
  let group;
  let unsure; // the sign of cells like "4,200"
  let dateSign; // the sign of cells like "12.05.2026"
  let hasShortWhole = false;
  let thousandsScore = 0;
  for (const cell of cells) {
    const digits = plainSpaces(cell).match(DIGITS)?.[0];
    if (!digits) continue;
    const signs = digits.match(/[.,]/g) || [];
    if (/[ '’]/.test(digits)) group = digits.match(/[ '’]/)[0].replace(' ', '\u00a0');
    if (new Set(signs).size > 1) decimal = signs.at(-1);
    else if (signs.length > 1) {
      if (WHOLE_NUMBER.test(digits) && !IP_ADDRESS.test(digits)) decimal = otherSeparator(signs[0]);
      else dateSign = signs[0];
    } else if (signs.length === 1) {
      const [before, after] = digits.split(signs[0]);
      if (after.length !== 3 || /^0?$/.test(before) || before.length > 3) decimal = signs[0];
      else {
        unsure = signs[0];
        thousandsScore += after.endsWith(unsure === ',' ? '0' : '00') ? 1 : -1;
      }
    } else if (/^[1-9]\d{0,2}$/.test(digits)) hasShortWhole = true;
  }
  if (!decimal && unsure) {
    // Nobody writes 4.200 with three decimals beside a plain 900, and numbers that mostly end in 00 are thousands.
    // For a comma 0 is enough: models write 41,250 in any language, but 1.250 kg in an English page is a decimal.
    // Who writes 12.05.2026 writes 4.512 for thousands.
    const thousands = hasShortWhole || thousandsScore > 0 || unsure !== usual.decimal || unsure === dateSign;
    decimal = thousands ? otherSeparator(unsure) : unsure;
  }
  decimal ||= usual.decimal;
  group ||= decimal === usual.decimal ? usual.group : otherSeparator(decimal);
  return { decimal, group, usualGroup: usual.group };
}

// The number in a cell, with the text around it (a currency, a percent sign), or null when there is none.
function readNumber(cell, separators) {
  const flat = plainSpaces(cell);
  const match = flat.length <= LONGEST_CELL && flat.match(DIGITS);
  if (!match) return null;
  let digits = match[0].replace(/[ '’]/g, '').replaceAll(otherSeparator(separators.decimal), '');
  if (digits.split(separators.decimal).length > 2) digits = digits.replaceAll(separators.decimal, '');
  const before = flat.slice(0, match.index);
  const after = flat.slice(match.index + match[0].length);
  const unit = UNITS.find(([, pattern]) => pattern.test(after.trimStart()));
  const isMinus = /[-−–]\s*[^\p{L}\d]*$|^[-−–]/u.test(before);
  // Accountants write (120) for −120. "Fees (120 loads)" is not that.
  const inBrackets =
    /\($/.test(before.replace(/[^\p{L}\d(]/gu, '')) && /^\s*[^\d]{0,4}\)/.test(after) && match.index < 4;
  const negative = isMinus || inBrackets;
  digits = digits.replace(separators.decimal, '.');
  // " Mio. €" and " million €" leave " €": the value has the unit in it.
  const rest = unit ? after.trimStart().replace(unit[1], '').replace(/^[a-zа-я]*\.?/i, '') : after;
  return {
    value: (negative ? -1 : 1) * Number(digits) * (unit?.[0] || 1),
    before: before.replace(/[-−–(]\s*/, ''),
    after: rest.replace(/^(\s*\D{0,4})\)/, '$1'),
    negative,
    digits, // 4500.5
    written: match[0], // 4,500.5
    isShort: !!unit, // 4.5k
  };
}

const CURRENCIES = new Set(Intl.supportedValuesOf?.('currency'));
const MONEY_OR_PERCENT = /^(?:[A-Z]{0,3}\p{Sc}|[%‰％]|kr\.?|zł|Kč|Ft|(?:руб|р)\.?|元|円)$/u;

// The number of a cell that holds nothing else, as a program reads it: "4500.5", "-3". `before` and `after` have its
// currency or percent sign, and `unit` is that sign alone. Null for any other cell ("30 days", "Q1", "4.2k").
function plainNumber(cell, separators) {
  const number = readNumber(cell, separators);
  if (!number || number.isShort) return null;
  const { digits, written, after, negative } = number;
  const [whole, decimals = '', ...others] = written.split(separators.decimal);
  if (!WHOLE_NUMBER.test(whole) || /\D/.test(decimals) || others.length) return null;
  const text = plainSpaces(cell);
  if (IP_ADDRESS.test(text) || PHONE_WITH_COUNTRY.test(text)) return null;
  if (PHONE.test(text) && !/\s/.test(separators.usualGroup)) return null;
  if (/[()]/.test(text) && !/^[^()]*\([^()]*\)[^()]*$/.test(text)) return null; // "1)"
  const before = number.before.replace('+', '');
  const unit = (before + after).trim();
  if (unit && !MONEY_OR_PERCENT.test(unit) && !CURRENCIES.has(unit)) return null;
  const sign = negative ? '-' : number.before.includes('+') ? '+' : '';
  return { text: sign + digits.replace(/^\./, '0.'), before, after, unit };
}

// A function that writes a number we worked out (an axis, a total) the way the table writes its own.
function numberWriter(separators, lang, before, after) {
  return (value, { short = false, digits = 2, fixed = 0 } = {}) => {
    const size = Math.abs(value);
    const text = short
      ? new Intl.NumberFormat(lang, { notation: 'compact', maximumFractionDigits: 2 }).format(size)
      : size
          .toLocaleString('en-US', { minimumFractionDigits: fixed, maximumFractionDigits: Math.max(digits, fixed) })
          .replace(/[.,]/g, (sign) => (sign === '.' ? separators.decimal : separators.group));
    return `${value < 0 ? '−' : ''}${before}${text}${after}`;
  };
}
