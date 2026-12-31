// Draws chart data (chart-data.js) as SVG, at the real width of the page: labels are 12px on a phone too.
// Colours are written as var(--name), so a change of theme needs no new drawing.
//
// A "view" is the data with the hidden series left out (see Chart.view in charts.js). Each draw function returns
// { height, nodes, spots }: a spot is where the tooltip of one row belongs.

const PART_GAP = 2; // between stacked parts and between grouped bars
const PLOT_HEIGHT = 220;
const LINE_HEIGHT = 16; // of 12px text

const SVG_TAGS = new Set(['svg', 'g', 'path', 'rect', 'line', 'circle', 'text', 'style']);
function make(tag, attributes = {}, ...children) {
  const node = SVG_TAGS.has(tag)
    ? document.createElementNS('http://www.w3.org/2000/svg', tag)
    : document.createElement(tag);
  for (const [name, value] of Object.entries(attributes))
    if (value !== undefined && value !== false) node.setAttribute(name, value === true ? '' : value);
  node.append(...children.filter((child) => child !== undefined && child !== null && child !== ''));
  return node;
}

const roundPx = (value) => Math.round(value * 100) / 100;
const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

let pen;
/** Also called when our font has loaded: in Safari an old pen goes on measuring with the font it had before. */
const newPen = () => {
  pen = document.createElement('canvas').getContext('2d');
};
newPen();
function textWidth(text, weight = 400) {
  pen.font = `${weight} 12px ${getComputedStyle(document.documentElement).fontFamily}`;
  pen.fontKerning = 'none'; // Safari draws SVG text without it; elsewhere a label is then a little narrower than this
  return pen.measureText(text).width;
}

const LONGEST_LABEL = 500; // letters; more never fit

// Breaks a label into lines of at most `width`. The last line gets "…" when there is more.
function wrapLabel(text, width, maxLines = 3) {
  if (textWidth(text) <= width) return [text];
  const lines = [''];
  for (let word of text.slice(0, LONGEST_LABEL).split(/(?<=[\s\-/])/)) {
    if (lines.length > maxLines + 1) break;
    if (textWidth(lines.at(-1) + word.trimEnd()) <= width) {
      lines[lines.length - 1] += word;
      continue;
    }
    if (lines.at(-1)) lines.push('');
    // One long word, or a language without spaces.
    while (textWidth(word.trimEnd()) > width && word.length > 1 && lines.length <= maxLines + 1) {
      let fits = 1;
      for (let tooMany = word.length; tooMany - fits > 1;) {
        const middle = (fits + tooMany) >> 1;
        if (textWidth(word.slice(0, middle)) > width) tooMany = middle;
        else fits = middle;
      }
      lines[lines.length - 1] = word.slice(0, fits);
      lines.push('');
      word = word.slice(fits);
    }
    lines[lines.length - 1] = word;
  }
  const kept = lines.map((line) => line.trim()).filter(Boolean);
  if (kept.length <= maxLines) return kept;
  let last = kept[maxLines - 1];
  while (last && textWidth(`${last}…`) > width) last = last.slice(0, -1);
  return [...kept.slice(0, maxLines - 1), `${last}…`];
}

const drawText = (x, y, content, attributes = {}) =>
  make(
    'text',
    { x: roundPx(x), y: roundPx(y), fill: 'var(--muted-foreground)', 'font-size': 12, ...attributes },
    content,
  );
const STRONG = { fill: 'var(--foreground)', 'font-weight': 500 };

// A number on the plot itself: with a rim in the page colour, because a grid line can run behind it.
function valueLabel(x, y, content, left, right) {
  const half = textWidth(content, 500) / 2;
  return drawText(clamp(x, left + half, right - half), y, content, {
    ...STRONG,
    'text-anchor': 'middle',
    stroke: 'var(--background)',
    'stroke-width': 4,
    'stroke-linejoin': 'round',
    'paint-order': 'stroke',
  });
}

const drawBar = (x, y, width, height, color) =>
  make('rect', {
    x: roundPx(x),
    y: roundPx(y),
    width: Math.max(roundPx(width), 0),
    height: Math.max(roundPx(height), 0),
    fill: `var(${color})`,
  });

