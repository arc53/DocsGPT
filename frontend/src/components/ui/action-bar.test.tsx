import { act, useEffect } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { Eye, Pencil, Save, Trash2 } from 'lucide-react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  ActionBar,
  ActionBarTitle,
  fitActionBar,
  type ActionBarMeasure,
  type BarItem,
} from './action-bar';
import { Popover, PopoverContent, PopoverTrigger } from './popover';

// A row of plain numbers: each step below is forced by one number.
const base = (): ActionBarMeasure => ({
  start: { full: 200, min: 100 },
  views: { tabs: 300, picker: 100 },
  status: 120,
  main: 96,
  items: [
    { label: 100, icon: 38, priority: 2, movable: true, firstIntoMenu: false },
    { label: 100, icon: 38, priority: 1, movable: true, firstIntoMenu: false },
  ],
  menu: { trigger: 36, own: true },
  gaps: { cluster: 8, start: 24, between: 16 },
});

// Natural width of base(): left 200+24+300, right 120+100+100+96+36 + 4×8.
const NATURAL = 524 + 16 + 484;

describe('fitActionBar: the steps, in order', () => {
  it('keeps every form while the row fits', () => {
    const forms = fitActionBar(NATURAL, base());
    expect(forms).toEqual({
      step: 0,
      status: 'text',
      views: 'tabs',
      items: ['label', 'label'],
      title: 'full',
      rows: 1,
      viewsRow: 1,
      crumbs: null,
      overflows: false,
    });
  });

  it("step 1: the status text moves into the Main's tooltip", () => {
    const forms = fitActionBar(NATURAL - 1, base());
    expect(forms.step).toBe(1);
    expect(forms.status).toBe('tip');
    expect(forms.views).toBe('tabs');
  });

  it('step 1 needs a Main: with none the status keeps its words', () => {
    const measure = { ...base(), main: undefined };
    const forms = fitActionBar(NATURAL - 200, measure);
    expect(forms.status).toBe('text');
    expect(forms.views).toBe('picker');
  });

  it('step 2: the views become one picker', () => {
    // After step 1: 524 + 16 + (100 + 100 + 96 + 36 + 3×8) = 896.
    const forms = fitActionBar(895, base());
    expect(forms.step).toBe(2);
    expect(forms.views).toBe('picker');
    expect(forms.items).toEqual(['label', 'label']);
  });

  it('step 3: labels go lowest priority first, one at a time', () => {
    // After step 2: 324 + 16 + 356 = 696; one label off saves 62.
    const one = fitActionBar(679, base());
    expect(one.step).toBe(3);
    expect(one.items).toEqual(['label', 'icon']);
    const both = fitActionBar(633, base());
    expect(both.items).toEqual(['icon', 'icon']);
  });

  it('step 3: equal priorities go in row order, the first item first', () => {
    const measure = base();
    measure.items.forEach((item) => (item.priority = 0));
    expect(fitActionBar(679, measure).items).toEqual(['icon', 'label']);
  });

  it('step 4: icon-only items move into the ⋯, lowest priority first', () => {
    // After step 3: 324 + 16 + 232 = 572; one item into the ⋯ saves 46.
    const one = fitActionBar(571, base());
    expect(one.step).toBe(4);
    expect(one.items).toEqual(['icon', 'menu']);
    const both = fitActionBar(525, base());
    expect(both.items).toEqual(['menu', 'menu']);
  });

  it('step 4: an item with firstInto menu skips step 3', () => {
    const measure = base();
    measure.items[1].firstIntoMenu = true;
    // Step 3 can only take item 0: 696 - 62 = 634 does not fit 633.
    const forms = fitActionBar(633, measure);
    expect(forms.step).toBe(4);
    expect(forms.items).toEqual(['icon', 'menu']);
  });

  it('step 4: a row with no ⋯ of its own grows one for the first item in it', () => {
    const measure = { ...base(), menu: { trigger: 36, own: false } };
    // After step 3, with no ⋯: 324 + 16 + 188 = 528. The first item in it
    // brings the ⋯ (36 + 8), so it saves only 2.
    const forms = fitActionBar(527, measure);
    expect(forms.items).toEqual(['icon', 'menu']);
    expect(fitActionBar(528, measure).items).toEqual(['icon', 'icon']);
  });

  it('step 4 never moves an item that cannot go into a menu', () => {
    const measure = base();
    measure.items[0].movable = false;
    // After step 4: 324 + 16 + 38 + 96 + 36 + 2×8 = 526; any narrower, it stacks.
    const forms = fitActionBar(526, measure);
    expect(forms).toMatchObject({ step: 4, items: ['icon', 'menu'] });
    // Nor does row 2, once stacked: 38 + 96 + 36 + 16 = 186.
    expect(fitActionBar(10, measure).items).toEqual(['icon', 'menu']);
  });

  it('step 5: the title truncates once nothing else can go', () => {
    // After step 4: 324 + 16 + 140 = 480.
    const forms = fitActionBar(479, base());
    expect(forms.step).toBe(5);
    expect(forms.title).toBe('truncated');
    // The Main and the ⋯ never go, however narrow the row.
    expect(fitActionBar(10, base()).items).toEqual(['menu', 'menu']);
  });

  it('step 6: past step 5 the lead takes row 1, the actions row 2', () => {
    // After step 5, the title at its floor: 480 - (200 - 100) = 380.
    expect(fitActionBar(380, base())).toMatchObject({ step: 5, rows: 1 });
    const stacked = fitActionBar(379, base());
    expect(stacked).toEqual({
      step: 6,
      // The status stays in the tooltip; row 2 runs the items' steps again on its
      // own and has room for both labels: 100 + 100 + 96 + 36 + 3×8 = 356.
      status: 'tip',
      views: 'picker',
      items: ['label', 'label'],
      title: 'truncated',
      rows: 2,
      // Row 1: 100 + 24 + 100 = 224, the views still beside the start.
      viewsRow: 1,
      crumbs: null,
      overflows: false,
    });
    expect(fitActionBar(224, base()).viewsRow).toBe(1);
  });

  it('step 6: row 2 takes the items through labels, icons and the ⋯ again', () => {
    // Row 2 alone (row 1 needs 224): one label off at 355 (294), both at
    // 293 (232), one in the ⋯ at 231 (186).
    expect(fitActionBar(355, base()).items).toEqual(['label', 'icon']);
    expect(fitActionBar(293, base()).items).toEqual(['icon', 'icon']);
    expect(fitActionBar(231, base())).toMatchObject({
      step: 6,
      rows: 2,
      viewsRow: 1,
      items: ['icon', 'menu'],
    });
    // Row 2 as full as step 4 left it (the picker, then the Main and the
    // ⋯: 256): the same forms as before the stack.
    expect(fitActionBar(256, wideStart()).items).toEqual(['menu', 'menu']);
  });

  it('step 6: row 2 keeps firstInto, priorities, and drops an empty »', () => {
    const measure = base();
    measure.items[1].firstIntoMenu = true;
    // Item 1 skips the icon: once item 0's icon is not enough (294), it goes
    // straight from its label into the ⋯ (186).
    expect(fitActionBar(355, measure).items).toEqual(['icon', 'label']);
    expect(fitActionBar(293, measure).items).toEqual(['icon', 'menu']);
    // A row with no ⋯ of its own draws no » while nothing is in it.
    const bare = { ...base(), menu: { trigger: 36, own: false } };
    // Row 2: 100 + 38 + 96 + 2×8 = 250, no » (it would be 294).
    expect(fitActionBar(250, bare).items).toEqual(['label', 'icon']);
  });

  // A start of 200 at its floor: row 1 with the picker is 324, row 2 is the
  // Main and the ⋯, 96 + 8 + 36 = 140.
  const wideStart = (): ActionBarMeasure => ({
    ...base(),
    start: { full: 300, min: 200, back: 150 },
    views: { tabs: 300, picker: 100, icon: 60 },
  });

  it('step 6: views that do not fit row 1 start row 2', () => {
    const forms = fitActionBar(300, wideStart());
    expect(forms).toMatchObject({
      step: 6,
      rows: 2,
      viewsRow: 2,
      views: 'picker',
      crumbs: 'trail',
      overflows: false,
    });
    // Row 2: 100 + 16 + 140 = 256.
    expect(fitActionBar(256, wideStart()).step).toBe(6);
  });

  it('step 7: where the stack needs a third row, the lead collapses', () => {
    // Row 2 would need 256: the crumbs become ‹ and the picker its icon.
    const forms = fitActionBar(255, wideStart());
    expect(forms).toMatchObject({
      step: 7,
      rows: 2,
      crumbs: 'back',
      views: 'icon',
      // Collapsed, row 1 holds the icon picker: 150 + 24 + 60 = 234.
      viewsRow: 1,
      overflows: false,
    });
    // Narrower, the icon picker starts row 2: 60 + 16 + 140 = 216.
    expect(fitActionBar(233, wideStart())).toMatchObject({
      step: 7,
      rows: 2,
      viewsRow: 2,
      overflows: false,
    });
  });

  it('step 7: a start too wide for row 1 at its floor collapses its crumbs', () => {
    const measure = {
      ...base(),
      start: { full: 500, min: 400, back: 150 },
      views: undefined,
    };
    expect(fitActionBar(300, measure)).toMatchObject({
      step: 7,
      rows: 2,
      crumbs: 'back',
      views: null,
      overflows: false,
    });
  });

  it('never takes a third row: past step 7 the row overflows', () => {
    // Collapsed, row 1 needs 150 and row 2 216.
    expect(fitActionBar(216, wideStart()).overflows).toBe(false);
    const over = fitActionBar(215, wideStart());
    expect(over).toMatchObject({ step: 7, rows: 2, overflows: true });
  });

  it('a lead with nothing to collapse overflows at step 6', () => {
    // No crumbs and no icon for the picker: row 2 needs 256.
    const measure = {
      ...base(),
      start: { full: 300, min: 200 },
    };
    expect(fitActionBar(255, measure)).toMatchObject({
      step: 6,
      rows: 2,
      crumbs: null,
      views: 'picker',
      overflows: true,
    });
  });

  it('a row with no lead never stacks: it overflows once step 4 leaves it too wide', () => {
    const measure = { ...base(), start: undefined, views: undefined };
    // After step 4: 140.
    expect(fitActionBar(140, measure).overflows).toBe(false);
    const over = fitActionBar(139, measure);
    expect(over).toMatchObject({ step: 4, rows: 1, overflows: true });
  });
});

