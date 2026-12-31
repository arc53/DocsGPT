import * as React from 'react';
import {
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronsRight,
  type LucideIcon,
} from 'lucide-react';
import { Link } from 'react-router-dom';

import { actionVariant } from '@/components/ui/actions';
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbSeparator,
} from '@/components/ui/breadcrumb';
import { Button } from '@/components/ui/button';
import {
  ActionMenu,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuTrigger,
  type MenuOption,
} from '@/components/ui/dropdown-menu';
import { IconButton } from '@/components/ui/icon-button';
import { NavTab } from '@/components/ui/tabs';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn, focusRing } from '@/lib/utils';

type MainItem = {
  look: 'main';
  label: string;
  onClick?: () => void;
  loading?: boolean;
  disabled?: boolean;
};

type ActionItem = {
  look: 'secondary' | 'quiet';
  label: string;
  /** Required: an icon is what the button turns into (Rule 5). */
  icon: LucideIcon;
  /** Higher stays longer; equal ones go in row order. Default 0. */
  priority?: number;
  tint?: 'destructive';
  /** Skip the icon step and go straight into the ⋯ (the builder's Save draft). */
  firstInto?: 'menu';
  onClick?: () => void;
  loading?: boolean;
  disabled?: boolean;
};

type RenderItem = {
  /**
   * A popover trigger (the composer's): it drops its label, never moves.
   * The bar also mounts a hidden copy in each form to measure it, with
   * `measuring` true: return a static trigger of the same width there, with
   * no popover root and no effects, that never opens.
   */
  render: (
    form: 'label' | 'icon',
    context: { measuring: boolean },
  ) => React.ReactElement;
  priority?: number;
  look?: undefined;
};

type BarItem = MainItem | ActionItem | RenderItem;

type BarViewOption = {
  value: string;
  label: string;
  /** Drawn in the picker and its menu; tabs and segments stay words. */
  icon?: LucideIcon;
  /** A heading in the picker's menu, above the first option of its group. */
  group?: string;
  /** A route: options with `to` are NavTabs, without a segmented group. */
  to?: string;
};

type BarViews = {
  /** The tabs' or the group's accessible name ("Agent pages"). */
  label: string;
  value: string;
  options: BarViewOption[];
  /** A segment or a picker row picked (not called for a route). */
  onValueChange?: (value: string) => void;
  /** A route's click: the builder passes its leave guard. */
  onNavigate?: (event: React.MouseEvent<HTMLAnchorElement>) => void;
};

/** A parent crumb: a route (`to`) or a callback, as the crumb's own link. */
type BarCrumb = {
  label: string;
  /** A route: the crumb is a `Link`; without it, a button. */
  to?: string;
  /** The crumb's click (a leave guard, a view held in state). */
  onClick?: React.MouseEventHandler<HTMLElement>;
};

type ItemForm = 'label' | 'icon' | 'menu';
type ViewForm = 'tabs' | 'picker' | 'icon' | 'compact';

/** What `fitActionBar` decides: one form per part of the row. */
type ActionBarForms = {
  /** The last step taken, 0 when the row fits as it is. */
  step: 0 | 1 | 2 | 3 | 4 | 5 | 6 | 7;
  /** `tip` (step 1): the words in the Main's tooltip and description. */
  status: 'text' | 'tip' | null;
  /** Step 7 keeps the glyph and chevron, in one icon frame at the narrowest. */
  views: ViewForm | null;
  /** One per item that is not the Main, in row order. */
  items: ItemForm[];
  title: 'full' | 'truncated';
  /** 2 from step 6: the lead on row 1, the actions under it. */
  rows: 1 | 2;
  /** Stacked, the views follow the start on row 1, or start row 2. */
  viewsRow: 1 | 2;
  /** `back` (step 7): the parent crumb as one ‹. Null with no crumbs. */
  crumbs: 'trail' | 'back' | null;
  /** Too wide even at step 7 (or step 4 with no lead): nothing left to take. */
  overflows: boolean;
};

type ItemMeasure = {
  label: number;
  icon: number;
  priority: number;
  /** It can go into a menu (a render item can't). */
  movable: boolean;
  firstIntoMenu: boolean;
};