const drawDot = (x, y, color, radius = 4) =>
  make('circle', { cx: roundPx(x), cy: roundPx(y), r: radius, fill: `var(${color})` });

// Round numbers for the axis, a little wider than the data.
function axisTicks(low, high) {
  if (low === high) return [low, low + 1]; // all zeros
  const raw = (high - low) / 4;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].find((size) => size * power >= raw * 0.999) * power;
  const ticks = [];
  for (let n = Math.floor(low / step + 1e-9); n <= Math.ceil(high / step - 1e-9); n++) ticks.push(n * step);
  return ticks;
}

// The parts of one row, measured from zero: side by side, or stacked (up and down apart).
function rowParts(view, row) {
  if (!view.stacked) return view.series.map((one) => ({ from: 0, to: one.values[row] ?? 0, one }));
  let up = 0;
  let down = 0;
  return view.series.map((one) => {
    const value = (one.values[row] ?? 0) / (view.whole ? view.whole[row] || 1 : 1);
    const from = value < 0 ? down : up;
    if (value < 0) down += value;
    else up += value;
    return { from, to: from + value, one };
  });
}

function valueRange(view) {
  const ends = view.rows.flatMap((_, row) => rowParts(view, row).map((part) => part.to));
  return [Math.min(0, ...ends), Math.max(0, ...ends)];
}

// The last part above or below zero: the one with no gap after it.
const isOutermost = (parts, part) =>
  part === parts.findLast(({ from, to }) => to !== from && to > from === part.to > part.from);

// With one series a single row can carry the highlight or a meaning.
function barColor(view, one, row) {
  if (view.many) return one.color;
  if (TONE_COLORS[row.tone]) return TONE_COLORS[row.tone];
  if (view.rows.some((each) => each.focus)) return row.focus ? '--chart-1' : '--chart-quiet';
  return view.kind === 'bars' && IS_OTHER.test(row.name) ? '--chart-other' : one.color;
}

// The table's own words where it has them, else a sum of what is on show.
function totalText(view, row) {
  if (view.series.length === 1) return view.series[0].texts[row];
  if (view.rows[row].total && !view.someHidden) return view.rows[row].total;
  return view.write(sum(view.series.map((one) => one.values[row])));
}

// What columns and lines share: the number axis, the grid and the names under the plot.
function drawAxes(view, width, low, high, right = 0) {
  const ticks = axisTicks(low, high);
  const [lowest, highest] = [ticks[0], ticks.at(-1)];
  const short = Math.max(Math.abs(lowest), Math.abs(highest)) >= 1e6;
  // 1.09, 1.10, 1.11 and not 1.09, 1.1, 1.11
  const fixed = (String(+(ticks[1] - ticks[0]).toPrecision(3)).split('.')[1] || '').length;
  const tickLabels = ticks.map((tick) => view.writeTick(tick, { short, digits: 0, fixed }));

  const left = Math.ceil(Math.max(...tickLabels.map((label) => textWidth(label)))) + 8;
  const top = 20;
  const bottom = top + PLOT_HEIGHT;
  const slot = (width - left - right) / view.rows.length;
  const x = (row) => left + slot * (row + 0.5);
  const y = (value) => bottom - ((value - lowest) / (highest - lowest)) * PLOT_HEIGHT;

  const grid = ticks.map((tick, i) => {
    const isZero = Math.abs(tick) < 1e-9;
    const at = Math.round(y(tick)) + 0.5;
    const line = make('line', {
      x1: left,
      x2: width,
      y1: at,
      y2: at,
      'stroke-width': 1,
      stroke: isZero && low < 0 ? 'var(--muted-foreground)' : 'var(--border)',
      'stroke-opacity': isZero ? undefined : 0.6,
    });
    return make('g', {}, line, drawText(left - 8, at + 4, tickLabels[i], { 'text-anchor': 'end' }));
  });

  const names = view.rows.map((row) => row.name);
  const widest = Math.max(...names.map((name) => textWidth(name)));
  let every = 1;
  let nameLines = names.map((name) => [name]);
  if (widest + 6 > slot) {
    if (view.ordered || names.length > 30) every = Math.ceil((widest + 10) / slot);
    else nameLines = names.map((name) => wrapLabel(name, slot - 6, 2));
  }
  const drawnNames = nameLines.flatMap((lines, row) => {
    if (row % every) return [];
    return lines.map((line, n) => {
      const half = textWidth(line) / 2; // the first and the last name stay inside the picture
      const at = clamp(x(row), half, width - half);
      return drawText(at, bottom + 18 + n * LINE_HEIGHT, line, { 'text-anchor': 'middle' });
    });
  });

  return {
    nodes: [...grid, ...drawnNames],
    left,
    top,
    bottom,
    slot,
    x,
    y,
    height: bottom + 8 + LINE_HEIGHT * Math.max(...nameLines.map((lines) => lines.length)),
  };
}

