// Turns <table data-chart="..."> into the rows, series and colours of a chart.

// What to call the parts that were added up, in the languages of the app.
const OTHER_WORDS = {
  en: 'Other',
  de: 'Andere',
  es: 'Otros',
  fr: 'Autre',
  ja: 'その他',
  ru: 'Другие',
  zh: '其他',
};
const IS_OTHER =
  /^(others?|the rest|rest|andere|sonstige|übrige|otros?|autres?|другие|прочие|その他|其他|其它)([\s(]|$)/i;
const MAY_BE_TOTAL =
  /^(grand )?(totals?|sum|gesamt(summe)?|summe|insgesamt|suma|somme|итого?|всего|合計|总计|總計)/i;
// "Total" or "Total (EUR)". TotalEnergies is a company, and "Total fees" or "Total 2026" can be a number of its own.
const IS_TOTAL = new RegExp(`${MAY_BE_TOTAL.source}[^\\p{L}\\d]*([(,:].*)?$`, 'iu');
const IS_CHANGE =
  /(?<!\bex)change|dif(f|eren)|delta|[Δ∆±]|\+\/?[-−–]|\bvs\b|änderung|abweich|cambio|varia(?!b)|volu[ct]i|écart|измен|разни|増減|[変变變]化|差/i;
const TONE_COLORS = { good: '--success', careful: '--warning', bad: '--destructive', neutral: '--chart-other' };
// Names models use for the same six kinds.
const KIND_ALIASES = {
  column: 'columns',
  bar: 'bars',
  horizontal: 'bars',
  lines: 'line',
  area: 'line',
  stack: 'stacked',
  group: 'grouped',
  pie: 'share',
  donut: 'share',
  doughnut: 'share',
};
const MAX_NAMED_SERIES = 8; // there are eight series colours
const SMALLEST_BAR = 0.005; // of the largest one: about a pixel
const MAX_NUMBERS = 5000; // drawing more holds the browser for seconds

// A mark on every one of several says nothing, so then none is marked.
const withoutFocusOnAll = (list) =>
  list.length > 1 && list.every((one) => one.focus) ? list.map((one) => ({ ...one, focus: false })) : list;

// "4,200" or "+12%", but no year: that is a name.
const isAmount = ({ textContent }) =>
  /^[^\p{L}\d]*\d[^\p{L}]*$/u.test(textContent) && !/^\s*(19|20)\d\d\s*$/.test(textContent);

const tableLanguage = (table) => table.closest('[lang]')?.lang || navigator.language || 'en';

// The row that names the columns, the rows under it, and how this table writes its numbers.
function tableParts(table) {
  const lang = tableLanguage(table);
  const [first] = table.rows;
  // Without a <thead> the first row names the columns, unless it is a row of amounts itself.
  const head =
    table.querySelector('thead > tr:last-child') || ([...first.cells].slice(1).every(isAmount) ? null : first);
  const body = [...table.rows].filter((row) => row !== head && !row.closest('thead, tfoot'));
  const lines = body.filter((row) => row.cells.length > 1);
  const separators = numberSeparators(
    lines.flatMap((row) => [...row.cells].slice(1).map((cell) => cell.textContent)),
    lang,
  );
  return { lang, first, head, body, lines, separators };
}

const hasWord = (text, word) => text.split(/[^\p{L}\p{Sc}%‰％.]+/u).includes(word);

// The cells of a table for a file, row by row. A number is written plainly whatever the language of the table, with the
// value the chart has. A currency or a percent sign that a column shares goes into its heading, so that the cells stay
// numbers. Any other cell, and the first of each row, which is its name, is as the table writes it.
function plainRows(table) {
  const { head, separators } = tableParts(table);
  const rows = [...table.rows];
  const texts = rows.map((row) => [...row.cells].map((cell) => trimText(cell.textContent)));
  const numbers = rows.map((row, i) =>
    texts[i].map((text, column) =>
      !column || row === head || row.closest('thead') ? null : plainNumber(text, separators),
    ),
  );
  // Beside a cell that spans columns or rows the others don't stand under their headings.
  const isAligned = ({ cells }) =>
    cells.length === head?.cells.length && [...cells].every((cell) => cell.colSpan === 1 && cell.rowSpan === 1);
  const aligned = rows.map(isAligned);
  const names = head && isAligned(head) ? texts[rows.indexOf(head)] : [];
  const units = names.map((_, column) => {
    const cells = numbers.filter((_, i) => aligned[i]).map((row) => row[column]);
    const found = new Set(cells.filter(Boolean).map((number) => number.unit));
    return found.size === 1 ? [...found][0] : '';
  });
  return rows.map((row, i) =>
    texts[i].map((text, column) => {
      const unit = aligned[i] && units[column];
      if (row === head) return unit && !hasWord(text, unit) ? `${text} (${unit})`.trim() : text;
      const number = numbers[i][column];
      if (!number) return text;
      return unit ? number.text : (number.before + number.text + number.after).trim();
    }),
  );
}

// The numbers of a table, or null when it has none.
function readTable(table) {
  const { lang, first, head, body, lines, separators } = tableParts(table);
  // From "<tr>Sep</td><td>12,600" a browser makes a row without its name. A chart would leave it out unnoticed.
  const isLone = ({ cells: [cell, ...rest] }) => cell && !rest.length && cell.colSpan === 1;
  if (body.some((row) => isLone(row) && readNumber(row.cells[0].textContent, separators)))
    throw new Error('A number without a name in the table');
  // A script writes 1775 where a person writes 1,775.
  const writeBare = numberWriter(separators, lang, '', '');
  const shownText = (text) => (/^\d{4,}$/.test(text) ? writeBare(Number(text)) : text);
  const headings = [...(head || first).cells];
  let columns = headings
    .slice(1)
    .map((heading, index) => {
      const texts = lines.map((row) => trimText(row.cells[index + 1]?.textContent));
      const cells = texts.map((text) => readNumber(text, separators));
      return {
        name: head ? trimText(heading.textContent) : '',
        tone: heading.dataset.tone,
        focus: 'focus' in heading.dataset,
        texts: texts.map(shownText),
        cells,
        values: cells.map((cell) => cell?.value ?? null),
      };
    })
    // The 1 of a "Q1" is no amount.
    .filter((column) => column.cells.some(Boolean) && !column.texts.every((text) => /^[QT][1-4]\b/.test(text)));
  if (!columns.length) return null;
  if (!head && columns.length > 1) throw new Error('No names for the columns');

  // A "% of total", a change ("+1,100") or a "Total" column belongs in the table, not in the picture.
  const isPercent = (column) => column.cells.every((cell) => !cell || cell.after.includes('%'));
  const isChange = ({ name, cells }) =>
    IS_CHANGE.test(name) && cells.every((cell) => !cell || cell.value <= 0 || cell.before.includes('+'));
  columns = columns.filter((column) => isPercent(column) === isPercent(columns[0]));
  columns = columns.filter((column) => !isChange(column) || isChange(columns[0]));
  const kind = KIND_ALIASES[table.dataset.chart] || table.dataset.chart;
  const lastAddsUp = (values) => {
    const last = values.at(-1);
    return Math.abs(sum(values.slice(0, -1)) - last) <= Math.abs(last) * 0.001;
  };
  const isTotal = (column) => {
    if (IS_TOTAL.test(column.name)) return true;
    // Between two years and their difference the later year is a sum too.
    if (column !== columns.at(-1)) return false;
    // Prices of 10, 20 and 30 add up too. Only on top of its own parts a total without the word does harm.
    const isStack = (kind === 'stacked' || kind === 'share') && lines.length > 1;
    if (!isStack && !MAY_BE_TOTAL.test(column.name)) return false;
    return lines.every((_, i) => lastAddsUp(columns.map((one) => one.values[i])));
  };
  const totals = columns.length > 2 ? columns.find(isTotal) : undefined;
  columns = columns.filter((column) => column !== totals);

  const rowName = (row) => trimText(row.cells[0].textContent);
  // Models put a mark on the row, its name or its number. All mean the row.
  const rowMark = (row, name) => [row, ...row.cells].find((element) => name in element.dataset)?.dataset[name];
  const isTotalRow = (row) => {
    if (IS_TOTAL.test(rowName(row))) return true;
    return row === lines.at(-1) && MAY_BE_TOTAL.test(rowName(row)) && columns.every((one) => lastAddsUp(one.values));
  };
  const kept = lines.map((_, i) => i).filter((i) => !(lines.length > 2 && isTotalRow(lines[i])));
  if (!kept.length) return null;
  const pick = (list) => kept.map((i) => list[i]);

  // What stands around every number (a currency, "%") also goes on totals. On the axis only a short sign does.
  const cells = columns.flatMap((column) => pick(column.cells)).filter(Boolean);
  const shared = (side) => (cells.every((cell) => cell[side] === cells[0][side]) ? cells[0][side] : '');
  const [before, after] = [shared('before'), shared('after')];
  const signOnly = (text) => (text.trim().length < 3 && !/\p{L}/u.test(text) ? text : '');

  return {
    lang,
    kind,
    corner: head ? trimText(headings[0]?.textContent) : '',
    rows: withoutFocusOnAll(
      kept.map((i) => ({
        name: rowName(lines[i]),
        tone: rowMark(lines[i], 'tone'),
        focus: rowMark(lines[i], 'focus') !== undefined,
        total: totals?.texts[i],
      })),
    ),
    series: withoutFocusOnAll(
      columns.map(({ name, tone, focus, texts, values }) => ({
        name,
        tone,
        focus,
        texts: pick(texts),
        values: pick(values),
      })),
    ),
    write: numberWriter(separators, lang, before, after),
    writeTick: numberWriter(separators, lang, signOnly(before), signOnly(after)),
  };
}

// With one column of numbers each row becomes a part of one strip.
const rowsAsParts = (data) => ({
  ...data,
  rows: [{ name: data.series[0].name }],
  series: data.rows.map((row, i) => ({
    ...row,
    texts: [data.series[0].texts[i]],
    values: [data.series[0].values[i]],
  })),
});

// More than eight names: the eight largest keep their place and the rest is added up. "Other" is always last and grey.
function foldSeries(data) {
  let named = data.series.filter((one) => !IS_OTHER.test(one.name));
  let rest = data.series.filter((one) => IS_OTHER.test(one.name));
  if (named.length > MAX_NAMED_SERIES && !named.some((one) => one.tone || one.focus)) {
    const size = (one) => sum(one.values.map(Math.abs));
    const largest = new Set([...named].sort((a, b) => size(b) - size(a)).slice(0, MAX_NAMED_SERIES));
    rest = [...named.filter((one) => !largest.has(one)), ...rest];
    named = named.filter((one) => largest.has(one));
  }
  if (rest.length > 1) {
    const values = data.rows.map((_, i) =>
      rest.every((one) => one.values[i] === null) ? null : sum(rest.map((one) => one.values[i])),
    );
    const word = OTHER_WORDS[data.lang.slice(0, 2)] || OTHER_WORDS.en;
    rest = [
      {
        name: `${word} (${rest.length})`,
        values,
        texts: values.map((value) => (value === null ? '—' : data.write(value))),
      },
    ];
  }
  return { ...data, series: [...named, ...rest.map((one) => ({ ...one, isOther: true }))] };
}

const YEAR = /(?:19|20)\d\d/;

// The index of the earlier year when two series differ only in the year, else -1.
function earlierYear(series) {
  if (series.length !== 2) return -1;
  const [first, second] = series.map((one) => one.name.match(YEAR)?.[0]);
  const [firstRest, secondRest] = series.map((one) => one.name.replace(YEAR, '').trim());
  if (!first || !second || first === second || firstRest !== secondRest) return -1;
  return first < second ? 0 : 1;
}

// Colours by meaning, then by highlight, then in order. The earlier of two years is grey.
function colorSeries(data) {
  const past = earlierYear(data.series);
  // In one single strip two paler parts next to each other could not be told apart.
  const oneStrip = data.kind === 'share' && data.rows.length === 1;
  const highlights = !oneStrip && data.series.some((one) => one.focus);
  let next = 0;
  const colored = data.series.map((one, i) => {
    let color;
    if (TONE_COLORS[one.tone]) color = TONE_COLORS[one.tone];
    else if (one.isOther || (i === past && !highlights)) color = '--chart-other';
    else if (highlights) color = one.focus ? '--chart-1' : '--chart-quiet';
    else color = `--chart-${(next++ % MAX_NAMED_SERIES) + 1}`;
    return { ...one, color };
  });
  // The first two colours are close to each other, so a line in the second one is dashed.
  const hasFirst = colored.some((one) => one.color === '--chart-1');
  const series = colored.map((one) => ({ ...one, dashed: hasFirst && one.color === '--chart-2' }));
  return { ...data, series };
}

const monthNames = new Map(); // language -> the first three letters of its month names

// Whether the rows have an order (dates, months, "Q1", "Day 5"). Such names are thinned out when there is no room;
// other names must all show.
function haveOrder(rows, lang) {
  if (!monthNames.has(lang)) {
    const names = new Set();
    for (const language of ['en', lang])
      for (const style of ['long', 'short'])
        for (let month = 0; month < 12; month++)
          try {
            const name = new Date(2026, month, 15).toLocaleString(language, { month: style });
            names.add(name.slice(0, 3).toLowerCase());
          } catch {
            // not a language the browser knows
          }
    monthNames.set(lang, names);
  }
  return rows.every(({ name }) => /^\D{0,6}\d/.test(name) || monthNames.get(lang).has(name.slice(0, 3).toLowerCase()));
}

// 34 claims next to 41,200 euros: bars that nobody sees. Then the table says more.
function hasInvisibleSeries({ kind, series }) {
  if (!['columns', 'bars', 'grouped'].includes(kind)) return false;
  const sizes = series.map((one) => Math.max(...one.values.map(Math.abs)));
  return sizes.some((size) => size > 0 && size < Math.max(...sizes) * SMALLEST_BAR);
}

// Everything a chart needs from its table. Throws when there is nothing to draw, and the table stays on show.
function chartData(table) {
  let data = readTable(table);
  if (!data) throw new Error('No numbers in the table');
  if (data.rows.length * data.series.length > MAX_NUMBERS) throw new Error('Too many numbers for a chart');
  if (data.kind === 'share') {
    // Parts of a whole can't be negative.
    if (data.series.some((one) => one.values.some((value) => value < 0))) data.kind = 'bars';
    else if (data.series.length === 1) data = rowsAsParts(data);
  }
  data = colorSeries(foldSeries(data));
  if (hasInvisibleSeries(data)) throw new Error('A column is too small to see next to the others');
  if (data.kind === 'columns' && data.series.length > 1) data.kind = 'grouped';
  return { ...data, ordered: haveOrder(data.rows, data.lang) };
}