/** The natural widths `fitActionBar` decides from, in px. */
type ActionBarMeasure = {
  /**
   * The crumbs and the start: `min` with the title at ~12ch, `back` with the
   * crumbs as ‹ and the title at ~12ch (absent when there are no crumbs).
   */
  start?: { full: number; min: number; back?: number };
  /** `icon` is absent when the current view has no icon. */
  views?: { tabs: number; picker: number; icon?: number };
  /** The status text, with its margin. */
  status?: number;
  /** The Main; it keeps its width at every step. */
  main?: number;
  /** Every item that is not the Main, in row order. */
  items: ItemMeasure[];
  /** The ⋯ trigger; `own` when the row has a menu of its own. */
  menu: { trigger: number; own: boolean };
  /** Between items, between the start and the views, and between the halves. */
  gaps: { cluster: number; start: number; between: number };
};

const sum = (widths: number[], gap: number) =>
  widths.length === 0
    ? 0
    : widths.reduce((total, width) => total + width, 0) +
      gap * (widths.length - 1);

/** The widths of the row's parts in their current forms. */
function partWidths(measure: ActionBarMeasure, forms: ActionBarForms) {
  const start = measure.start
    ? forms.crumbs === 'back' && measure.start.back !== undefined
      ? measure.start.back
      : forms.title === 'truncated'
        ? measure.start.min
        : measure.start.full
    : undefined;
  const views = measure.views
    ? forms.views === 'icon' && measure.views.icon !== undefined
      ? measure.views.icon
      : forms.views === 'picker'
        ? measure.views.picker
        : measure.views.tabs
    : undefined;
  const actions: number[] = [];
  if (measure.status !== undefined && forms.status === 'text')
    actions.push(measure.status);
  measure.items.forEach((item, index) => {
    const form = forms.items[index];
    if (form !== 'menu') actions.push(form === 'icon' ? item.icon : item.label);
  });
  if (measure.main !== undefined) actions.push(measure.main);
  if (measure.menu.own || forms.items.includes('menu'))
    actions.push(measure.menu.trigger);
  return { start, views, actions: sum(actions, measure.gaps.cluster) };
}

/** Each row's width: one row, or the lead's and the actions' when stacked. */
function rowWidths(measure: ActionBarMeasure, forms: ActionBarForms): number[] {
  const { start, views, actions } = partWidths(measure, forms);
  const join = (left: number[], right: number) =>
    left.length === 0
      ? right
      : sum(left, measure.gaps.start) +
        (right > 0 ? measure.gaps.between + right : 0);
  const present = (...widths: (number | undefined)[]) =>
    widths.filter((width): width is number => width !== undefined);
  if (forms.rows === 1) return [join(present(start, views), actions)];
  if (forms.viewsRow === 1)
    return [sum(present(start, views), measure.gaps.start), actions];
  return [sum(present(start), 0), join(present(views), actions)];
}

/**
 * Decides how a row of actions shrinks (DESIGN.md › Button › When a row runs
 * out of room). Steps, in order, until the row fits: the status text moves
 * into the Main's tooltip (only when there is a Main); the views become one picker;
 * items drop their labels, lowest priority first (equal ones in row order);
 * icon-only items move into the ⋯, the same order, `firstIntoMenu` ones
 * straight from their label; the title truncates. The Main and the ⋯ never
 * change. Past that a row with a lead stacks (step 6): the lead on row 1,
 * the actions on row 2, the views on row 1 when they fit there at the
 * start's floor, else first on row 2. Where that would need a third row,
 * the lead collapses instead (step 7): the crumbs become one ‹ and the
 * picker its icon. Once stacked, the items take steps 3 and 4 again from
 * their labels, on row 2 alone; the status stays in the tooltip and the views
 * keep their place and form. A row still too wide after that `overflows`;
 * it never takes a third row.
 *
 * @param available The row's own width.
 * @param measure The natural width of every part, in each of its forms.
 * @returns The form of each part.
 */