// The workflow builder toolbar, mock row 9 (Proposed). Natural widths, in
// px, read from the mock's strips in Chromium (design-review/concepts/
// buttons/mock.html, row 9); start = crumb + 8 + status badge, `min` with the
// name at 12ch. The status text carries its 8px margin. `back` (the crumb as
// ‹, the name at 12ch) and `icon` (the picker as its glyph) are read from the
// one-row bands of mock-audit section 2's Design drawing.
const BUILDER = {
  en: {
    start: { std: 363, long: 493, min: 312, back: 272 },
    tabs: 436,
    picker: 139,
    icon: 74,
    status: 123,
    saveDraft: 126,
    preview: 111,
    publish: 89,
  },
  de: {
    start: { std: 388, long: 518, min: 337, back: 290 },
    tabs: 465,
    picker: 141,
    icon: 74,
    status: 214,
    saveDraft: 179,
    preview: 120,
    publish: 141,
  },
  ru: {
    start: { std: 396, long: 526, min: 345, back: 302 },
    tabs: 454,
    picker: 121,
    icon: 74,
    status: 195,
    saveDraft: 202,
    preview: 162,
    publish: 138,
  },
};

const builder = (
  lang: keyof typeof BUILDER,
  name: 'std' | 'long' = 'std',
): ActionBarMeasure => {
  const w = BUILDER[lang];
  return {
    start: { full: w.start[name], min: w.start.min, back: w.start.back },
    views: { tabs: w.tabs, picker: w.picker, icon: w.icon },
    status: w.status,
    main: w.publish,
    items: [
      // Save draft: priority 1, straight into the ⋯ (recheck G3).
      {
        label: w.saveDraft,
        icon: 38,
        priority: 1,
        movable: true,
        firstIntoMenu: true,
      },
      // Preview: priority 2, icon-only at 38 (icon-field).
      {
        label: w.preview,
        icon: 38,
        priority: 2,
        movable: true,
        firstIntoMenu: false,
      },
    ],
    menu: { trigger: 36, own: true },
    gaps: { cluster: 8, start: 24, between: 16 },
  };
};

