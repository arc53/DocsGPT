// @ts-expect-error -- the app has no Node types, and Vitest empties CSS imports
import { readFileSync } from 'node:fs';

import mermaid from 'mermaid';

import { lookKeys, mermaidTheme, onAnyGround, recolour } from './mermaidTheme';

/** Put the app's real tokens on the page. */
function loadTokens(css: string = readFileSync('src/index.css', 'utf8')): void {
  const style = document.createElement('style');
  style.textContent = css;
  document.head.replaceChildren(style);
}

describe('mermaidTheme', () => {
  beforeEach(() => {
    loadTokens();
    document.body.className = '';
    document.documentElement.className = '';
    // happy-dom has no canvas; a #hex colour reads back as it was set.
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
      fillStyle: '',
    } as unknown as null);
  });
  afterEach(() => {
    vi.restoreAllMocks();
    document.head.replaceChildren();
  });

  it.each([
    [false, '#ffffff', '#171717', '#7d54d1', '#ef4444'],
    [true, '#222327', '#fafafa', '#8855f1', '#dc2626'],
  ])(
    'takes its colours from index.css (dark: %s)',
    (dark, background, foreground, brand, red) => {
      // The page's own theme makes no difference: a file is light on a dark page too.
      for (const el of [document.documentElement, document.body])
        el.className = dark ? '' : 'dark';
      expect(mermaidTheme(dark).themeVariables).toMatchObject({
        darkMode: dark,
        background,
        primaryTextColor: foreground,
        pie1: brand,
        critBorderColor: red,
      });
      // Mermaid computes with these, so every one must be a plain colour.
      expect(JSON.stringify(mermaidTheme(dark))).not.toMatch(
        /undefined|NaN|var\(/,
      );
    },
  );

  it('follows a token that changes', () => {
    loadTokens(
      readFileSync('src/index.css', 'utf8').replace(
        '--primary: #7d54d1',
        '--primary: #123456',
      ),
    );
    expect(mermaidTheme(false).themeVariables.pie1).toBe('#123456');
  });

  it('reads the short colours of a production build', () => {
    const css = readFileSync('src/index.css', 'utf8');
    const full = JSON.stringify(mermaidTheme(false));
    expect(css).toContain('--background: #ffffff');
    loadTokens(css.replace('--background: #ffffff', '--background: #fff'));
    expect(JSON.stringify(mermaidTheme(false))).toBe(full);
  });

  // Mermaid writes a colour of ours as it is, and the browser one in `themeCSS`.
  it.each(['#222327', 'rgb(34, 35, 39)'])(
    'lets the ground of a drawing change, and no word in it (%s)',
    (own) => {
      const svg = (ground: string) =>
        `<svg><style>#a > b{fill:${ground};color:#fafafa;}</style><rect style="fill:${ground}"/><text>${own}</text></svg>`;
      expect(onAnyGround(svg(own), true)).toBe(
        svg(`var(--diagram-ground, ${own})`),
      );
      expect(onAnyGround(svg(own), false)).toBe(svg(own));
    },
  );

  it.each([5, 6, 11, 12, 22, 23, 44, 45, 88, 89, 176, 177, 365])(
    'leaves room between the dates under a plan with %i of them',
    (ticks) => {
      const style = document.createElement('style');
      style.textContent = mermaidTheme(false).themeCSS ?? '';
      document.head.append(style);
      document.body.innerHTML = `<div class="grid"><i></i>${'<p class="tick"><text>2027-01-17</text></p>'.repeat(ticks)}</div>`;
      const written = [...document.querySelectorAll('.tick')].flatMap(
        (tick, i) =>
          tick.matches(':first-child') ||
          getComputedStyle(tick.firstElementChild!).display === 'none'
            ? []
            : [i],
      );
      // The dates share about 415px, and "2027-01-17" is 66px wide.
      expect(written.length).toBeGreaterThan(1);
      expect(((written[1] - written[0]) * 415) / ticks).toBeGreaterThan(74);
    },
  );

  it('keeps a space between a name and its number in a sankey', () => {
    // Mermaid puts a line break there, and Safari drops it.
    expect(mermaidTheme(false).sankey?.prefix).toBe(' ');
  });

  it('locks the look of every kind but not its other settings', () => {
    const keys = lookKeys(mermaid.mermaidAPI.defaultConfig);
    expect(keys).toEqual(
      expect.arrayContaining([
        'theme',
        'themeVariables',
        'themeCSS',
        'look',
        'darkMode',
        'fontFamily',
        'fontSize',
        'actorFontFamily',
        'person_bg_color',
        'nodeColors',
        'sectionFills',
        'textPosition',
      ]),
    );
    for (const key of ['curve', 'mainBranchName', 'showDataLabel', 'gantt'])
      expect(keys).not.toContain(key);
  });
});