function fitActionBar(
  available: number,
  measure: ActionBarMeasure,
): ActionBarForms {
  const forms: ActionBarForms = {
    step: 0,
    status: measure.status === undefined ? null : 'text',
    views: measure.views ? 'tabs' : null,
    items: measure.items.map(() => 'label'),
    title: 'full',
    rows: 1,
    viewsRow: 1,
    crumbs: measure.start?.back !== undefined ? 'trail' : null,
    overflows: false,
  };
  const fits = () =>
    rowWidths(measure, forms).every((width) => width <= available);
  if (fits()) return forms;
  if (forms.status && measure.main !== undefined) {
    forms.status = 'tip';
    forms.step = 1;
    if (fits()) return forms;
  }
  if (forms.views) {
    forms.views = 'picker';
    forms.step = 2;
    if (fits()) return forms;
  }
  const order = measure.items
    .map((item, index) => ({ ...item, index }))
    .sort((a, b) => a.priority - b.priority || a.index - b.index);
  // Steps 3 and 4 from the items' labels, until the row fits. Stacked
  // (`again`), only row 2 changes, and the step stays 6 or 7.
  const shrinkItems = (again: boolean) => {
    forms.items = measure.items.map(() => 'label');
    if (again && fits()) return true;
    for (const item of order) {
      if (item.firstIntoMenu) continue;
      forms.items[item.index] = 'icon';
      if (!again) forms.step = 3;
      if (fits()) return true;
    }
    for (const item of order) {
      if (!item.movable) continue;
      forms.items[item.index] = 'menu';
      if (!again) forms.step = 4;
      if (fits()) return true;
    }
    return false;
  };
  if (shrinkItems(false)) return forms;
  if (measure.start) {
    forms.title = 'truncated';
    forms.step = 5;
    if (fits()) return forms;
  }
  // The views on row 1 if they fit there, else first on row 2; then row 2
  // takes the items' steps again with the room it has. The forms step 4
  // left fit, so this ends at them at the latest.
  const placeViews = () => {
    forms.viewsRow = 1;
    if (!fits()) {
      if (!measure.views) return false;
      forms.viewsRow = 2;
      if (!fits()) return false;
    }
    shrinkItems(true);
    return true;
  };
  if (measure.start || measure.views) {
    forms.rows = 2;
    forms.step = 6;
    if (placeViews()) return forms;
    const back = forms.crumbs === 'trail';
    const icon = measure.views?.icon !== undefined;
    if (back || icon) {
      if (back) forms.crumbs = 'back';
      if (icon) forms.views = 'icon';
      forms.step = 7;
      if (placeViews()) return forms;
      // A long Main can still push the icon picker onto a row of its own.
      // Give it one icon frame inside the action group. The title can now
      // shrink below its usual floor without separating the actions.
      if (forms.views === 'icon' && rowWidths(measure, forms)[1] > available)
        forms.views = 'compact';
    }
  }
  forms.overflows = true;
  return forms;
}

// True inside the copy that measures the start at its narrowest.
const TightTitleContext = React.createContext(false);

/**
 * The part of an ActionBar's `start` that truncates (an object's name): up
 * to 32ch, and down to 12ch before the row stacks. A start without one
 * never truncates.
 */
function ActionBarTitle({
  children,
  className,
}: {
  children: string;
  className?: string;
}) {
  const tight = React.useContext(TightTitleContext);
  return (
    <span
      data-slot="action-bar-title"
      title={children}
      className={cn(
        // Foreground even inside a muted crumb list: it is the current crumb.
        'text-foreground min-w-0 truncate',
        tight ? 'max-w-[12ch]' : 'max-w-[32ch]',
        className,
      )}
    >
      {children}
    </span>
  );
}

const isMain = (item: BarItem): item is MainItem => item.look === 'main';
const isRender = (item: BarItem): item is RenderItem => 'render' in item;

type ActionBarProps = {
  /** Keep composer tools at the start with a tighter gap on phones. */
  composer?: boolean;
  /** `chrome` (a page toolbar or header) or `row` (a card's, a panel header's). */
  place: 'chrome' | 'row';
  /** The parent crumbs, as data, before `start`: one ‹ at step 7. */
  crumbs?: BarCrumb[];
  /** The title (the current crumb); an `ActionBarTitle` in it truncates. */
  start?: React.ReactNode;
  /** Tabs or a segmented group, as data: one picker when they don't fit. */
  views?: BarViews;
  /** A state of the work ("Unsaved changes"): the Main's tooltip when tight. */
  status?: string;
  /** At most one Main; it is drawn after the others, whatever the order. */
  items: BarItem[];
  /** The object's ⋯, always last. Items that don't fit go in above these. */
  menu?: MenuOption[];
  /** The ⋯'s name (or the » overflow's, when there is no `menu`). */
  menuLabel: string;
  className?: string;
};

/**
 * A row of actions that shrinks instead of wrapping (DESIGN.md › Button ›
 * ActionBar): the crumbs and title, the views, a status, the actions with
 * the Main after them, and the ⋯; past its last step the actions move under
 * the lead, never to a third row. It reads its own width with a ResizeObserver
 * and the natural width of every part, in each form, from a hidden `inert`
 * copy; `fitActionBar` picks the forms in a layout effect, so nothing
 * flickers. Where nothing has a width (a test DOM, a hidden row) it draws
 * every part in full.
 */
