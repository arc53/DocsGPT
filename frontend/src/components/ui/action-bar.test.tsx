import { act } from 'react';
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

// A row of plain numbers: each step below is forced by one number.
const base = (): ActionBarMeasure => ({
  start: { full: 200, min: 100 },
  views: { tabs: 300, picker: 100 },
  status: 120,
  main: { plain: 80, dotted: 96 },
  items: [
    { label: 100, icon: 38, priority: 2, movable: true, firstIntoMenu: false },
    { label: 100, icon: 38, priority: 1, movable: true, firstIntoMenu: false },
  ],
  menu: { trigger: 36, own: true },
  gaps: { cluster: 8, start: 24, between: 16 },
});

// Natural width of base(): left 200+24+300, right 120+100+100+80+36 + 4×8.
const NATURAL = 524 + 16 + 468;

describe('fitActionBar: the steps, in order', () => {
  it('keeps every form while the row fits', () => {
    const forms = fitActionBar(NATURAL, base());
    expect(forms).toEqual({
      step: 0,
      status: 'text',
      views: 'tabs',
      items: ['label', 'label'],
      title: 'full',
      overflows: false,
    });
  });

  it('step 1: the status text becomes a dot on the Main', () => {
    const forms = fitActionBar(NATURAL - 1, base());
    expect(forms.step).toBe(1);
    expect(forms.status).toBe('dot');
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
    const forms = fitActionBar(400, measure);
    expect(forms.items).toEqual(['icon', 'menu']);
  });

  it('step 5: the title truncates once nothing else can go', () => {
    // After step 4: 324 + 16 + 140 = 480.
    const forms = fitActionBar(479, base());
    expect(forms.step).toBe(5);
    expect(forms.title).toBe('truncated');
    // The Main and the ⋯ never go, however narrow the row.
    expect(fitActionBar(10, base()).items).toEqual(['menu', 'menu']);
  });

  it('says the row overflows only when the truncated title still does not fit', () => {
    // After step 5, the title at its floor: 480 - (200 - 100) = 380.
    expect(fitActionBar(479, base()).overflows).toBe(false);
    expect(fitActionBar(380, base()).overflows).toBe(false);
    const over = fitActionBar(379, base());
    expect(over.step).toBe(5);
    expect(over.overflows).toBe(true);
    // Every earlier step leaves a row that fits.
    expect(fitActionBar(571, base()).overflows).toBe(false);
  });

  it('a row with no title overflows once step 4 leaves it too wide', () => {
    const measure = { ...base(), start: undefined };
    // After step 4: 100 + 16 + 140 = 256.
    expect(fitActionBar(256, measure).overflows).toBe(false);
    const over = fitActionBar(255, measure);
    expect(over.step).toBe(4);
    expect(over.overflows).toBe(true);
  });
});

// The workflow builder toolbar, mock row 9 (Proposed). Natural widths, in
// px, read from the mock's strips in Chromium (design-review/concepts/
// buttons/mock.html, row 9); start = crumb + 8 + status badge, `min` with the
// name at 12ch. The status text carries its 8px margin.
const BUILDER = {
  en: {
    start: { std: 363, long: 493, min: 312 },
    tabs: 436,
    picker: 139,
    status: 123,
    saveDraft: 126,
    preview: 111,
    publish: { plain: 89, dotted: 105 },
  },
  de: {
    start: { std: 388, long: 518, min: 337 },
    tabs: 465,
    picker: 141,
    status: 214,
    saveDraft: 179,
    preview: 120,
    publish: { plain: 141, dotted: 157 },
  },
  ru: {
    start: { std: 396, long: 526, min: 345 },
    tabs: 454,
    picker: 121,
    status: 195,
    saveDraft: 202,
    preview: 162,
    publish: { plain: 138, dotted: 154 },
  },
};

const builder = (
  lang: keyof typeof BUILDER,
  name: 'std' | 'long' = 'std',
): ActionBarMeasure => {
  const w = BUILDER[lang];
  return {
    start: { full: w.start[name], min: w.start.min },
    views: { tabs: w.tabs, picker: w.picker },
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
      overflows: false,
    });
  });

  // The strip is drawn at step 1, before Save draft gained its Save glyph
  // (recheck G3): with it, step 1 leaves the row 11px over (the strip
  // truncates the name by that much), so the tabs fold too.
  it('1280 en: the status dot, and the tabs fold by 11px', () => {
    const forms = fitActionBar(row(1280), builder('en'));
    expect(forms.status).toBe('dot');
    expect(forms.views).toBe('picker');
    expect(forms.items).toEqual(['label', 'label']);
    expect(fitActionBar(row(1291), builder('en')).views).toBe('tabs');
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
  'main-dot': 105,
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
    await expect(render(bar({ items: twoMains }))).rejects.toThrow(/one Main/);
    error.mockRestore();
  });

  it('measures its own row and takes the steps the widths call for', async () => {
    widths = builderWidths();
    available = row(1100);
    await render(bar());
    // Step 2: status → dot on Publish, tabs → the Overview picker.
    expect(live().getAttribute('data-step')).toBe('2');
    const cluster = live().querySelector('[data-slot="action-bar-items"]')!;
    expect(cluster.querySelector('[data-slot="action-bar-status"]')).toBeNull();
    // The words stay for a screen reader, as the Main's description.
    const described = document.getElementById(
      button('Publish')!.getAttribute('aria-describedby')!,
    );
    expect(described?.textContent).toBe('Unsaved changes');
    expect(
      button('Publish')!.querySelector('[data-slot="action-bar-dot"]'),
    ).not.toBeNull();
    expect(liveText()).not.toContain('Logs');
    const picker = button('Overview')!;
    expect(picker.getAttribute('data-variant')).toBe('combobox');
    expect(picker.querySelector('svg')).not.toBeNull();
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

  it("puts the items it moved first in the ⋯, before the row's own", async () => {
    widths = builderWidths();
    available = 400;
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
    available = 400;
    await render(bar({ menu: undefined }));
    const trigger = button('More actions')!;
    expect(trigger).toBeDefined();
    expect(trigger.querySelector('.lucide-chevrons-right')).not.toBeNull();
  });

  // No CSS here, so no gaps. After step 4: 363 + 139 + 105 + 36 = 643;
  // the title at its 312px floor: 592.
  it('clips the lead only when the row overflows at the last step', async () => {
    const lead = () =>
      live().querySelector<HTMLElement>('[data-slot="action-bar-lead"]')!;
    widths = builderWidths();
    available = row(1440);
    await render(bar());
    expect(lead().className).not.toContain('overflow-hidden');
    available = 592;
    await act(async () => resize?.());
    expect(live().getAttribute('data-step')).toBe('5');
    expect(lead().className).not.toContain('overflow-hidden');
    available = 591;
    await act(async () => resize?.());
    expect(live().getAttribute('data-step')).toBe('5');
    expect(lead().className).toContain('overflow-hidden');
    available = row(1440);
    await act(async () => resize?.());
    expect(lead().className).not.toContain('overflow-hidden');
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
