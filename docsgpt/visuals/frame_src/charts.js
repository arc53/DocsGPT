// Gives the tables, fields and drawings of a visual what CSS alone can't: charts from <table data-chart>, a scroll hint
// on wide tables, the filled part of a slider, a name for a field that has none, readable text in scaled SVG. Our own
// code, so it also works when the visual's scripts are off.
//
// The table behind a chart stays in the page: for screen readers, for "Show as table" and CSV, and as what the reader
// sees when drawing fails.

// Cells that hold a number, with a currency or a unit, are aligned to the right.
const NUMBER_CELL =
  /^[^\p{L}\d]*(?:\p{Lu}{2,3}\s?)?[\d.,'’\s]+[^\p{L}\d]*(?:k|mio\.?|m|\p{Lu}{2,3}|zł|kr|₽)?[^\p{L}\d]*$/iu;
const isNumberCell = (text) => text.length < 50 && NUMBER_CELL.test(text); // a long text would hold the browser

const MAX_CHARTS = 100; // the tables after them stay tables

class Chart {
  constructor(table, scrollBox) {
    this.table = table;
    this.figure = scrollBox.parentElement;
    this.figure.className = 'chart';
    this.hiddenSeries = new Set(); // names switched off in the legend
    this.activeRow = -1; // the row the tooltip shows
    this.asTable = false;
    this.legend = make('div', { class: 'chart-legend' });
    // A slider is the role that lets a screen reader go through the rows with the arrow keys and read each one.
    this.plot = make('div', { class: 'chart-plot', tabindex: 0, role: 'slider', 'aria-valuemin': 1 });
    this.tooltip = make('div', { class: 'chart-tooltip', hidden: true });
    scrollBox.before(this.legend, this.plot);

    let timer;
    new ResizeObserver(() => {
      clearTimeout(timer);
      // The first drawing at once; while somebody drags a window edge, one drawing after the last step.
      if (this.drawing) timer = setTimeout(() => this.draw(), 120);
      else requestAnimationFrame(() => this.draw());
    }).observe(this.plot);
    const point = (event) => this.showTooltip(this.nearestRow(event));
    this.plot.addEventListener('pointermove', point);
    this.plot.addEventListener('pointerdown', point);
    this.plot.addEventListener('pointerleave', (event) => {
      if (event.pointerType === 'mouse') this.showTooltip(-1); // after a tap the tooltip stays
    });
    this.plot.addEventListener('blur', () => this.showTooltip(-1));
    this.plot.addEventListener('keydown', (event) => this.moveWithKeys(event));
    this.update();
  }

  /** Runs a step of the drawing. Any fault leaves the table on show. */
  attempt(step) {
    try {
      step();
    } catch (error) {
      this.data = null;
      this.figure.dataset.view = 'table';
      console.warn('Chart:', error);
    }
  }

  /** Reads the table again and draws. */
  update() {
    this.attempt(() => {
      this.data = chartData(this.table);
      this.draw();
    });
  }

  /** The data without the hidden series, and how the parts of a row stand together. */
  view() {
    const { data } = this;
    const series = data.series.filter((one) => !this.hiddenSeries.has(one.name));
    return {
      ...data,
      series,
      many: data.series.length > 1,
      someHidden: series.length < data.series.length,
      stacked: data.kind === 'stacked' || data.kind === 'share',
      whole: data.kind === 'share' && data.rows.map((_, row) => sum(series.map((one) => one.values[row]))),
    };
  }

  draw() {
    if (!this.data) return;
    this.attempt(() => {
      this.figure.dataset.view = this.asTable ? 'table' : 'chart';
      const width = Math.floor(this.plot.clientWidth);
      if (!width) return; // the table is on show, or a tab hides the chart; the size observer calls again
      this.drawing = drawChart(this.view(), width);
      this.plot.replaceChildren(this.drawing.svg, this.tooltip);
      this.plot.setAttribute('aria-label', this.titleText() || this.data.corner);
      this.plot.setAttribute('aria-valuemax', this.data.rows.length);
      this.drawLegend();
      this.showTooltip(this.activeRow < this.data.rows.length ? this.activeRow : -1);
    });
  }

  titleText() {
    return trimText(this.figure.querySelector('.title')?.textContent);
  }

  /** What the legend says after the name of a series: a single strip has no room for its numbers. */
  amount(one) {
    const { series, rows, kind, writeTick } = this.data;
    const isShown = ({ name }) => !this.hiddenSeries.has(name);
    const total = sum(series.filter(isShown).map(({ values }) => values[0]));
    if (kind !== 'share' || rows.length > 1 || !isShown(one) || !total) return '';
    return (writeTick(1).includes('%') ? '' : `${percentOf(one.values[0], total)} · `) + one.texts[0];
  }

  drawLegend() {
    const { series, kind } = this.data;
    const isShown = (one) => !this.hiddenSeries.has(one.name);

    const buttons = series.map((one) => {
      const amount = this.amount(one);
      const mark = make('i', {
        style: `--color:var(${one.color})`,
        class: kind === 'line' && one.dashed ? 'dashed' : undefined,
      });
      const button = make(
        'button',
        { type: 'button', 'aria-pressed': String(isShown(one)) },
        mark,
        one.name,
        amount && make('b', {}, amount),
      );
      button.addEventListener('click', () => {
        if (isShown(one)) this.hiddenSeries.add(one.name);
        else this.hiddenSeries.delete(one.name);
        this.draw();
      });
      return button;
    });

    this.legend.hidden = !!this.drawing.namedAtEnd || series.length < 2;
    // A legend that looks the same keeps its buttons: a press is lost when its button is replaced before the release.
    if (this.legend.isEqualNode(make('div', { class: 'chart-legend', hidden: this.legend.hidden }, ...buttons))) return;
    const focused = [...this.legend.children].indexOf(document.activeElement);
    this.legend.replaceChildren(...buttons);
    this.legend.children[focused]?.focus();
  }

  nearestRow({ clientX, clientY }) {
    if (!this.drawing) return -1;
    const { spots, horizontal } = this.drawing;
    const box = this.plot.getBoundingClientRect();
    const [axis, position] = horizontal ? ['y', clientY - box.top] : ['x', clientX - box.left];
    const distance = (row) => Math.abs(spots[row][axis] - position);
    return spots.reduce((best, _, row) => (best < 0 || distance(row) < distance(best) ? row : best), -1);
  }

  moveWithKeys(event) {
    if (!this.data) return;
    const last = this.data.rows.length - 1;
    const at = this.activeRow;
    const target = {
      ArrowRight: at + 1,
      ArrowDown: at + 1,
      ArrowLeft: at < 0 ? last : at - 1,
      ArrowUp: at - 1,
      Home: 0,
      End: last,
      Escape: -1,
    }[event.key];
    if (target === undefined) return;
    event.preventDefault();
    this.showTooltip(event.key === 'Escape' ? -1 : clamp(target, 0, last));
  }

  /** One tooltip for a whole row, with every series in it. */
  showTooltip(row) {
    const { drawing, plot, tooltip } = this;
    if (!drawing) return;
    const { svg, view, spots } = drawing;
    const spot = spots[row];
    this.activeRow = spot ? row : -1;
    tooltip.hidden = !spot;
    svg.querySelectorAll('.active').forEach((node) => node.classList.remove('active'));
    svg.querySelector('.active-dots')?.remove();
    const pointer = svg.querySelector('.pointer');
    pointer?.setAttribute('visibility', spot ? 'visible' : 'hidden');
    if (!spot) {
      plot.removeAttribute('aria-valuenow');
      plot.removeAttribute('aria-valuetext');
      return;
    }

    svg.querySelector(`[data-row="${row}"]`)?.classList.add('active');
    if (pointer) {
      const x = Math.round(spot.x) + 0.5;
      pointer.setAttribute('x1', x);
      pointer.setAttribute('x2', x);
      svg.append(make('g', { class: 'active-dots' }, ...spot.dots));
    }

    const { name } = view.rows[row];
    const heading = /^\d+$/.test(name) && view.corner ? `${view.corner}: ${name}` : name; // "Days late: 9"
    const lines = view.series.map((one) => {
      const total = view.whole && view.whole[row];
      const share = total && !one.texts[row].includes('%') && one.values[row] !== null;
      return { one, value: (one.texts[row] || '—') + (share ? ` · ${percentOf(one.values[row], total)}` : '') };
    });
    tooltip.replaceChildren(
      make('b', {}, heading),
      ...lines.map(({ one, value }) => {
        const color = barColor(view, one, view.rows[row]);
        const mark = view.many ? make('i', { style: `--color:var(${color})` }) : '';
        return make('span', {}, mark, make('em', {}, one.name), make('b', {}, value));
      }),
    );
    const spoken = lines.map(({ one, value }) => (view.many ? `${one.name} ${value}` : value)).join(', ');
    plot.setAttribute('aria-valuenow', row + 1);
    plot.setAttribute('aria-valuetext', `${heading}: ${spoken}`);
    this.placeTooltip(spot);
  }

  /** Beside the row, on the side with room, and never below the plot: that would make the page taller. */
  placeTooltip(spot) {
    const { clientWidth, clientHeight } = this.plot;
    const { offsetWidth: width, offsetHeight: height } = this.tooltip;
    let x;
    let y;
    if (this.drawing.horizontal) {
      x = spot.x - width / 2;
      y = spot.y + spot.half + 4;
      if (y + height > clientHeight) y = spot.y - spot.half - height - 4;
      y = Math.min(y, clientHeight - height);
    } else {
      x = spot.x + spot.half + 10;
      if (x + width > clientWidth) x = spot.x - spot.half - 10 - width;
      y = Math.min(Math.max(spot.y - 8, 0), clientHeight - height);
    }
    x = clamp(x, 0, Math.max(0, clientWidth - width));
    this.tooltip.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
  }

  showAsTable(asTable) {
    this.asTable = asTable;
    this.draw();
  }

  /**
   * The chart with its title and legend as a PNG data address, or null when there is none.
   *
   * `colors` are the theme values to draw with, by name ("--chart-1"): a saved picture is light even when the app is
   * dark. `font` is the file of our font, or null when the system's own is used.
   */
  async toPng(colors, font) {
    if (!this.data) return null;
    const width = 720;
    const margin = 16;
    const view = this.view();
    const { svg, height, namedAtEnd } = drawChart(view, width - 2 * margin);
    const content = [];
    let y = margin;

    const title = this.figure.querySelector('.title')?.cloneNode(true);
    const unit = title?.querySelector('small');
    unit?.remove();
    const heading = trimText(title?.textContent);
    // Measured as 12px text and drawn as 14px, so with less width.
    for (const line of heading ? wrapLabel(heading, (width - 2 * margin) / 1.2) : []) {
      y += 16;
      content.push(drawText(margin, y, line, { 'font-size': 14, 'font-weight': 600, fill: 'var(--foreground)' }));
      y += 4;
    }
    if (unit) content.push(drawText(margin, (y += 14), trimText(unit.textContent)));
    if (!namedAtEnd && view.many) {
      let x = margin;
      y += 20;
      for (const one of view.series) {
        const amount = this.amount(one);
        const nameWidth = textWidth(`${one.name} `);
        const entryWidth = nameWidth + textWidth(amount) + 28;
        if (x + entryWidth > width - margin && x > margin) {
          x = margin;
          y += 20;
        }
        content.push(drawDot(x + 4, y - 4, one.color), drawText(x + 14, y, one.name));
        if (amount) content.push(drawText(x + 14 + nameWidth, y, amount, STRONG));
        x += entryWidth;
      }
    }
    y += 12;
    content.push(make('g', { transform: `translate(${margin} ${y})` }, ...svg.childNodes));

    const picture = make(
      'svg',
      {
        width,
        height: Math.ceil(y + height + margin),
        'font-family': getComputedStyle(document.documentElement).fontFamily,
      },
      font &&
        make('style', {}, `@font-face{font-family:Inter;font-weight:100 900;src:url(${await dataAddress(font)})}`),
      make('rect', { width: '100%', height: '100%', fill: 'var(--background)' }),
      ...content,
    );
    // An image has no access to the page's fonts and variables.
    const code = new XMLSerializer()
      .serializeToString(picture)
      .replace(/var\((--[\w-]+)\)/g, (_, name) => colors[name] || 'currentColor');
    const image = new Image();
    image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(code)}`;
    await image.decode();
    const canvas = make('canvas', { width: image.width * 2, height: image.height * 2 }); // sharp on dense screens
    canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/png');
  }

  /** Its cells, row by row. The app writes the CSV file: a visual could send a file of its own. */
  toRows() {
    return plainRows(this.table);
  }
}

const dataAddress = (file) =>
  new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = reject;
    reader.readAsDataURL(file);
  });

const percentOf = (part, total) => `${Math.round((part / total) * 100)}%`;

function alignNumbers(table) {
  const rows = [...table.rows];
  const body = rows.filter((row) => row.querySelector('td'));
  const columns = Math.max(0, ...rows.map((row) => row.cells.length));
  for (let column = 1; column < columns; column++) {
    const filled = body
      .map((row) => trimText(row.cells[column]?.textContent))
      .filter((text) => /[\p{L}\d]/u.test(text));
    const numeric = filled.length > 0 && filled.every(isNumberCell);
    rows.forEach((row) => row.cells[column]?.classList.toggle('num', numeric));
  }
}

// The caption, shown above the scrolling part. A screen reader reads the real one in the table.
function copyCaption(table, figure) {
  figure.querySelector(':scope > .title')?.remove();
  if (!trimText(table.caption?.textContent)) return;
  const copy = table.caption.cloneNode(true);
  copy.querySelectorAll('[id]').forEach((element) => element.removeAttribute('id')); // scripts must find the real one
  figure.prepend(make('figcaption', { class: 'title', 'aria-hidden': 'true' }, ...copy.childNodes));
}

// A script hides a table to show another one: its title and its chart go with it.
// All are shown, then read, then hidden: one after the other the browser works out the whole page's style each time.
function followTables(tables) {
  const figures = new Map([...tables].map((table) => [table, table.closest('figure.chart, figure.table')]));
  figures.forEach((figure) => {
    if (figure?.style.display) figure.style.display = ''; // Safari keeps the old style of what is in a hidden element
  });
  const hidden = [...figures.keys()].filter((table) => getComputedStyle(table).display === 'none');
  hidden.forEach((table) => figures.get(table)?.style.setProperty('display', 'none'));
}

// Fades the side of a wide table that has more, and lets the arrow keys scroll it.
function markOverflow() {
  document.querySelectorAll('.scroll').forEach((box) => {
    const hidden = box.closest('.chart[data-view=chart]');
    const more = hidden ? 0 : box.scrollWidth - box.clientWidth;
    box.classList.toggle('more-left', more > 0 && box.scrollLeft > 2);
    box.classList.toggle('more-right', more - box.scrollLeft > 2);
    if (more > 2) box.tabIndex = 0;
    else box.removeAttribute('tabindex');
  });
}

// The label a reader sees at a field. A slider's is often the small line of its .stat, or just in front without a `for`.
function labelOf(field) {
  const own = field.closest('label') || field.labels[0];
  if (field.type !== 'range') return own;
  const stat = field.closest('.stat');
  const line = stat?.querySelector(':scope > span');
  if (line && stat.querySelectorAll('input, select, textarea').length === 1) return line;
  if (own) return own;
  const fields = [...document.querySelectorAll('label, input, select, textarea')];
  const before = fields[fields.indexOf(field) - 1];
  return before?.localName === 'label' && !before.htmlFor ? before : null;
}

// The words of a label, without the value and the fields in it. And if a name is left then, without a small line about
// them and without what is behind a slider: "€1,000 to €50,000".
function labelWords(label) {
  const copy = label.cloneNode(true);
  const without = (nodes) => {
    [...nodes].forEach((node) => node.remove());
    return trimText(copy.textContent).replace(/\s*[:=–—]$/, '');
  };
  const behind = [];
  let node = copy.querySelector('input[type=range]');
  while ((node = node?.nextSibling)) behind.push(node);
  const words = without(copy.querySelectorAll('output, input, select, textarea, button'));
  const shorter = [without(copy.querySelectorAll('small')), without(behind)];
  return shorter.reverse().find((name) => /\p{L}/u.test(name)) || words;
}

// In <label>Days <output>7</output><input></label> the label belongs to the <output>, and the field has no name for a
// screen reader.
function nameField(field) {
  if (!field.labels || field.labels.length || field.matches('[aria-label], [aria-labelledby], [title]')) return;
  const label = labelOf(field);
  const words = label && labelWords(label);
  if (words) field.setAttribute('aria-label', words);
}

// "<b>Accepted</b>Payment in 14 days": the name of a card or a step gets a line of its own.
// So does a small line between them: "<b>Payment</b><small>14 days later</small>Funds arrive".
function breakAfterName(name) {
  const isFirst = !name.previousElementSibling && !trimText(name.previousSibling?.nodeValue);
  const small = name.nextSibling?.localName === 'small' ? name.nextSibling : null;
  const text = (small || name).nextSibling?.nodeValue || '';
  if (!isFirst || !/^[^\p{Ll}\p{P}\s]/u.test(text)) return;
  name.style.display = 'block';
  if (small) small.style.display = 'block';
}

/**
 * Takes care of every table, slider, drawing and name in the page, now and when a script adds one.
 *
 * `onCount(number)` is told how many charts there are whenever that changes.
 */
function startCharts(onCount) {
  let charts = [];
  const liveCharts = () => charts.filter((chart) => chart.figure.isConnected && !chart.figure.hidden);
  let count = 0;
  const reportCount = () => {
    if (liveCharts().length !== count) onCount((count = liveCharts().length));
  };

  const tableSizes = new ResizeObserver(markOverflow);
  const adoptTable = (table) => {
    table.dataset.adopted = '';
    // A script replaced a table we had put in a box. A table in a cell of another one is not that.
    const around = table.parentElement.closest('table, figure.chart, figure.table');
    if (around?.localName === 'figure') around.replaceWith(table);
    const box = make('div', { class: 'scroll' });
    const figure = make('figure', { class: 'table' }, box);
    table.replaceWith(figure);
    box.append(table);
    box.addEventListener('scroll', markOverflow, { passive: true });
    tableSizes.observe(box);
    tableSizes.observe(table);

    let chart;
    let waiting = false;
    const refresh = () => {
      waiting = false;
      // A script can replace its table at every step: those that are gone don't count.
      if (charts.length >= MAX_CHARTS) charts = charts.filter(({ figure }) => figure.isConnected);
      const isChart = !!chart || (table.dataset.chart !== undefined && charts.length < MAX_CHARTS);
      copyCaption(table, figure);
      alignNumbers(table);
      // Only a header: a script fills the table later, or never, when scripts are off.
      figure.hidden = isChart && !table.querySelector('td');
      if (chart) chart.update();
      else if (isChart && !figure.hidden) charts.push((chart = new Chart(table, box)));
      reportCount();
    };
    refresh();
    new MutationObserver(() => followTables([table])).observe(table, { attributeFilter: ['hidden', 'style', 'class'] });
    new MutationObserver(() => {
      // The first rows are drawn at once: a frame off screen gets no animation frames and would report a wrong height.
      if (figure.hidden) refresh();
      else if (!waiting) {
        waiting = true;
        requestAnimationFrame(refresh);
      }
    }).observe(table, {
      childList: true,
      characterData: true,
      subtree: true,
      attributeFilter: ['data-chart', 'data-focus', 'data-tone'],
    });
  };

  // A drawing with a viewBox is scaled to the page, and its text with it. visual.css divides by --scale.
  const drawingSizes = new ResizeObserver((entries) => {
    for (const { target: svg } of entries) {
      const { width } = svg.getBoundingClientRect();
      const drawn = svg.viewBox.baseVal?.width;
      if (width && drawn) svg.style.setProperty('--scale', drawn / width);
    }
  });
  const fillSlider = (input) => {
    const min = Number(input.min) || 0;
    const max = input.max === '' ? 100 : Number(input.max);
    input.style.setProperty('--filled', `${((input.value - min) / (max - min || 1)) * 100}%`);
  };

  const scan = () => {
    const tables = document.querySelectorAll('table:not([data-adopted])');
    tables.forEach((table) => {
      try {
        adoptTable(table);
      } catch (error) {
        console.warn('Table:', error); // it stays an ordinary table
      }
    });
    followTables(tables);
    document.querySelectorAll('svg[viewBox]:not([data-adopted])').forEach((svg) => {
      svg.dataset.adopted = '';
      drawingSizes.observe(svg);
    });
    document.querySelectorAll('input[type=range]').forEach(fillSlider);
    document.querySelectorAll('input, select, textarea').forEach(nameField);
    document.querySelectorAll('.card > :is(b, strong), .steps > li > :is(b, strong)').forEach(breakAfterName);
    reportCount();
  };
  scan();
  new MutationObserver(scan).observe(document.documentElement, { childList: true, subtree: true });
  // A script can set a slider's value, or hide a table with a class further up, which changes nothing that is watched.
  const catchUp = () => {
    scan();
    followTables(document.querySelectorAll('table'));
  };
  for (const name of ['input', 'change', 'click']) addEventListener(name, () => setTimeout(catchUp));
  setTimeout(catchUp); // after the first run of the visual's scripts

  return {
    draw: () => liveCharts().forEach((chart) => chart.draw()),
    showAsTable(asTable) {
      liveCharts().forEach((chart) => chart.showAsTable(asTable));
      markOverflow();
    },
    toRows: (index) => liveCharts()[index]?.toRows() ?? null,
    toPng: async (index, colors, font) => (await liveCharts()[index]?.toPng(colors, font)) ?? null,
  };
}