function ActionBar({
  composer,
  place,
  crumbs = [],
  start,
  views,
  status,
  items,
  menu = [],
  menuLabel,
  className,
}: ActionBarProps) {
  if (import.meta.env.DEV && items.filter(isMain).length > 1)
    throw new Error(
      'ActionBar takes at most one Main (DESIGN.md › Button › Which look).',
    );

  const rowRef = React.useRef<HTMLDivElement>(null);
  const layerRef = React.useRef<HTMLDivElement>(null);
  const statusId = React.useId();
  const [measuring, setMeasuring] = React.useState(false);
  const [decided, setDecided] = React.useState<ActionBarForms | null>(null);
  // The start's floor: with the crumbs as a trail, and as ‹.
  const [startMin, setStartMin] = React.useState<{
    trail: number;
    back: number;
  }>();

  const main = items.find(isMain);
  const others = items.filter(
    (item): item is ActionItem | RenderItem => !isMain(item),
  );
  const hasStatus = Boolean(status);
  const hasViews = Boolean(views && views.options.length > 0);
  const hasCrumbs = crumbs.length > 0;
  const hasStart = Boolean(start) || hasCrumbs;
  const viewsIcon = Boolean(views && currentView(views)?.icon);

  // The row's width, from the ResizeObserver (read once before it reports),
  // and what the last decision was made from: a render that changes
  // neither (a builder canvas drag) reads no layout.
  const availableRef = React.useRef<number | undefined>(undefined);
  const decidedFrom = React.useRef('');

  const measure = () => {
    const row = rowRef.current;
    if (!row) return;
    availableRef.current ??= row.clientWidth;
    const available = availableRef.current;
    // No width: not laid out yet, hidden, or a DOM without layout.
    if (available <= 0) return;
    if (!measuring) {
      setMeasuring(true);
      return;
    }
    const layer = layerRef.current;
    if (!layer) return;
    const inputs = [
      available,
      // The row's own gap comes from it, and is read only past this check.
      className,
      menu.length > 0,
      others.map((item) =>
        isRender(item) ? item.priority : [item.priority, item.firstInto],
      ),
      layer.innerHTML,
    ];
    const from = JSON.stringify(inputs);
    if (from === decidedFrom.current) return;
    decidedFrom.current = from;
    const width = (key: string) => {
      const element = layer.querySelector(`[data-measure="${key}"]`);
      return element ? Math.ceil(element.getBoundingClientRect().width) : 0;
    };
    const gap = (selector: string) => {
      const element = row.querySelector(selector) ?? row;
      return parseFloat(getComputedStyle(element).columnGap) || 0;
    };
    const next = fitActionBar(available, {
      start: hasStart
        ? {
            full: width('start'),
            min: width('start-min'),
            back: hasCrumbs ? width('start-back') : undefined,
          }
        : undefined,
      views: hasViews
        ? {
            tabs: width('views-tabs'),
            picker: width('views-picker'),
            icon: viewsIcon ? width('views-icon') : undefined,
          }
        : undefined,
      status: hasStatus ? width('status') : undefined,
      main: main ? width('main') : undefined,
      items: others.map((item, index) => ({
        label: width(`item-${index}-label`),
        icon: width(`item-${index}-icon`),
        priority: item.priority ?? 0,
        movable: !isRender(item),
        firstIntoMenu: !isRender(item) && item.firstInto === 'menu',
      })),
      menu: { trigger: width('menu'), own: menu.length > 0 },
      gaps: {
        cluster: gap('[data-slot="action-bar-items"]'),
        start: gap('[data-slot="action-bar-lead"]'),
        between: parseFloat(getComputedStyle(row).columnGap) || 0,
      },
    });
    setDecided((prev) =>
      prev && JSON.stringify(prev) === JSON.stringify(next) ? prev : next,
    );
    setStartMin(
      hasStart
        ? { trail: width('start-min'), back: width('start-back') }
        : undefined,
    );
  };
  const measureRef = React.useRef(measure);
  measureRef.current = measure;

  // Every render: labels, items and the language all change the widths;
  // `measure` returns early when the copies and the width are as they were.
  React.useLayoutEffect(() => measureRef.current());

  React.useEffect(() => {
    const row = rowRef.current;
    const observer =
      row && typeof ResizeObserver !== 'undefined'
        ? new ResizeObserver((entries) => {
            availableRef.current =
              entries?.[0]?.contentRect.width ?? row.clientWidth;
            measureRef.current();
          })
        : null;
    if (row) observer?.observe(row);
    // A web font that lands late changes every label's width, not the copies.
    const remeasure = () => {
      decidedFrom.current = '';
      measureRef.current();
    };
    const fonts = typeof document !== 'undefined' ? document.fonts : undefined;
    fonts?.ready.then(remeasure).catch(() => {});
    fonts?.addEventListener?.('loadingdone', remeasure);
    return () => {
      observer?.disconnect();
      fonts?.removeEventListener?.('loadingdone', remeasure);
    };
  }, []);

  const forms: ActionBarForms = decided ?? {
    step: 0,
    status: hasStatus ? 'text' : null,
    views: hasViews ? 'tabs' : null,
    items: others.map(() => 'label'),
    title: 'full',
    rows: 1,
    viewsRow: 1,
    crumbs: hasCrumbs ? 'trail' : null,
    overflows: false,
  };
  const formOf = (index: number): ItemForm => forms.items[index] ?? 'label';
  const tipped = forms.status === 'tip' && Boolean(main);

  const moved: MenuOption[] = others.flatMap((item, index) =>
    !isRender(item) && formOf(index) === 'menu'
      ? [
          {
            label: item.label,
            icon: item.icon,
            onClick: () => item.onClick?.(),
            variant: item.tint,
            disabled: item.disabled || item.loading,
          },
        ]
      : [],
  );
  const menuSize = place === 'chrome' ? 'toolbar' : 'panel';

  const renderItem = (
    item: ActionItem | RenderItem,
    form: 'label' | 'icon',
    measuring = false,
  ): React.ReactElement => {
    if (isRender(item)) return item.render(form, { measuring });
    const variant = actionVariant(item);
    if (form === 'icon')
      return (
        <IconButton
          place={place}
          // Quiet loses its words only by design; a collapsed Secondary keeps its frame.
          variant={variant === 'ghost' ? 'ghost-muted' : variant}
          label={item.label}
          icon={item.icon}
          side={place === 'chrome' ? 'bottom' : undefined}
          onClick={item.onClick}
          loading={item.loading}
          disabled={item.disabled}
        />
      );
    return (
      <Button
        type="button"
        place={place}
        variant={variant}
        onClick={item.onClick}
        loading={item.loading}
        disabled={item.disabled}
      >
        <item.icon aria-hidden="true" />
        {item.label}
      </Button>
    );
  };

  const renderMain = (item: MainItem, tip: boolean) => (
    <BarMain
      item={item}
      tip={tip}
      place={place}
      status={status}
      statusId={statusId}
    />
  );

  const statusText = (
    <span
      data-slot="action-bar-status"
      className="text-muted-foreground mr-2 text-sm whitespace-nowrap"
    >
      {status}
    </span>
  );

  const renderViews = (form: ViewForm) =>
    views ? <BarViewsPart views={views} form={form} place={place} /> : null;

  const renderStart = (crumbForm: 'trail' | 'back') => (
    <>
      {hasCrumbs ? (
        <BarCrumbs crumbs={crumbs} form={crumbForm} place={place} />
      ) : null}
      {start}
    </>
  );

  const measureMenu = (
    <ActionMenu options={[]} triggerLabel="" size={menuSize} />
  );

  const stacked = forms.rows === 2;
  const viewsForm = forms.views ?? 'tabs';
  const viewsBelow = stacked && forms.viewsRow === 2;
  // The floor: the start with its title at 12ch. A row with nothing left to
  // take drops it, so the title truncates further instead of clipping.
  const floor =
    startMin && !forms.overflows
      ? forms.crumbs === 'back'
        ? startMin.back
        : startMin.trail
      : undefined;

  return (
    <div
      ref={rowRef}
      data-slot="action-bar"
      data-place={place}
      data-step={forms.step}
      className={cn(
        'relative flex w-full min-w-0 items-center gap-4',
        // Steps 6 and 7: the lead takes row 1, the actions wrap under it.
        stacked && 'flex-wrap gap-y-3',
        className,
      )}
    >
      {hasStart || hasViews ? (
        <div
          data-slot="action-bar-lead"
          // Never clipped: a focused crumb or name must not scroll it.
          className={cn(
            'flex min-w-0 items-center gap-6',
            stacked && 'basis-full',
          )}
        >
          {hasStart ? (
            <div
              data-slot="action-bar-start"
              data-title={forms.title}
              className="flex min-w-(--start-min,0) items-center gap-2"
              style={
                floor
                  ? ({ '--start-min': `${floor}px` } as React.CSSProperties)
                  : undefined
              }
            >
              {renderStart(forms.crumbs === 'back' ? 'back' : 'trail')}
            </div>
          ) : null}
          {hasViews && !viewsBelow ? (
            <div className="flex shrink-0 items-center">
              {renderViews(viewsForm)}
            </div>
          ) : null}
        </div>
      ) : null}
      {hasViews && viewsBelow && viewsForm !== 'compact' ? (
        // Row 2's start, before the actions.
        <div
          data-slot="action-bar-views"
          className="flex shrink-0 items-center"
        >
          {renderViews(viewsForm)}
        </div>
      ) : null}
      <div
        data-slot="action-bar-items"
        className={cn(
          'flex shrink-0 items-center',
          composer ? 'gap-1 sm:gap-2' : 'ml-auto gap-2',
          // Nothing left to take: the actions wrap rather than overflow.
          forms.overflows && 'min-w-0 shrink flex-wrap justify-end',
          viewsForm === 'compact' && 'w-full',
        )}
      >
        {viewsForm === 'compact' && (
          <div data-slot="action-bar-views" className="mr-auto">
            {renderViews(viewsForm)}
          </div>
        )}
        {hasStatus && forms.status === 'text' ? statusText : null}
        {others.map((item, index) =>
          formOf(index) === 'menu' ? null : (
            <React.Fragment key={isRender(item) ? index : item.label}>
              {renderItem(item, formOf(index) === 'icon' ? 'icon' : 'label')}
            </React.Fragment>
          ),
        )}
        {main ? renderMain(main, tipped) : null}
        {tipped ? (
          <span id={statusId} hidden>
            {status}
          </span>
        ) : null}
        {menu.length > 0 || moved.length > 0 ? (
          <ActionMenu
            options={menu}
            overflow={moved}
            triggerLabel={menuLabel}
            size={menuSize}
            icon={menu.length > 0 ? undefined : ChevronsRight}
          />
        ) : null}
      </div>
      {measuring ? (
        // Every part in each of its forms, at its natural width.
        <div
          ref={layerRef}
          data-slot="action-bar-measure"
          aria-hidden="true"
          inert
          className="pointer-events-none invisible absolute top-0 left-0 h-0 overflow-hidden"
        >
          {hasStart ? (
            <>
              <Measure name="start" className="gap-2">
                {renderStart('trail')}
              </Measure>
              <TightTitleContext.Provider value>
                <Measure name="start-min" className="gap-2">
                  {renderStart('trail')}
                </Measure>
                {hasCrumbs ? (
                  <Measure name="start-back" className="gap-2">
                    {renderStart('back')}
                  </Measure>
                ) : null}
              </TightTitleContext.Provider>
            </>
          ) : null}
          {hasViews ? (
            <>
              <Measure name="views-tabs">{renderViews('tabs')}</Measure>
              <Measure name="views-picker">{renderViews('picker')}</Measure>
              {viewsIcon ? (
                <Measure name="views-icon">{renderViews('icon')}</Measure>
              ) : null}
            </>
          ) : null}
          {hasStatus ? <Measure name="status">{statusText}</Measure> : null}
          {main ? (
            <Measure name="main">{renderMain(main, false)}</Measure>
          ) : null}
          {others.map((item, index) => (
            <React.Fragment key={index}>
              <Measure name={`item-${index}-label`}>
                {renderItem(item, 'label', true)}
              </Measure>
              <Measure name={`item-${index}-icon`}>
                {renderItem(item, 'icon', true)}
              </Measure>
            </React.Fragment>
          ))}
          <Measure name="menu">{measureMenu}</Measure>
        </div>
      ) : null}
    </div>
  );
}