function drawColumns(view, width) {
  const [low, high] = valueRange(view);
  const axes = drawAxes(view, width, low, high);
  const count = view.series.length;
  const sideBySide = !view.stacked && count > 1;
  const columnWidth = sideBySide
    ? Math.min(64, (axes.slot * 0.72 + PART_GAP) / count - PART_GAP)
    : Math.min(96, axes.slot * 0.72);
  const groupWidth = sideBySide ? (columnWidth + PART_GAP) * count - PART_GAP : columnWidth;
  const columnLeft = (row, n) => axes.x(row) - groupWidth / 2 + (sideBySide ? n * (columnWidth + PART_GAP) : 0);

  const rows = view.rows.map((_, row) => rowParts(view, row));
  const groups = rows.map((parts, row) => {
    const group = make('g', { 'data-row': row });
    parts.forEach((part, n) => {
      const { from, to, one } = part;
      if (from === to) return;
      const upper = axes.y(Math.max(from, to));
      const lower = axes.y(Math.min(from, to));
      const gap = view.stacked && !isOutermost(parts, part) && lower - upper > PART_GAP + 1 ? PART_GAP : 0;
      const height = Math.max(lower - upper - gap, 1);
      const top = to > from ? lower - height : upper;
      group.append(drawBar(columnLeft(row, n), top, columnWidth, height, barColor(view, one, view.rows[row])));
    });
    return group;
  });

  // One number is written on the plot: of the highlighted column, else of the highest.
  const highest = (row) => Math.max(...rows[row].map((part) => part.to));
  const highlighted = view.rows.findIndex((row) => row.focus);
  const marked =
    highlighted >= 0 ? highlighted : view.rows.reduce((best, _, row) => (highest(row) > highest(best) ? row : best), 0);
  const parts = rows[marked];
  // A sum of parts above and below zero has no place on the plot.
  const mixedStack = view.stacked && count > 1 && low < 0;
  let mark;
  if (!mixedStack && parts.some(({ from, to }) => from !== to)) {
    const tallest = parts.reduce((best, part) => (part.to > best.to ? part : best));
    const x = sideBySide ? columnLeft(marked, parts.indexOf(tallest)) + columnWidth / 2 : axes.x(marked);
    const y = tallest.to <= 0 ? axes.y(Math.min(...parts.map((part) => part.to))) + 14 : axes.y(tallest.to) - 6;
    mark = valueLabel(x, y, sideBySide ? tallest.one.texts[marked] : totalText(view, marked), axes.left, width);
  }

  return {
    height: axes.height,
    nodes: [...axes.nodes, ...groups, mark],
    spots: rows.map((_, row) => ({ x: axes.x(row), y: axes.y(highest(row)), half: groupWidth / 2 })),
  };
}