// A strip's row: its width less the 1px borders and the toolbar's px-6.
const row = (strip: number) => strip - 2 - 48;

describe('fitActionBar: the builder toolbar strips of mock row 9', () => {
  it('1440 en: no step, "Unsaved changes" in words', () => {
    expect(fitActionBar(row(1440), builder('en'))).toEqual({
      step: 0,
      status: 'text',
      views: 'tabs',
      items: ['label', 'label'],
      title: 'full',
      rows: 1,
      viewsRow: 1,
      crumbs: 'trail',
      overflows: false,
    });
  });

  // Step 1 takes the words off the row and leaves Publish as wide as it
  // was: 823 + 16 + 386 = 1225, 5px under the strip's 1230.
  it("1280 en: step 1 only, the status in Publish's tooltip", () => {
    const forms = fitActionBar(row(1280), builder('en'));
    expect(forms).toMatchObject({ step: 1, status: 'tip', views: 'tabs' });
    expect(forms.items).toEqual(['label', 'label']);
    expect(fitActionBar(row(1275), builder('en')).views).toBe('tabs');
    expect(fitActionBar(row(1274), builder('en')).views).toBe('picker');
  });

  it('1100 en: step 2, the tabs become the Overview picker', () => {
    expect(fitActionBar(row(1100), builder('en'))).toMatchObject({
      step: 2,
      items: ['label', 'label'],
    });
  });

  it('1024 en: still step 2', () => {
    expect(fitActionBar(row(1024), builder('en'))).toMatchObject({
      step: 2,
      items: ['label', 'label'],
    });
  });

  it('1100 de: step 3, Preview drops its label', () => {
    expect(fitActionBar(row(1100), builder('de'))).toMatchObject({
      step: 3,
      views: 'picker',
      items: ['label', 'icon'],
    });
  });

  it('1024 de: step 4, Save draft moves into the ⋯', () => {
    expect(fitActionBar(row(1024), builder('de'))).toMatchObject({
      step: 4,
      items: ['menu', 'icon'],
      title: 'full',
    });
  });

  it('1024 ru, a 60-character name: step 4 fits, the name stays whole', () => {
    expect(fitActionBar(row(1024), builder('ru', 'long'))).toMatchObject({
      step: 4,
      items: ['menu', 'icon'],
      title: 'full',
    });
  });
});

// The /design demo frame (mock-audit section 2): its px-6 and border are the
// strip's, so `row` holds. Every width stays on two rows at most and clips
// nothing.
// The /design "Action bar in a row" demo at a 340 frame (306px row): no ⋯
// of its own, so moved items go into a ». The items and the Main are the
// mock's measure-layer widths (Test retrieval 132, Reconnect 116, either
// icon 32, Sync now 90); the start and views are round numbers that put the
// picker on row 1, as the mock found.
describe('fitActionBar: the Action bar in a row demo', () => {
  const rowDemo = (): ActionBarMeasure => ({
    start: { full: 170, min: 100 },
    views: { tabs: 130, picker: 110 },
    main: 90,
    items: [
      // Test retrieval
      {
        label: 132,
        icon: 32,
        priority: 1,
        movable: true,
        firstIntoMenu: false,
      },
      // Reconnect
      {
        label: 116,
        icon: 32,
        priority: 0,
        movable: true,
        firstIntoMenu: false,
      },
    ],
    menu: { trigger: 32, own: false },
    gaps: { cluster: 8, start: 24, between: 16 },
  });

  it('340: Test retrieval keeps its label, Reconnect is icon-only, no »', () => {
    // Both labelled: 132 + 116 + 90 + 16 = 354 of 306; Reconnect (priority
    // 0) drops its label first: 270. Nothing is in the », so it goes.
    const forms = fitActionBar(306, rowDemo());
    expect(forms).toMatchObject({
      step: 6,
      rows: 2,
      viewsRow: 1,
      items: ['label', 'icon'],
      overflows: false,
    });
    expect(forms.items).not.toContain('menu');
  });
});