function Measure({
  name,
  className,
  children,
}: {
  name: string;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <div
      data-measure={name}
      className={cn('flex w-max items-center', className)}
    >
      {children}
    </div>
  );
}

/**
 * The Main inside a wrapper that never unmounts, so a state change keeps
 * keyboard focus. A disabled button gets no pointer events and no focus:
 * carrying the status and disabled or loading, the wrapper takes the tab
 * stop and the status tooltip and description; without it, it takes only
 * focus the button had. Ready again, focus goes back to the button.
 */
function BarMain({
  item,
  tip,
  place,
  status,
  statusId,
}: {
  item: MainItem;
  /** Step 1 put the status words in its tooltip. */
  tip: boolean;
  place: 'chrome' | 'row';
  status?: string;
  statusId: string;
}) {
  const wrapperRef = React.useRef<HTMLSpanElement>(null);
  const buttonRef = React.useRef<HTMLButtonElement>(null);
  // The wrapper holds focus: it stays a stop without the status (a wider row).
  const [held, setHeld] = React.useState(false);
  const busy = Boolean(item.disabled || item.loading);
  const stop = busy && (tip || held);
  // Open, Radix describes the trigger by the tooltip itself. Without the
  // status there is no tooltip: open, it would point at a missing one.
  const [opened, setOpen] = React.useState(false);
  const open = tip && opened;
  // Radix reports no close of a tooltip it is told is closed: a blur while
  // the status is away would leave it to reopen when the status returns.
  if (!tip && opened) setOpen(false);

  // Only focus that was already on the Main moves, between its two parts.
  React.useLayoutEffect(() => {
    if (!wrapperRef.current?.contains(document.activeElement)) return;
    (busy ? wrapperRef : buttonRef).current?.focus();
  }, [busy, stop]);

  return (
    <Tooltip open={open} onOpenChange={setOpen}>
      <TooltipTrigger asChild>
        <span
          ref={wrapperRef}
          // -1, not none: Chromium blurs a focused element the moment it
          // stops being focusable, before focus can go back to the button.
          tabIndex={stop ? 0 : -1}
          aria-describedby={stop && tip && !open ? statusId : undefined}
          onFocus={(event) => setHeld(event.target === event.currentTarget)}
          onBlur={() => setHeld(false)}
          className={cn('flex flex-col rounded-full outline-none', focusRing)}
        >
          <Button
            ref={buttonRef}
            type="button"
            place={place}
            onClick={item.onClick}
            loading={item.loading}
            disabled={item.disabled}
            aria-describedby={tip ? statusId : undefined}
          >
            {item.label}
          </Button>
        </span>
      </TooltipTrigger>
      {/* The status moved onto the Main: its words go to the tooltip. */}
      {tip ? (
        <TooltipContent side={place === 'chrome' ? 'bottom' : undefined}>
          {status}
        </TooltipContent>
      ) : null}
    </Tooltip>
  );
}