function drawBars(view, width) {
  const [low, high] = valueRange(view);
  const count = view.series.length;
  const sideBySide = !view.stacked && count > 1;
  const oneStrip = view.stacked && view.rows.length === 1;

  // Left to right: the names, room for numbers below zero, the bars, room for numbers above zero.
  const widestName = Math.max(...view.rows.map((row) => textWidth(row.name)));
  const names = oneStrip ? 0 : Math.min(widestName, clamp(width * 0.35, 90, 200)) + 12;
  const numbers = view.rows.map((_, row) => {
    if (view.whole) return [];
    if (sideBySide) return view.series.map((one) => one.texts[row]);
    return [view.series.some((one) => one.values[row] !== null) ? totalText(view, row) : '—'];
  });
  const weight = (row) => (row.focus && !sideBySide ? 500 : undefined);
  const widths = numbers.flatMap((texts, row) => texts.map((text) => textWidth(text, weight(view.rows[row]))));
  const room = Math.max(0, ...widths) + (view.whole ? 0 : 8);
  const left = names + (low < 0 ? room : 0);
  const span = Math.max(width - left - (high > 0 || low === 0 ? room : 0), 20);
  const x = (value) => left + ((value - low) / (high - low || 1)) * span;
  const noneAbove = low < 0 && high === 0; // a zero then has its number on the left too: there is no room on the right

  const barHeight = sideBySide ? 16 : oneStrip ? 24 : 20;
  const groupHeight = sideBySide ? (barHeight + PART_GAP) * count - PART_GAP : barHeight;
  const nodes = [];
  const spots = [];
  let y = 0;
  view.rows.forEach((row, i) => {
    const nameLines = oneStrip ? [] : wrapLabel(row.name, names - 12);
    const slot = Math.max(groupHeight + (oneStrip ? 0 : 8), nameLines.length * LINE_HEIGHT + 4);
    const middle = y + slot / 2;
    const parts = rowParts(view, i);
    const group = make('g', { 'data-row': i });
    parts.forEach((part, n) => {
      const { from, to, one } = part;
      const top = middle - groupHeight / 2 + (sideBySide ? n * (barHeight + PART_GAP) : 0);
      const start = x(Math.min(from, to));
      const length = x(Math.max(from, to)) - start;
      const gap = view.stacked && !isOutermost(parts, part) && length > PART_GAP + 1 ? PART_GAP : 0;
      if (length) {
        const barLeft = to > from ? start : start + gap;
        group.append(drawBar(barLeft, top, Math.max(length - gap, 1), barHeight, barColor(view, one, row)));
      }
      if (sideBySide) {
        const below = noneAbove || to < from;
        group.append(
          drawText(below ? x(to) - 8 : x(to) + 8, top + barHeight / 2 + 4, numbers[i][n] || '—', {
            'text-anchor': below ? 'end' : undefined,
            fill: 'var(--foreground)',
          }),
        );
      }
    });
    const furthest = Math.max(...parts.map((part) => part.to));
    if (!sideBySide && numbers[i].length) {
      const lowest = Math.min(...parts.map((part) => part.to));
      const below = noneAbove || (furthest <= 0 && lowest < 0);
      group.append(
        drawText(below ? x(lowest) - 8 : x(Math.max(furthest, 0)) + 8, middle + 4, numbers[i][0], {
          'text-anchor': below ? 'end' : undefined,
          fill: 'var(--foreground)',
          'font-weight': weight(row),
        }),
      );
    }
    const drawnName = nameLines.map((line, n) =>
      drawText(0, middle + 4 + (n - (nameLines.length - 1) / 2) * LINE_HEIGHT, line, row.focus ? STRONG : {}),
    );
    nodes.push(...drawnName, group);
    spots.push({ x: x(furthest), y: middle, half: slot / 2 });
    y += slot;
  });
  if (!view.whole) {
    const zero = Math.round(x(0)) - 0.5;
    const stroke = low < 0 ? 'var(--muted-foreground)' : 'var(--border)';
    nodes.push(make('line', { x1: zero, x2: zero, y1: 0, y2: y, stroke, 'stroke-width': 1 }));
  }
  return { height: y, nodes, spots, horizontal: true };
}

// Columns start at zero. A line with small changes on a high level (a rate, a price) may start elsewhere.
function lineRange(values) {
  let low = Math.min(...values);
  let high = Math.max(...values);
  if (low > 0 && high - low > low * 0.4) low = 0;
  if (high < 0 && high - low > -high * 0.4) high = 0;
  if (low === high) return [Math.min(0, low), Math.max(0, high)];
  return [low, high];
}