describe('fitActionBar: the /design frame past step 5', () => {
  const langs = ['en', 'de', 'ru'] as const;

  it('768: every language keeps one row', () => {
    // de at step 5: 337 + 24 + 141 + 16 + 141 + 8 + 36 = 703 of 718.
    for (const lang of langs)
      expect(fitActionBar(row(768), builder(lang))).toMatchObject({
        rows: 1,
        overflows: false,
      });
    expect(fitActionBar(row(768), builder('de'))).toMatchObject({
      step: 5,
      title: 'truncated',
    });
  });

  it('600: every language stacks with the picker on row 1', () => {
    for (const lang of langs)
      expect(fitActionBar(row(600), builder(lang))).toMatchObject({
        step: 6,
        rows: 2,
        viewsRow: 1,
        views: 'picker',
        status: 'tip',
        overflows: false,
      });
  });

  // Recheck R3 (mock-recheck rm2): row 2 runs the items' steps again on its
  // own width. The status stays in the tooltip, the views keep row 1's place.
  it('600: row 2 has room, so the items take their labels back', () => {
    // en: 126 + 111 + 89 + 36 + 3×8 = 386 of 550.
    expect(fitActionBar(row(600), builder('en')).items).toEqual([
      'label',
      'label',
    ]);
    // de: 179 + 120 + 141 + 36 + 24 = 500 of 550.
    expect(fitActionBar(row(600), builder('de')).items).toEqual([
      'label',
      'label',
    ]);
    // ru: 562 with both; Preview (priority 2) goes before Save draft only
    // because Save draft skips the icon step.
    expect(fitActionBar(row(600), builder('ru')).items).toEqual([
      'label',
      'icon',
    ]);
  });

  it('390 en: the picker starts row 2', () => {
    expect(fitActionBar(row(390), builder('en'))).toMatchObject({
      step: 6,
      rows: 2,
      viewsRow: 2,
      views: 'picker',
      crumbs: 'trail',
      overflows: false,
    });
  });

  it('390 de: Übersicht + Veröffentlichen + ⋯ would need a third row, so the lead collapses', () => {
    // Row 2 with the labelled picker: 141 + 16 + 141 + 8 + 36 = 342 > 340.
    expect(fitActionBar(row(390), builder('de'))).toMatchObject({
      step: 7,
      rows: 2,
      crumbs: 'back',
      views: 'icon',
      viewsRow: 2,
      overflows: false,
    });
  });

  it("390 en: the picker starts row 2, with room for Preview's icon", () => {
    // 139 + 16 + 38 + 89 + 36 + 16 = 334 of 340; Save draft stays in the ⋯.
    expect(fitActionBar(row(390), builder('en'))).toMatchObject({
      step: 6,
      viewsRow: 2,
      items: ['menu', 'icon'],
    });
  });

  it("390 de: the picker as its icon frees room for Preview's icon", () => {
    // 74 + 16 + 38 + 141 + 36 + 16 = 321 of 340. Narrowing from 600, de's
    // Preview goes into the ⋯ at step 6 and comes back here at step 7: the
    // rule, accepted in the recheck, not a special case.
    expect(fitActionBar(row(390), builder('de')).items).toEqual([
      'menu',
      'icon',
    ]);
  });

  it('keeps the picker and translated Publish together below 320px', () => {
    for (const lang of ['de', 'ru'] as const) {
      for (const width of [320, 288]) {
        expect(fitActionBar(row(width), builder(lang, 'long'))).toMatchObject({
          step: 7,
          rows: 2,
          viewsRow: 2,
          views: 'compact',
          items: ['menu', 'menu'],
        });
      }
    }
    // The English picker and the Main still fit with their normal frames.
    expect(fitActionBar(row(288), builder('en')).views).toBe('icon');
  });

  it('390: two rows in every language, with either name', () => {
    for (const lang of langs)
      for (const name of ['std', 'long'] as const)
        expect(fitActionBar(row(390), builder(lang, name))).toMatchObject({
          rows: 2,
          overflows: false,
        });
  });
});

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;
let available = 0;
let widths: Record<string, number> = {};
let resize: (() => void) | undefined;

const originalObserver = globalThis.ResizeObserver;
const originalRect = Element.prototype.getBoundingClientRect;
const clientWidth = Object.getOwnPropertyDescriptor(
  HTMLElement.prototype,
  'clientWidth',
);

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  available = 0;
  widths = {};
  // jsdom-like DOMs have no layout: the row's width and each hidden copy's
  // width come from the test.
  Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
    configurable: true,
    get(this: HTMLElement) {
      return this.getAttribute('data-slot') === 'action-bar' ? available : 0;
    },
  });
  Element.prototype.getBoundingClientRect = function (this: Element) {
    const key = this.getAttribute('data-measure');
    const width = key ? (widths[key] ?? 0) : 0;
    return {
      width,
      height: 0,
      x: 0,
      y: 0,
      top: 0,
      left: 0,
      right: width,
      bottom: 0,
      toJSON: () => ({}),
    } as DOMRect;
  };
  globalThis.ResizeObserver = class {
    constructor(callback: () => void) {
      resize = callback;
    }
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  if (clientWidth)
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', clientWidth);
  Element.prototype.getBoundingClientRect = originalRect;
  globalThis.ResizeObserver = originalObserver;
  resize = undefined;
});

const render = async (element: React.ReactElement) => {
  await act(async () => root.render(<MemoryRouter>{element}</MemoryRouter>));
};

const onPublish = vi.fn();
const items = (): BarItem[] => [
  {
    look: 'secondary',
    label: 'Save draft',
    icon: Save,
    priority: 1,
    firstInto: 'menu',
    onClick: vi.fn(),
  },
  { look: 'secondary', label: 'Preview', icon: Eye, priority: 2 },
  { look: 'main', label: 'Publish', onClick: onPublish },
];

const views = {
  label: 'Agent pages',
  value: 'overview',
  options: [
    { value: 'overview', label: 'Overview', icon: Pencil, to: '/a' },
    { value: 'logs', label: 'Logs', to: '/a/logs' },
  ],
};

const menu = [
  { label: 'Edit details', icon: Pencil, onClick: vi.fn() },
  {
    label: 'Delete',
    icon: Trash2,
    variant: 'destructive' as const,
    onClick: vi.fn(),
  },
];

const bar = (props: Partial<React.ComponentProps<typeof ActionBar>> = {}) => (
  <ActionBar
    place="chrome"
    start={<ActionBarTitle>Customer Renewal Desk</ActionBarTitle>}
    views={views}
    status="Unsaved changes"
    items={items()}
    menu={menu}
    menuLabel="More actions"
    {...props}
  />
);

// The live row, without the hidden copies it measures.
const live = () =>
  container.querySelector<HTMLElement>('[data-slot="action-bar"]')!;