describe('recolour', () => {
  beforeEach(() => {
    loadTokens();
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
      fillStyle: '',
    } as unknown as null);
  });
  afterEach(() => {
    vi.restoreAllMocks();
    document.head.replaceChildren();
  });

  it.each([
    ['#ff0000', '#ef4444'],
    ['#ff9900', '#ca8a04'],
    ['#1b5e20', '#079455'],
    ['#01579b', '#2563eb'],
    ['#ff33f0', '#7d54d1'],
    ['#333333', '#6b6b6b'],
  ])('draws %s as our %s', (theirs, ours) => {
    expect(
      recolour(`flowchart LR\nstyle A stroke:${theirs}`, 'flowchart-v2', false),
    ).toBe(`flowchart LR\nstyle A stroke:${ours},color:#171717`);
  });

  it('fills with our soft colour and keeps only the line of a style', () => {
    expect(
      recolour(
        'flowchart LR\nA --> B\nclassDef hot,cold fill:#f00000,stroke:none,color:#fff,font-size:40px,stroke-width:4px,stroke-dasharray: 5 5;',
        'flowchart-v2',
        false,
      ),
    ).toBe(
      'flowchart LR\nA --> B\nclassDef hot,cold fill:#fde9e9,stroke:none,stroke-width:4px,stroke-dasharray:5 5,color:#171717\n',
    );
  });

  it.each([
    '(',
    '[',
    '\nnote right of a\nend ',
    'style ',
    'style a,',
    'style a:,',
    'style a\n',
  ])('takes a long text of %j in no time', (piece) => {
    const long = (length: number) => {
      const start = 'flowchart TD\nstyle a,';
      const code = start + piece.repeat((length - start.length) / piece.length);
      expect(code.length).toBeLessThanOrEqual(length);
      const started = performance.now();
      recolour(code, 'flowchart-v2', false);
      return performance.now() - started;
    };
    expect(long(50_000)).toBeLessThan(400);
    // Mermaid refuses a longer one, so nothing is done with it.
    expect(long(5_000_000)).toBeLessThan(400);
  });

  it('reads a style line in capitals too', () => {
    expect(
      recolour('flowchart LR\nstyle A FILL:#F00000', 'flowchart-v2', false),
    ).toBe('flowchart LR\nstyle A fill:#fde9e9,color:#171717');
  });

  it.each([
    [
      'flowchart-v2',
      'graph TD;A-->B;style A fill:#f00;style B fill:rgba(255, 0, 0, 0.3)',
    ],
    ['quadrantChart', 'quadrantChart\nA: [0.3, 0.6] radius: 9, color: #f00000'],
    ['quadrantChart', 'quadrantChart\nclassDef a stroke-color: #f00000'],
    ['c4', 'C4Context\nUpdateElementStyle(a, $bgColor="#f00000")'],
    ['c4', 'C4Context\nUpdateRelStyle(a, b, $lineColor="#f00000")'],
    ['sequence', 'sequenceDiagram\nrect rgb(255, 0, 0)\nA->>B: x\nend'],
  ])('replaces the colour in a %s: %j', (kind, code) => {
    expect(recolour(code, kind, false)).not.toMatch(/#f00|255, 0, 0/);
  });

  it('leaves the words of a long note alone', () => {
    const code = `stateDiagram-v2\nnote right of A\n${'x'.repeat(2100)}, the end note\nstyle A fill:#f00\nend note`;
    expect(recolour(code, 'stateDiagram', false)).toBe(code);
  });

  it.each([
    'note right of A: short',
    'note left of A\nlong\nend note',
    'Note left of A\nstyle B fill:#f00\nEnd note',
    'note left of A\nlong\nEnd note',
    'note "floats" as N',
  ])('reads a style line after a note: %j', (note) => {
    const style = (colour: string) =>
      `stateDiagram-v2\n${note}\nstyle A fill:${colour}`;
    expect(recolour(style('#f00000'), 'stateDiagram', false)).toBe(
      style('#fde9e9,color:#171717'),
    );
  });

  it.each([
    ['sequence', 'sequenceDiagram\nA->>B: style A fill:#f00'],
    ['mindmap', 'mindmap\n  root\n    style guide fill: the brand'],
    ['gantt', 'gantt\n  style review: a, 2026-01-05, 5d'],
    ['flowchart-v2', 'flowchart LR\nA["one\nstyle A fill:#f00\ntwo"] --> B'],
    ['flowchart-v2', 'flowchart LR\nA --> B %% style A fill:#f00'],
    ['flowchart-v2', '---\ntitle: x\nstyle A fill:#f00\n---\nflowchart LR\nA'],
    ['flowchart-v2', 'flowchart LR\nA[one\nstyle guide: two] --> B'],
    [
      'stateDiagram',
      'stateDiagram-v2\nnote right of A\nstyle A fill:#f00\nend note',
    ],
    ['stateDiagram', 'stateDiagram-v2\nstyle --> color: paint'],
    ['stateDiagram', 'stateDiagram-v2\nstyle a,b-->c color: paint'],
    ['classDiagram', 'classDiagram\nclass A {\nstyle name: string\n}'],
    ['er', 'erDiagram\nstyle ||--o{ color : has'],
    ['quadrantChart', 'quadrantChart\n"color: #f00000": [0.3, 0.6]'],
  ])('leaves the words of a %s alone: %j', (kind, code) => {
    expect(recolour(code, kind, false)).toBe(code);
  });
});