function drawLines(view, width) {
  const [low, high] = lineRange(view.series.flatMap((one) => one.values).filter((value) => value !== null));

  // The names stand at the ends of the lines when they fit there. Then there is no legend.
  const lastRow = view.series.map((one) => one.values.findLastIndex((value) => value !== null));
  const nameWidth = Math.max(...view.series.map((one) => textWidth(one.name, 500))) + 12;
  const mayFit = view.many && nameWidth < width * 0.24;
  let axes = drawAxes(view, width, low, high, mayFit ? nameWidth : 0);
  const ends = view.series.map((one, n) => axes.y(one.values[lastRow[n]])).sort((a, b) => a - b);
  const namedAtEnd =
    mayFit && lastRow.every((row) => row === view.rows.length - 1) && ends.every((y, n) => !n || y - ends[n - 1] > 14);
  if (mayFit && !namedAtEnd) axes = drawAxes(view, width, low, high);

  const pointer = make('line', {
    class: 'pointer',
    y1: axes.top,
    y2: axes.bottom,
    stroke: 'var(--muted-foreground)',
    'stroke-width': 1,
    visibility: 'hidden',
  });
  const nodes = [...axes.nodes, pointer];
  const dot = (row, one, radius) => drawDot(axes.x(row), axes.y(one.values[row]), one.color, radius);
  // From the last series to the first, so that the first lies on top.
  [...view.series].reverse().forEach((one) => {
    let path = '';
    let connected = false;
    one.values.forEach((value, row) => {
      if (value !== null) {
        path += `${connected ? 'L' : 'M'}${roundPx(axes.x(row))} ${roundPx(axes.y(value))}`;
        const alone = !connected && (one.values[row + 1] ?? null) === null;
        if (alone) nodes.push(dot(row, one, 3)); // a line needs two points
      }
      connected = value !== null;
    });
    nodes.push(
      make('path', {
        d: path,
        fill: 'none',
        stroke: `var(${one.color})`,
        'stroke-width': 2,
        'stroke-linejoin': 'round',
        'stroke-linecap': one.dashed ? 'butt' : 'round',
        'stroke-dasharray': one.dashed ? '6 4' : undefined,
      }),
    );
    const end = lastRow[view.series.indexOf(one)];
    if (end >= 0) nodes.push(dot(end, one));
    if (namedAtEnd)
      nodes.push(drawText(axes.x(end) + 10, axes.y(one.values[end]) + 4, one.name, { fill: 'var(--foreground)' }));
  });

  // One number: at the highlighted row, else at the highest point of the main line.
  const main =
    view.series.find((one) => one.focus) || view.series.find((one) => one.color === '--chart-1') || view.series[0];
  const { values, texts } = main;
  const highlighted = view.rows.findIndex((row) => row.focus);
  const marked = highlighted >= 0 ? highlighted : values.indexOf(Math.max(...values.filter((value) => value !== null)));
  if (marked >= 0 && values[marked] !== null) {
    // On a slope the number moves to the side where the line doesn't run through it.
    const fall = Math.sign((values[marked - 1] ?? values[marked]) - values[marked]);
    const fallAfter = Math.sign(values[marked] - (values[marked + 1] ?? values[marked]));
    const shift = fall === fallAfter ? fall * (textWidth(texts[marked], 500) / 2 + 2) : 0;
    const x = axes.x(marked) + shift;
    nodes.push(valueLabel(x, axes.y(values[marked]) - 9, texts[marked], axes.left, width), dot(marked, main));
  }

  const spots = view.rows.map((_, row) => {
    const present = view.series.filter((one) => one.values[row] !== null);
    return {
      x: axes.x(row),
      y: Math.min(axes.bottom, ...present.map((one) => axes.y(one.values[row]))),
      half: 8,
      dots: present.map((one) => dot(row, one)),
    };
  });
  return { height: axes.height, nodes, spots, namedAtEnd };
}

// Columns whose names would not fit under them become bars.
function namesAreCramped(view, width) {
  if (view.ordered || view.rows.length > 30) return false;
  const room = (width - 40) / view.rows.length - 6;
  return view.rows.some(
    ({ name }) => wrapLabel(name, room, 9).length > 2 || name.split(/[\s\-/]/).some((word) => textWidth(word) > room),
  );
}

function drawChart(view, width) {
  let drawing;
  if (!view.series.length) drawing = { height: 40, nodes: [], spots: [] };
  else if (view.kind === 'line') drawing = drawLines(view, width);
  else if (view.kind === 'bars' || view.kind === 'share' || namesAreCramped(view, width))
    drawing = drawBars(view, width);
  else drawing = drawColumns(view, width);
  const size = { width, height: Math.ceil(drawing.height) };
  return { ...drawing, view, svg: make('svg', { ...size, 'aria-hidden': 'true' }, ...drawing.nodes) };
}