const liveText = () => {
  const clone = live().cloneNode(true) as HTMLElement;
  clone.querySelector('[data-slot="action-bar-measure"]')?.remove();
  return clone.textContent ?? '';
};
const button = (name: string) =>
  Array.from(live().querySelectorAll<HTMLButtonElement>('button')).find(
    (el) =>
      !el.closest('[data-slot="action-bar-measure"]') &&
      (el.getAttribute('aria-label') ?? el.textContent) === name,
  );

// Widths for the builder in en (see BUILDER), keyed as the bar keys its copies.
const builderWidths = () => ({
  start: 363,
  'start-min': 312,
  'views-tabs': 436,
  'views-picker': 139,
  status: 123,
  main: 89,
  'item-0-label': 126,
  'item-0-icon': 38,
  'item-1-label': 111,
  'item-1-icon': 38,
  menu: 36,
});

describe('ActionBar', () => {
  it('draws every item in full where there is no layout to measure', async () => {
    await render(bar());
    expect(live().getAttribute('data-step')).toBe('0');
    expect(liveText()).toContain('Unsaved changes');
    expect(liveText()).toContain('Save draft');
    expect(liveText()).toContain('Overview');
    expect(liveText()).toContain('Logs');
    // No hidden copies until the row has a width.
    expect(
      container.querySelector('[data-slot="action-bar-measure"]'),
    ).toBeNull();
  });

  it('keeps the order: items, then the Main, then the ⋯ last', async () => {
    await render(bar());
    const cluster = live().querySelector('[data-slot="action-bar-items"]')!;
    const names = Array.from(cluster.querySelectorAll('button')).map(
      (el) => el.getAttribute('aria-label') ?? el.textContent,
    );
    expect(names).toEqual(['Save draft', 'Preview', 'Publish', 'More actions']);
    expect(button('Publish')!.getAttribute('data-variant')).toBe('default');
    expect(button('Preview')!.getAttribute('data-variant')).toBe('outline');
    expect(button('Preview')!.getAttribute('data-place')).toBe('chrome');
  });

  it('throws on a second Main', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => {});
    const twoMains: BarItem[] = [
      { look: 'main', label: 'Save' },
      { look: 'main', label: 'Publish' },
    ];
    try {
      await expect(render(bar({ items: twoMains }))).rejects.toThrow(
        /one Main/,
      );
    } finally {
      error.mockRestore();
    }
  });

  it('measures its own row and takes the steps the widths call for', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(bar());
    // Step 2: status → Publish's tooltip, tabs → the Overview picker.
    expect(live().getAttribute('data-step')).toBe('2');
    const cluster = live().querySelector('[data-slot="action-bar-items"]')!;
    expect(cluster.querySelector('[data-slot="action-bar-status"]')).toBeNull();
    // The words stay for a screen reader, as the Main's description.
    const described = document.getElementById(
      button('Publish')!.getAttribute('aria-describedby')!,
    );
    expect(described?.textContent).toBe('Unsaved changes');
    // Publish stays its bare label: no mark on the Main.
    expect(button('Publish')!.textContent).toBe('Publish');
    expect(live().querySelector('[data-slot="action-bar-dot"]')).toBeNull();
    expect(liveText()).not.toContain('Logs');
    const picker = button('Overview')!;
    expect(picker.getAttribute('data-variant')).toBe('combobox');
    expect(picker.querySelector('svg')).not.toBeNull();
  });

  it.each(['disabled', 'loading'] as const)(
    'a %s Main shows the status words from a focusable wrapper',
    async (state) => {
      widths = builderWidths();
      available = row(1100);
      await render(
        bar({
          items: [
            ...items().filter((item) => item.look !== 'main'),
            { look: 'main', label: 'Publish', [state]: true },
          ],
        }),
      );
      expect(live().getAttribute('data-step')).toBe('2');
      const publish = live().querySelector<HTMLButtonElement>(
        '[data-slot="action-bar-items"] [data-variant="default"]',
      )!;
      expect(publish.disabled).toBe(true);
      expect(
        document.getElementById(publish.getAttribute('aria-describedby')!)
          ?.textContent,
      ).toBe('Unsaved changes');
      // A disabled button gets no pointer events and no focus: the tooltip
      // hangs on a focusable wrapper.
      const trigger = publish.closest<HTMLElement>(
        '[data-slot="tooltip-trigger"]',
      )!;
      expect(trigger).not.toBe(publish);
      expect(trigger.tabIndex).toBe(0);
      await act(async () => trigger.focus());
      expect(
        document.querySelector('[data-slot="tooltip-content"]')?.textContent,
      ).toContain('Unsaved changes');
    },
  );

  // The builder's bar with its Main disabled or loading (or neither).
  const busyBar = (state: { disabled?: boolean; loading?: boolean } = {}) =>
    bar({
      items: [
        ...items().filter((item) => item.look !== 'main'),
        { look: 'main', label: 'Publish', ...state },
      ],
    });
  const mainTrigger = () =>
    live()
      .querySelector('[data-slot="action-bar-items"] [data-variant="default"]')!
      .closest<HTMLElement>('[data-slot="tooltip-trigger"]')!;

  it('an enabled Main carrying the status is one tab stop', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(busyBar());
    expect(live().getAttribute('data-step')).toBe('2');
    expect(mainTrigger().getAttribute('tabindex')).toBe('-1');
    // The stop is the button itself: enabled and in the tab order.
    const publish = button('Publish')!;
    expect(publish.disabled).toBe(false);
    expect(publish.tabIndex).toBe(0);
    await act(async () => publish.focus());
    expect(document.activeElement).toBe(publish);
    expect(
      document.querySelector('[data-slot="tooltip-content"]')?.textContent,
    ).toContain('Unsaved changes');
  });

  it.each(['disabled', 'loading'] as const)(
    'a focused Main carrying the status that turns %s keeps focus on its wrapper',
    async (state) => {
      widths = builderWidths();
      available = row(1100);
      await render(busyBar());
      await act(async () => button('Publish')!.focus());
      await render(busyBar({ [state]: true }));
      expect(document.activeElement).toBe(mainTrigger());
      expect(mainTrigger().tabIndex).toBe(0);
    },
  );

  it.each(['disabled', 'loading'] as const)(
    'a Main carrying the status that stops being %s hands focus to its button',
    async (state) => {
      widths = builderWidths();
      available = row(1100);
      await render(busyBar({ [state]: true }));
      await act(async () => mainTrigger().focus());
      await render(busyBar());
      // Enter and Space work at once.
      expect(document.activeElement).toBe(button('Publish'));
      expect(mainTrigger().getAttribute('tabindex')).toBe('-1');
    },
  );

  // Chromium blurs a focused element the moment it stops being focusable,
  // before the handoff to the button can run: the wrapper keeps -1 instead.
  it.each([
    ['ready', {}, '-1'],
    ['disabled', { disabled: true }, '0'],
    ['loading', { loading: true }, '0'],
  ] as const)(
    'a %s Main wrapper carrying the status stays focusable, a tab stop only while busy',
    async (_name, state, tabindex) => {
      widths = builderWidths();
      available = row(1100);
      await render(busyBar(state));
      expect(mainTrigger().getAttribute('tabindex')).toBe(tabindex);
    },
  );

  it.each(['disabled', 'loading'] as const)(
    'a focused Main without the status that turns %s keeps focus on its wrapper',
    async (state) => {
      widths = builderWidths();
      available = row(1440);
      await render(busyBar());
      expect(live().getAttribute('data-step')).toBe('0');
      await act(async () => button('Publish')!.focus());
      await render(busyBar({ [state]: true }));
      expect(document.activeElement).toBe(mainTrigger());
      expect(mainTrigger().tabIndex).toBe(0);
      await render(busyBar());
      expect(document.activeElement).toBe(button('Publish'));
      expect(mainTrigger().getAttribute('tabindex')).toBe('-1');
    },
  );

  // The accessible description of an element, by its id refs; a ref to a
  // missing element reads as "?".
  const description = (el: Element) =>
    (el.getAttribute('aria-describedby') ?? '')
      .split(/\s+/)
      .filter(Boolean)
      .map((id) => document.getElementById(id)?.textContent?.trim() ?? '?')
      .join(' | ');

  it.each(['disabled', 'loading'] as const)(
    'a %s Main carrying the status describes its wrapper by it once, tooltip open or not',
    async (state) => {
      widths = builderWidths();
      available = row(1100);
      await render(busyBar({ [state]: true }));
      const wrapper = mainTrigger();
      await act(async () => wrapper.focus());
      expect(document.activeElement).toBe(wrapper);
      expect(
        document.querySelector('[data-slot="tooltip-content"]'),
      ).not.toBeNull();
      expect(description(wrapper)).toBe('Unsaved changes');
      await act(async () => {
        wrapper.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        );
      });
      expect(document.activeElement).toBe(wrapper);
      expect(
        document.querySelector('[data-slot="tooltip-content"]'),
      ).toBeNull();
      expect(description(wrapper)).toBe('Unsaved changes');
    },
  );

  it('a busy Main without the status leaves its wrapper undescribed', async () => {
    widths = builderWidths();
    available = row(1440);
    await render(busyBar());
    await act(async () => button('Publish')!.focus());
    await render(busyBar({ loading: true }));
    expect(document.activeElement).toBe(mainTrigger());
    expect(mainTrigger().hasAttribute('aria-describedby')).toBe(false);
  });

  it('a busy Main without the status is no tab stop unless it had focus', async () => {
    widths = builderWidths();
    available = row(1440);
    await render(busyBar({ loading: true }));
    expect(live().getAttribute('data-step')).toBe('0');
    expect(mainTrigger().getAttribute('tabindex')).toBe('-1');
  });

  it('never pulls focus onto the Main when it turns busy or ready', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(busyBar());
    await act(async () => button('Preview')!.focus());
    await render(busyBar({ loading: true }));
    expect(document.activeElement).toBe(button('Preview'));
    await render(busyBar());
    expect(document.activeElement).toBe(button('Preview'));
  });

  it('a focused busy Main keeps its focus when the row widens past step 1', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(busyBar({ loading: true }));
    // The open tooltip observes its own size: keep the row's observer.
    const rowResize = resize;
    const wrapper = mainTrigger();
    await act(async () => wrapper.focus());
    available = row(1440);
    await act(async () => rowResize?.());
    expect(live().getAttribute('data-step')).toBe('0');
    expect(document.activeElement).toBe(wrapper);
    expect(wrapper.tabIndex).toBe(0);
    // The status left its tooltip: nothing left to describe it by.
    expect(wrapper.hasAttribute('aria-describedby')).toBe(false);
    await render(busyBar());
    expect(document.activeElement).toBe(button('Publish'));
  });

  // Radix reports no close of a tooltip it is told is closed: a blur while
  // the status is out of the tooltip must not leave it to reopen.
  it('a tooltip open when the row widened stays closed once the row narrows, focus gone', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(busyBar({ loading: true }));
    const rowResize = resize;
    await act(async () => mainTrigger().focus());
    expect(
      document.querySelector('[data-slot="tooltip-content"]'),
    ).not.toBeNull();
    available = row(1440);
    await act(async () => rowResize?.());
    expect(live().getAttribute('data-step')).toBe('0');
    await act(async () => button('Preview')!.focus());
    available = row(1100);
    await act(async () => rowResize?.());
    expect(live().getAttribute('data-step')).toBe('2');
    expect(document.activeElement).toBe(button('Preview'));
    expect(document.querySelector('[data-slot="tooltip-content"]')).toBeNull();
  });

  it('a tooltip open when the status cleared stays closed once it returns, focus gone', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(bar());
    await act(async () => button('Publish')!.focus());
    expect(
      document.querySelector('[data-slot="tooltip-content"]'),
    ).not.toBeNull();
    await render(bar({ status: undefined }));
    await act(async () => button('Preview')!.focus());
    await render(bar());
    expect(document.activeElement).toBe(button('Preview'));
    expect(document.querySelector('[data-slot="tooltip-content"]')).toBeNull();
  });

  // A popover trigger (the composer's): the bar measures it in both forms.
  it('tells a render item which copies only measure it', async () => {
    widths = builderWidths();
    available = row(1440);
    const composer = (
      form: 'label' | 'icon',
      context?: { measuring: boolean },
    ) => (
      <button type="button" data-measuring={String(context?.measuring)}>
        {form === 'label' ? 'Compose' : null}
      </button>
    );
    await render(bar({ items: [{ render: composer }, ...items()] }));
    const layer = live().querySelector('[data-slot="action-bar-measure"]')!;
    const copies = Array.from(live().querySelectorAll('[data-measuring]'));
    const flags = (inLayer: boolean) =>
      copies
        .filter((el) => layer.contains(el) === inLayer)
        .map((el) => el.getAttribute('data-measuring'));
    expect(flags(true)).toEqual(['true', 'true']);
    expect(flags(false)).toEqual(['false']);
  });

  it('mounts a render item that honours the flag once: one effect, one popover', async () => {
    widths = builderWidths();
    available = row(1440);
    const mounted = vi.fn();
    function Composer() {
      useEffect(() => mounted(), []);
      return (
        <Popover open>
          <PopoverTrigger asChild>
            <button type="button">Compose</button>
          </PopoverTrigger>
          <PopoverContent>Composer body</PopoverContent>
        </Popover>
      );
    }
    // Measured, it is a static trigger of the same width.
    const composer = (
      _form: 'label' | 'icon',
      context?: { measuring: boolean },
    ) =>
      context?.measuring ? (
        <button type="button">Compose</button>
      ) : (
        <Composer />
      );
    await render(bar({ items: [{ render: composer }, ...items()] }));
    expect(mounted).toHaveBeenCalledTimes(1);
    expect(
      document.querySelectorAll('[data-slot="popover-content"]'),
    ).toHaveLength(1);
  });

  it('re-reads its width when the row resizes', async () => {
    widths = builderWidths();
    available = row(1440);
    await render(bar());
    expect(live().getAttribute('data-step')).toBe('0');
    // After step 3: 526 + 16 + 329 = 871; Save draft in the ⋯: 737.
    available = 740;
    await act(async () => resize?.());
    expect(live().getAttribute('data-step')).toBe('4');
    // Preview is icon-only, named by its label; Save draft is in the ⋯.
    const preview = button('Preview')!;
    expect(preview.textContent).toBe('');
    expect(preview.getAttribute('data-variant')).toBe('outline');
    expect(preview.getAttribute('data-size')).toBe('icon-field');
    expect(button('Save draft')).toBeUndefined();
    // Publish keeps its label at any width.
    expect(button('Publish')!.textContent).toContain('Publish');
  });

  it('re-fits when only the gap class changes', async () => {
    // No CSS here: the row's own gap is 48px with gap-x-12, else none.
    const computed = window.getComputedStyle;
    const style = vi
      .spyOn(window, 'getComputedStyle')
      .mockImplementation((element, pseudo) => {
        const gap =
          element.getAttribute('data-slot') === 'action-bar' &&
          element.classList.contains('gap-x-12')
            ? '48px'
            : '0px';
        return new Proxy(computed(element, pseudo), {
          get: (target, key) =>
            key === 'columnGap' ? gap : Reflect.get(target, key),
        });
      });
    try {
      widths = builderWidths();
      // Every part in full, no gaps: 363 + 436 + 123 + 126 + 111 + 89 + 36.
      available = 1284;
      await render(bar());
      expect(live().getAttribute('data-step')).toBe('0');
      // The same width and copies; 48px between the halves no longer fits.
      await render(bar({ className: 'gap-x-12' }));
      expect(live().getAttribute('data-step')).toBe('1');
    } finally {
      style.mockRestore();
    }
  });

  it("puts the items it moved first in the ⋯, before the row's own", async () => {
    widths = builderWidths();
    // No CSS, so no gaps: step 4 on one row, both items in the ⋯.
    available = 660;
    await render(bar());
    const trigger = button('More actions')!;
    await act(async () => {
      trigger.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
    const rows = Array.from(
      document.querySelectorAll('[data-slot="dropdown-menu-item"]'),
    ).map((el) => el.textContent);
    expect(rows).toEqual(['Save draft', 'Preview', 'Edit details', 'Delete']);
  });

  it('draws a » overflow when the row has no ⋯ of its own', async () => {
    widths = { ...builderWidths(), menu: 36 };
    // Row 2 with Preview's icon is 139 + 126 + 38 + 89 = 392: Save draft
    // goes into the ».
    available = 380;
    await render(bar({ menu: undefined }));
    const trigger = button('More actions')!;
    expect(trigger).toBeDefined();
    expect(trigger.querySelector('.lucide-chevrons-right')).not.toBeNull();
  });

  // No CSS here, so no gaps. After step 4: 363 + 139 + 89 + 36 = 627;
  // the title at its 312px floor: 576. Stacked, row 1 is 312 + 139 = 451
  // and row 2 89 + 36 = 125.
  const lead = () =>
    live().querySelector<HTMLElement>('[data-slot="action-bar-lead"]')!;
  const cluster = () =>
    live().querySelector<HTMLElement>('[data-slot="action-bar-items"]')!;
  const parentCrumb = vi.fn();
  const crumbs = [{ label: 'Agents', to: '/agents', onClick: parentCrumb }];

  it('never clips the lead: past step 5 it stacks the actions under it', async () => {
    widths = builderWidths();
    available = row(1440);
    await render(bar());
    expect(live().getAttribute('data-step')).toBe('0');
    expect(lead().className).not.toContain('overflow-hidden');
    expect(live().className).not.toContain('flex-wrap');
    available = 576;
    await act(async () => resize?.());
    expect(live().getAttribute('data-step')).toBe('5');
    expect(live().className).not.toContain('flex-wrap');
    available = 575;
    await act(async () => resize?.());
    expect(live().getAttribute('data-step')).toBe('6');
    expect(lead().className).not.toContain('overflow-hidden');
    // Row 1 is the lead, whole; the actions wrap under it, at the end.
    expect(live().className).toContain('flex-wrap');
    expect(lead().className).toContain('basis-full');
    expect(cluster().className).toContain('ml-auto');
    expect(lead().contains(button('Overview')!)).toBe(true);
    // Row 2 has room again (126 + 111 + 89 + 36 = 362): the labels are back.
    expect(button('Save draft')!.textContent).toContain('Save draft');
    expect(button('Preview')!.textContent).toContain('Preview');
    available = row(1440);
    await act(async () => resize?.());
    expect(live().getAttribute('data-step')).toBe('0');
    expect(live().className).not.toContain('flex-wrap');
  });

  it('step 6: a picker that does not fit row 1 starts row 2', async () => {
    widths = builderWidths();
    available = 450;
    await render(bar());
    expect(live().getAttribute('data-step')).toBe('6');
    const picker = button('Overview')!;
    expect(lead().contains(picker)).toBe(false);
    // Before the actions, in the same row.
    const views = live().querySelector('[data-slot="action-bar-views"]')!;
    expect(views.contains(picker)).toBe(true);
    expect(views.nextElementSibling).toBe(cluster());
  });

  it('draws the crumbs as a trail before the start', async () => {
    widths = { ...builderWidths(), 'start-back': 272, 'views-icon': 74 };
    available = row(1440);
    await render(bar({ crumbs }));
    const trail = lead().querySelector('[data-slot="breadcrumb"]')!;
    const link = trail.querySelector<HTMLAnchorElement>('a')!;
    expect(link.textContent).toBe('Agents');
    expect(link.getAttribute('href')).toBe('/agents');
    expect(lead().textContent).toContain('Customer Renewal Desk');
  });

  it('step 7: rather than a third row, the crumbs become ‹ and the picker its icon', async () => {
    widths = { ...builderWidths(), 'start-back': 272, 'views-icon': 74 };
    // Row 1 can't hold the start at its 312 floor; collapsed, 272. Row 2
    // is then 74 + 89 + 36 = 199.
    available = 279;
    await render(bar({ crumbs }));
    expect(live().getAttribute('data-step')).toBe('7');
    expect(lead().querySelector('[data-slot="breadcrumb"]')).toBeNull();
    // ‹ goes where the parent crumb goes, named by it.
    const back = lead().querySelector<HTMLAnchorElement>('a[aria-label]')!;
    expect(back.getAttribute('aria-label')).toBe('Agents');
    expect(back.getAttribute('href')).toBe('/agents');
    expect(back.getAttribute('data-size')).toBe('icon');
    expect(back.getAttribute('data-shape')).toBe('pill');
    expect(back.getAttribute('data-variant')).toBe('ghost');
    expect(back.hasAttribute('type')).toBe(false);
    expect(back.querySelector('.lucide-chevron-left')).not.toBeNull();
    await act(async () => back.click());
    expect(parentCrumb).toHaveBeenCalledTimes(1);
    // The picker keeps its name, drawn as its glyph and the chevron.
    const picker = button('Overview')!;
    expect(picker.textContent).toBe('');
    expect(picker.getAttribute('data-variant')).toBe('combobox');
    expect(picker.querySelectorAll('svg')).toHaveLength(2);
    expect(lead().contains(picker)).toBe(false);
    // The floor is the collapsed start's.
    const start = live().querySelector<HTMLElement>(
      '[data-slot="action-bar-start"]',
    )!;
    expect(start.style.getPropertyValue('--start-min')).toBe('272px');
  });

  it('keeps both picker glyphs and its accessible name at the last step', async () => {
    widths = {
      ...builderWidths(),
      'start-back': 290,
      'views-icon': 74,
      main: 143,
    };
    available = 238;
    await render(bar({ crumbs }));
    const picker = button('Overview')!;
    expect(picker.getAttribute('data-size')).toBe('icon-field');
    expect(picker.querySelectorAll('svg')).toHaveLength(2);
    expect(cluster().contains(picker)).toBe(true);
    expect(lead().contains(picker)).toBe(false);
    expect(button('Publish')).toBeTruthy();
    available = 300;
    await act(async () => resize?.());
    expect(cluster().contains(button('Overview')!)).toBe(false);
  });

  it('drops the floor rather than clip when even step 7 does not fit', async () => {
    widths = { ...builderWidths(), 'start-back': 272, 'views-icon': 74 };
    available = 200;
    await render(bar({ crumbs }));
    expect(live().getAttribute('data-step')).toBe('7');
    expect(lead().className).not.toContain('overflow-hidden');
    const start = live().querySelector<HTMLElement>(
      '[data-slot="action-bar-start"]',
    )!;
    expect(start.style.getPropertyValue('--start-min')).toBe('');
    expect(cluster().className).toContain('flex-wrap');
  });

  it('floors the title at its 12ch width', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(bar());
    const start = live().querySelector<HTMLElement>(
      '[data-slot="action-bar-start"]',
    )!;
    expect(start.style.getPropertyValue('--start-min')).toBe('312px');
    expect(start.className).toContain('min-w-(--start-min,0)');
  });
});