/** The option `value` picks, or the first. */
const currentView = (views: BarViews): BarViewOption | undefined =>
  views.options.find((option) => option.value === views.value) ??
  views.options[0];

/**
 * The parent crumbs as a trail, each one's link and a separator, or (step 7)
 * the last of them as one ‹: a ghost pill named by that crumb, going where
 * it goes.
 */
function BarCrumbs({
  crumbs,
  form,
  place,
}: {
  crumbs: BarCrumb[];
  form: 'trail' | 'back';
  place: 'chrome' | 'row';
}) {
  if (form === 'back') {
    const parent = crumbs[crumbs.length - 1];
    return (
      <IconButton
        place={place}
        variant="ghost"
        label={parent.label}
        side={place === 'chrome' ? 'bottom' : undefined}
        asChild={parent.to !== undefined}
        onClick={parent.to === undefined ? parent.onClick : undefined}
        className="shrink-0"
      >
        {parent.to !== undefined ? (
          // A link takes no button type.
          <Link to={parent.to} onClick={parent.onClick} type={undefined}>
            <ChevronLeft aria-hidden="true" />
          </Link>
        ) : (
          <ChevronLeft aria-hidden="true" />
        )}
      </IconButton>
    );
  }
  return (
    <Breadcrumb className="shrink-0">
      <BreadcrumbList>
        {crumbs.map((crumb) => (
          <React.Fragment key={`${crumb.label}-${crumb.to ?? ''}`}>
            <BreadcrumbItem>
              <BreadcrumbLink asChild>
                {crumb.to !== undefined ? (
                  <Link to={crumb.to} onClick={crumb.onClick}>
                    {crumb.label}
                  </Link>
                ) : (
                  <button type="button" onClick={crumb.onClick}>
                    {crumb.label}
                  </button>
                )}
              </BreadcrumbLink>
            </BreadcrumbItem>
            <BreadcrumbSeparator />
          </React.Fragment>
        ))}
      </BreadcrumbList>
    </Breadcrumb>
  );
}

