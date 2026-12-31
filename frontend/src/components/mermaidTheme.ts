import type { MermaidConfig } from 'mermaid';

import { visualTheme } from '../conversation/visualTheme';

const FONT = 'Inter, system-ui, sans-serif';

/** A `#rrggbb` colour as its three numbers. */
const channels = (hex: string) =>
  [1, 3, 5].map((at) => parseInt(hex.slice(at, at + 2), 16));

/**
 * The colours of one theme, whichever is on: a saved file is light on a dark page too. Mermaid computes
 * with colours, so it needs the values, not `var(--…)`.
 */
function readPalette(dark: boolean) {
  const { vars } = visualTheme(dark ? 'dark' : 'light');
  // A production build shortens `#ffffff` to `#fff`.
  const read = (name: string) =>
    vars[`--${name}`].replace(/^#(.)(.)(.)$/, '#$1$1$2$2$3$3');
  const background = read('background');
  return {
    background,
    foreground: read('foreground'),
    muted: read('muted'),
    border: read('border'),
    line: read('muted-foreground'),
    series: [1, 2, 3, 4, 5, 6, 7, 8].map((i) => read(`chart-${i}`)),
    /** A pale fill, but solid: a box hides the line behind it. */
    soft: (colour: string) => {
      const amount = dark ? 0.24 : 0.12;
      const under = channels(background);
      return `#${channels(colour)
        .map((top, i) => Math.round(top * amount + under[i] * (1 - amount)))
        .map((value) => value.toString(16).padStart(2, '0'))
        .join('')}`;
    },
  };
}

/**
 * Let a drawing lie on another colour: what is filled with the background (the labels on lines, the gaps
 * between slices) takes `--diagram-ground` where that is set. Only in tags and styles, so a label that
 * names the colour keeps its words.
 */
export function onAnyGround(svg: string, dark: boolean): string {
  const { background } = readPalette(dark);
  // The browser writes the colours of `themeCSS` its own way.
  const css = `rgb(${channels(background).join(', ')})`;
  return svg.replace(/<style[^]*?<\/style>|<[^>]*>/g, (part) =>
    [background, css].reduce(
      (text, own) => text.replaceAll(own, `var(--diagram-ground, ${own})`),
      part,
    ),
  );
}

/** Has a drawing a heading? Not every kind draws the title that its source gives. */
export const hasTitle = (drawing: HTMLElement): boolean =>
  [
    ...drawing.querySelectorAll(
      'text[class*="itle"]:not(.sectionTitle), .chart-title > text, .main > .title > text, svg > text:not([class])',
    ),
  ].some((text) => text.textContent?.trim());

/** Repeat a value over Mermaid's numbered variables: `pie1`, `pie2`, … */
const numbered = (name: string, values: string[], from = 0) =>
  Object.fromEntries(values.map((value, i) => [`${name}${i + from}`, value]));

/** The look of every Mermaid drawing: the app's colours, font, corners and line widths. */
export function mermaidTheme(dark: boolean): MermaidConfig {
  const { background, foreground, muted, border, line, series, soft } =
    readPalette(dark);
  // Mermaid counts to 12. From the ninth on: grey.
  const names = [...series, line, line, line, line];
  const [brand, blue, green, amber, red] = series;

  const themeVariables = {
    darkMode: dark,
    fontSize: '14px',
    dropShadow: 'none',
    background,
    primaryColor: muted,
    primaryTextColor: foreground,
    primaryBorderColor: border,
    secondaryColor: soft(brand),
    secondaryTextColor: foreground,
    secondaryBorderColor: brand,
    tertiaryColor: background,
    tertiaryTextColor: foreground,
    tertiaryBorderColor: border,
    lineColor: line,
    edgeLabelBackground: background,
    // sequence
    signalColor: line,
    activationBorderColor: brand,
    sequenceNumberColor: background,
    noteBkgColor: soft(brand),
    noteBorderColor: brand,
    noteTextColor: foreground,
    // railroad
    secondBkg: soft(brand),
    // entity table
    rowOdd: background,
    rowEven: muted,
    // gantt
    sectionBkgColor2: background,
    altSectionBkgColor: background,
    excludeBkgColor: muted,
    taskBkgColor: soft(brand),
    taskBorderColor: brand,
    activeTaskBkgColor: soft(blue),
    activeTaskBorderColor: blue,
    doneTaskBkgColor: muted,
    doneTaskBorderColor: border,
    critBkgColor: soft(red),
    critBorderColor: red,
    todayLineColor: line,
    vertLineColor: line,
    // mindmap, timeline, treemap, journey: a soft fill with the app's text on it
    ...numbered('cScale', names.map(soft)),
    ...numbered('cScalePeer', names),
    ...numbered('fillType', series.map(soft)),
    ...numbered('actor', series.slice(0, 6)),
    // git
    ...numbered('git', series),
    ...numbered('gitInv', series),
    ...numbered(
      'gitBranchLabel',
      series.map(() => foreground),
    ),
    commitLabelColor: line,
    commitLabelBackground: background,
    commitLabelFontSize: '12px',
    tagLabelFontSize: '12px',
    // charts: the solid colours
    ...numbered('pie', names, 1),
    ...numbered('venn', series, 1),
    pieOpacity: '1',
    pieStrokeColor: background,
    pieOuterStrokeWidth: '0px',
    pieSectionTextSize: '12px',
    pieLegendTextSize: '12px',
    pieLegendTextColor: line,
    quadrant1Fill: soft(brand),
    quadrant2Fill: background,
    quadrant3Fill: background,
    quadrant4Fill: background,
    quadrant1TextFill: line,
    quadrant2TextFill: line,
    quadrant3TextFill: line,
    quadrant4TextFill: line,
    quadrantPointFill: brand,
    xyChart: {
      plotColorPalette: series.join(','),
      ...Object.fromEntries(
        ['xAxis', 'yAxis'].flatMap((axis) => [
          [`${axis}LabelColor`, line],
          [`${axis}TitleColor`, line],
          [`${axis}TickColor`, border],
          [`${axis}LineColor`, border],
        ]),
      ),
    },
    radar: {
      axisStrokeWidth: 1,
      graticuleColor: border,
      graticuleOpacity: 0,
      curveOpacity: 0.12,
    },
    packet: {
      startByteColor: line,
      endByteColor: line,
      labelColor: foreground,
      titleColor: foreground,
      blockStrokeColor: border,
      blockFillColor: muted,
      byteFontSize: '12px',
    },
    // event modelling
    ...Object.fromEntries(
      Object.entries({
        Ui: line,
        Processor: brand,
        ReadModel: green,
        Command: blue,
        Event: amber,
      }).flatMap(([part, colour]) => [
        [`em${part}Fill`, soft(colour)],
        [`em${part}Stroke`, colour],
      ]),
    ),
    emSwimlaneBackgroundOdd: background,
    emSwimlaneBackgroundStroke: border,
    // architecture
    archEdgeColor: line,
    archEdgeArrowColor: line,
    archGroupBorderColor: border,
    archGroupBorderWidth: '1px',
    treeView: {
      labelFontSize: '14px',
      labelColor: foreground,
      lineColor: line,
      iconColor: line,
      descriptionColor: line,
    },
    cynefin: {
      boundaryWidth: 1,
      cliffColor: line,
      cliffWidth: 2,
      domainFontSize: 14,
      complexBg: background,
      complicatedBg: background,
      clearBg: background,
      chaoticBg: background,
      confusionBg: soft(brand),
    },
  };

  // What has no variable: heavy lines, square corners, fixed colours, and the colours of a series.
  const themeCSS = `
    .node rect, rect.actor, rect.note, .statediagram-note rect, .cluster rect, .section rect { rx: 10px; ry: 10px; }
    .label span[style*="color"], .label font { color: ${foreground} !important; }
    text { font-family: ${FONT} !important; }
    .node polygon:not([points^="-"]):not([points^="0,0"]) { fill: ${soft(brand)}; stroke: ${brand}; }
    .labelBkg, .edgeLabel .label span { background: ${background}; }
    circle[fill="white"] { fill: ${background}; }
    .flowchartTitleText, .classTitleText, .statediagramTitleText, .gitTitleText, .erDiagramTitleText, .titleText,
    .pieTitleText, .radarTitle, .packetTitle, .chart-title text, .main > .title text,
    text[font-size="4ex"], .venn-title { font-size: 14px; font-weight: 600; }
    .pieTitleText { transform: translateY(-14px); }
    .edgeTerminals, .c4-type text, .c4-descr text { font-size: 12px; }
    .treemapSectionValue { font-size: 12px !important; }
    line[class*="actor-line"], .actor-man line, .actor-man circle, .loopLine, .lineWrapper line, .task-line,
    line[marker-end*="arrowhead"] { stroke: ${line}; stroke-width: 1px; }
    .labelBox { stroke: ${line}; } marker[id$="arrowhead"] path { fill: ${line}; }
    .grid .tick { opacity: 1; }
    .grid .tick text { fill: ${line}; font-size: 12px; } .grid .tick line { stroke: ${border}; }
    ${[
      // The more dates under a plan, the fewer are written: every second, fourth, …
      [6, 2],
      [12, 4],
      [23, 8],
      [45, 16],
      [89, 32],
      [177, 64],
      [354, 128],
    ]
      .map(
        ([many, step]) =>
          `.grid:has(.tick:nth-child(${many})) .tick:not(:nth-child(${step}n + 2)) text { display: none; }`,
      )
      .join('')}
    /* Mermaid draws this line outside the plan too, through the names, and nothing says what it is. */
    line.today:not([style]) { display: none; }
    .eventWrapper { filter: none; }
    circle[class^="actor-"] { stroke: none; } circle[fill="#666"] { fill: ${line}; stroke: ${line}; }
    .milestoneText { font-style: normal; } .task { stroke-width: 1px; }
    .edge, .arrow { stroke-width: 2px; } .branch { stroke: ${border}; } .commit-label-bkg { opacity: 1; }
    ${names
      .map(
        (colour, i) => `
      .section-${i - 1} :is(rect, path, circle, polygon) { stroke: ${colour}; stroke-width: 1px; }
      .section-edge-${i - 1} { stroke: ${colour}; }
      .label${i} { fill: ${soft(colour)}; stroke: ${colour}; }
      .radarCurve-${i}, .radarLegendBox-${i} { fill: ${colour}; stroke: ${colour}; }`,
      )
      .join('')}
    .section-root :is(rect, path, circle, polygon) { fill: ${soft(brand)}; stroke: ${brand}; }
    [class*="node-line-"] { display: none; }
    .journey-section, .task[class*="task-type"] { stroke: none; }
    .face { fill: ${background}; stroke: ${line}; stroke-width: 1px; } .mouth { stroke: ${line}; }
    .links .link { stroke-opacity: 0.25; mix-blend-mode: normal !important; }
    .nodes .node > rect:only-child { fill: ${brand}; stroke: none; rx: 0; ry: 0; }
    :is(line, path, rect)[stroke="#444444"] { stroke: ${line}; } text[fill="#444444"] { fill: ${foreground}; }
    rect[style*="#087ebf"] { fill: ${brand} !important; }
    .sections .cluster rect { fill: ${muted}; stroke: none; }
    .items .node rect.basic { fill: ${background}; stroke: ${border}; }
    line[stroke="red"] { stroke: ${red}; } line[stroke="orange"] { stroke: ${amber}; }
    [class^="bar-plot"] ~ [class^="line-plot"] path {
      filter: drop-shadow(0 1.5px 0 ${background}) drop-shadow(0 -1.5px 0 ${background});
    }
  `;

  const c4 = Object.fromEntries(
    ['person', 'system', 'container', 'component'].flatMap((kind) =>
      ['', '_db', '_queue'].flatMap((shape) => [
        [`${kind}${shape}_bg_color`, brand],
        [`${kind}${shape}_border_color`, brand],
        [`external_${kind}${shape}_bg_color`, dark ? border : line],
        [`external_${kind}${shape}_border_color`, line],
      ]),
    ),
  );
  const axis = {
    labelFontSize: 12,
    titleFontSize: 12,
    axisLineWidth: 1,
    tickWidth: 1,
  };

  return {
    theme: 'base',
    look: 'classic',
    fontFamily: FONT,
    fontSize: 14,
    themeVariables,
    themeCSS,
    gantt: {
      useWidth: 600,
      fontSize: 12,
      sectionFontSize: 12,
      barHeight: 24,
      barGap: 6,
      leftPadding: 110,
    },
    journey: { titleFontSize: '14px' },
    // Below, a phone shows all of it.
    pie: { textPosition: 1.07, legendPosition: 'bottom' },
    quadrantChart: {
      titleFontSize: 14,
      xAxisLabelFontSize: 12,
      yAxisLabelFontSize: 12,
      quadrantLabelFontSize: 12,
      quadrantExternalBorderStrokeWidth: 1,
    },
    // Mermaid breaks the line between a name and its number, and Safari drops the break.
    sankey: { linkColor: line, prefix: ' ' },
    xyChart: {
      width: 600,
      height: 360,
      titleFontSize: 14,
      legendFontSize: 12,
      xAxis: axis,
      yAxis: axis,
    },
    c4,
  };
}

/**
 * The settings a drawing may not change for itself, as a list for Mermaid's `secure`: every font,
 * colour and theme setting of every kind, read from Mermaid's defaults. Directions, curves, names and
 * the like stay with the drawing.
 */
export function lookKeys(settings: object): string[] {
  const keys = Object.entries(settings).flatMap(([key, value]) => [
    ...(/font|colou?r|fill|stroke|theme|look|darkMode|textPosition/i.test(key)
      ? [key]
      : []),
    ...(value && typeof value === 'object' ? lookKeys(value) : []),
  ]);
  return [...new Set(keys)];
}

/** The series colour closest to a colour, or null for a grey. */
function nearest(colour: string, series: string[]): string | null {
  const paint = document.createElement('canvas').getContext('2d');
  if (!paint) return null;
  paint.fillStyle = '#808080'; // stays when the colour can't be read
  paint.fillStyle = colour;
  const read = paint.fillStyle; // `#rrggbb`, or `rgba(…)` when see-through
  const [r, g, b] = read.startsWith('#')
    ? channels(read)
    : (read.match(/[\d.]+/g) ?? []).map(Number);
  const top = Math.max(r, g, b);
  const range = top - Math.min(r, g, b);
  if (range < 13) return null;
  const hue =
    60 *
    (top === r
      ? ((g - b) / range + 6) % 6
      : top === g
        ? (b - r) / range + 2
        : (r - g) / range + 4);
  const [purple, blue, green, amber, red] = series;
  if (hue < 15 || hue >= 335) return red;
  if (hue < 70) return amber;
  if (hue < 170) return green;
  return hue < 245 ? blue : purple;
}

/** The kinds with `style` and `classDef` lines. In all others such a line is ordinary text. */
const STYLED =
  /^(?:flowchart|swimlane|state|class|er$|block|requirement|treemap|usecase)/;

/**
 * Where words can look like a style line: front matter, notes, comments, quotes and brackets. A note
 * left open takes the rest and brackets end somewhere, or many open ones would hold the page.
 */
const WORDS = [
  /^---\n[\s\S]*?\n---$/,
  /^[ \t]*note[ \t]+(?:left|right) of\b[^:\n]*(?=\n)[\s\S]*?(?:\n[ \t]*end note\b|(?![\s\S]))/,
  /%%.*/,
  /"[^"]*"/,
  /[[(][^\])"]{0,500}[\])]/,
]
  .map((part) => part.source)
  .join('|');
const ID = String.raw`[^\s,:;"]+`;
/** `style --> color: next` joins two boxes. */
const NO_ARROW = String.raw`(?!\S*(?:--|\.\.))`;
/** `style A fill:#f00`, `classDef a,b fill:#f00;`: what it is for, its rules and the semicolon. */
const STYLE_LINE =
  String.raw`(?<=^|;)([ \t]*(?:style|classDef|linkStyle)[ \t]+${NO_ARROW}${ID}(?:[ \t]*,[ \t]*${ID})*[ \t]+)` +
  String.raw`([\w-]+[ \t]*:[^;\n]*);?`;

/** Mermaid's `maxTextSize`, which a drawing can't change: it refuses a longer text. */
const MAX_LENGTH = 50_000;

/**
 * Swap the colours a drawing brings along for the nearest of ours: red stays red, but in our red, and
 * the text on it is always ours. Sizes, fonts and shadows in a style line are left out.
 */
export function recolour(code: string, kind: string, dark: boolean): string {
  if (code.length > MAX_LENGTH) return code;
  const { foreground, line, series, soft } = readPalette(dark);
  const solid = (colour: string) => nearest(colour, series) ?? line;

  // The points of a quadrant take only #hex.
  if (kind === 'quadrantChart')
    return code.replace(
      /(?<=(?::[ \t]*\[[\d., ]*\]|^[ \t]*classDef[ \t]).*color[ \t]*:[ \t]*)#[\da-f]{3,8}/gim,
      solid,
    );
  // C4 writes white text on solid boxes, so its own colours are left out.
  if (kind === 'c4')
    return code
      .replace(/^[ \t]*UpdateElementStyle\(.*$/gm, '')
      .replace(/,\s*\$(?:text|line)Color\s*=\s*"[^"]*"/g, '');
  if (kind === 'sequence')
    return code.replace(
      /(?<=^[ \t]*(?:rect|box)[ \t]+)(?:(?:rgb|hsl)a?\([^)]*\)|[a-z]+\b)/gim,
      (colour) =>
        CSS.supports('color', colour) && colour !== 'transparent'
          ? `rgb(${channels(soft(solid(colour))).join(', ')})` // #hex is no colour here
          : colour,
    );
  if (!STYLED.test(kind)) return code;
  return code.replace(
    new RegExp(`${WORDS}|${STYLE_LINE}`, 'gim'),
    (all, head?: string, rules?: string) => {
      if (!head || !rules) return all;
      const parts = rules
        .toLowerCase()
        .split(/(?<!\\),(?![^(]{0,100}\))/)
        .map((rule) => rule.split(/[:!]/).map((part) => part.trim()));
      // A member of a class called "style" is no style line.
      if (!(parts[0][0] in document.body.style)) return all;
      const kept = parts.flatMap(([key, value]) => {
        if (key === 'fill' || key === 'stroke') {
          if (/^(none|transparent)$/i.test(value)) return `${key}:${value}`;
          return `${key}:${key === 'fill' ? soft(solid(value)) : solid(value)}`;
        }
        return /^(stroke-width|stroke-dasharray|font-weight)$/.test(key)
          ? `${key}:${value}`
          : [];
      });
      // Mermaid reads `#171717;` as a character code, so the line ends here.
      return `${head}${[...kept, `color:${foreground}`].join(',')}${all.endsWith(';') ? '\n' : ''}`;
    },
  );
}