/**
 * The views as route tabs or a segmented group, or as one picker: its
 * current value, or (step 7) its icon, named by the value.
 */
function BarViewsPart({
  views,
  form,
  place,
}: {
  views: BarViews;
  form: ViewForm;
  place: 'chrome' | 'row';
}) {
  // Closing the menu hands focus back to the icon picker, which would reopen
  // its tooltip; that one focus doesn't show it (as ActionMenu's).
  const [tipOpen, setTipOpen] = React.useState(false);
  const skipTip = React.useRef(false);
  const routes = views.options.every((option) => option.to !== undefined);
  const current = currentView(views);
  const compact = form === 'compact';
  const iconOnly = (form === 'icon' || compact) && Boolean(current?.icon);

  if (form === 'tabs' && routes)
    return (
      <nav aria-label={views.label} className="flex items-center">
        {views.options.map((option) => (
          <NavTab key={option.value} current={option === current}>
            {option === current ? (
              <span>{option.label}</span>
            ) : (
              <Link to={option.to!} onClick={views.onNavigate}>
                {option.label}
              </Link>
            )}
          </NavTab>
        ))}
      </nav>
    );

  if (form === 'tabs')
    return (
      <ToggleGroup
        type="single"
        size={place === 'chrome' ? 'sm' : 'xs'}
        aria-label={views.label}
        value={current?.value}
        // A single group sends "" when the on item is clicked again.
        onValueChange={(value) => value && views.onValueChange?.(value)}
      >
        {views.options.map((option) => (
          <ToggleGroupItem key={option.value} value={option.value}>
            {option.label}
          </ToggleGroupItem>
        ))}
      </ToggleGroup>
    );

  const trigger = (
    <Button
      type="button"
      variant="combobox"
      place={place}
      aria-label={iconOnly ? current?.label : undefined}
      iconOnly={compact}
      className={cn('group shrink-0', compact && 'gap-0.5')}
    >
      {current?.icon ? (
        <current.icon
          aria-hidden="true"
          className={cn('text-muted-foreground', compact && 'size-3.5')}
        />
      ) : null}
      {iconOnly ? null : <span>{current?.label}</span>}
      <ChevronDown
        aria-hidden="true"
        className={cn(
          'opacity-50 transition-transform duration-200 group-data-[state=open]:rotate-180',
          compact && 'size-3',
        )}
      />
    </Button>
  );

  const Wrapper = routes ? 'nav' : 'div';
  return (
    <Wrapper
      aria-label={views.label}
      role={routes ? undefined : 'group'}
      className="flex items-center"
    >
      <DropdownMenu
        onOpenChange={(next) => {
          if (next) setTipOpen(false);
          else skipTip.current = iconOnly;
        }}
      >
        {iconOnly ? (
          <Tooltip
            open={tipOpen}
            onOpenChange={(next) => {
              if (next && skipTip.current) {
                skipTip.current = false;
                return;
              }
              setTipOpen(next);
            }}
          >
            {/* Menu trigger outermost, so the button keeps its data-slot. */}
            <DropdownMenuTrigger asChild>
              <TooltipTrigger asChild>{trigger}</TooltipTrigger>
            </DropdownMenuTrigger>
            <TooltipContent side={place === 'chrome' ? 'bottom' : undefined}>
              {current?.label}
            </TooltipContent>
          </Tooltip>
        ) : (
          <DropdownMenuTrigger asChild>{trigger}</DropdownMenuTrigger>
        )}
        <DropdownMenuContent align="start" className="min-w-48">
          {views.options.map((option, index) => {
            const heading =
              option.group &&
              option.group !== views.options[index - 1]?.group ? (
                <DropdownMenuLabel>
                  <span className="text-muted-foreground text-xs">
                    {option.group}
                  </span>
                </DropdownMenuLabel>
              ) : null;
            const content = (
              <>
                {option.icon ? <option.icon aria-hidden="true" /> : null}
                <span>{option.label}</span>
                {option === current ? (
                  <Check aria-hidden="true" className="ml-auto" />
                ) : null}
              </>
            );
            return (
              <React.Fragment key={option.value}>
                {heading}
                {option.to !== undefined && option !== current ? (
                  <DropdownMenuItem asChild>
                    <Link to={option.to} onClick={views.onNavigate}>
                      {content}
                    </Link>
                  </DropdownMenuItem>
                ) : (
                  <DropdownMenuItem
                    aria-current={
                      routes && option === current ? 'page' : undefined
                    }
                    onSelect={() =>
                      option !== current && views.onValueChange?.(option.value)
                    }
                  >
                    {content}
                  </DropdownMenuItem>
                )}
              </React.Fragment>
            );
          })}
        </DropdownMenuContent>
      </DropdownMenu>
    </Wrapper>
  );
}

export { ActionBar, ActionBarTitle, fitActionBar };
export type {
  ActionBarForms,
  ActionBarMeasure,
  ActionBarProps,
  BarCrumb,
  BarItem,
  BarViewOption,
  BarViews,
};
