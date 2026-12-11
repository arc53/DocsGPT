import * as React from 'react';
import {
  Check,
  ChevronDown,
  ChevronsRight,
  type LucideIcon,
} from 'lucide-react';
import { Link } from 'react-router-dom';

import { actionVariant } from '@/components/ui/actions';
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
import { cn } from '@/lib/utils';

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
  /** A popover trigger (the composer's): it drops its label, never moves. */
  render: (form: 'label' | 'icon') => React.ReactElement;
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

type ItemForm = 'label' | 'icon' | 'menu';

/** What `fitActionBar` decides: one form per part of the row. */
type ActionBarForms = {
  /** The last step taken, 0 when the row fits as it is. */
  step: 0 | 1 | 2 | 3 | 4 | 5;
  status: 'text' | 'dot' | null;
  views: 'tabs' | 'picker' | null;
  /** One per item that is not the Main, in row order. */
  items: ItemForm[];
  title: 'full' | 'truncated';
  /** Too wide even after the last step: the lead clips under the actions. */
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
  /** `min` with the title at ~12ch. */
  start?: { full: number; min: number };
  views?: { tabs: number; picker: number };
  /** The status text, with its margin. */
  status?: number;
  /** The Main, without and with the status dot. */
  main?: { plain: number; dotted: number };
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

function rowWidth(measure: ActionBarMeasure, forms: ActionBarForms): number {
  const left: number[] = [];
  if (measure.start)
    left.push(
      forms.title === 'truncated' ? measure.start.min : measure.start.full,
    );
  if (measure.views)
    left.push(
      forms.views === 'picker' ? measure.views.picker : measure.views.tabs,
    );
  const right: number[] = [];
  if (measure.status !== undefined && forms.status === 'text')
    right.push(measure.status);
  measure.items.forEach((item, index) => {
    const form = forms.items[index];
    if (form !== 'menu') right.push(form === 'icon' ? item.icon : item.label);
  });
  if (measure.main)
    right.push(
      forms.status === 'dot' ? measure.main.dotted : measure.main.plain,
    );
  if (measure.menu.own || forms.items.includes('menu'))
    right.push(measure.menu.trigger);
  const halves = left.length > 0 && right.length > 0 ? measure.gaps.between : 0;
  return (
    sum(left, measure.gaps.start) + halves + sum(right, measure.gaps.cluster)
  );
}

/**
 * Decides how a row of actions shrinks (DESIGN.md › Button › When a row runs
 * out of room). Steps, in order, until the row fits: the status text becomes
 * a dot on the Main (only when there is a Main); the views become one picker;
 * items drop their labels, lowest priority first (equal ones in row order);
 * icon-only items move into the ⋯, the same order, `firstIntoMenu` ones
 * straight from their label; the title truncates. The Main and the ⋯ never
 * change. A row still too wide after that `overflows`.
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
    overflows: false,
  };
  const fits = () => rowWidth(measure, forms) <= available;
  if (fits()) return forms;
  if (forms.status && measure.main) {
    forms.status = 'dot';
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
  for (const item of order) {
    if (item.firstIntoMenu) continue;
    forms.items[item.index] = 'icon';
    forms.step = 3;
    if (fits()) return forms;
  }
  for (const item of order) {
    if (!item.movable) continue;
    forms.items[item.index] = 'menu';
    forms.step = 4;
    if (fits()) return forms;
  }
  if (measure.start) {
    forms.title = 'truncated';
    forms.step = 5;
  }
  forms.overflows = !fits();
  return forms;
}

// True inside the copy that measures the start at its narrowest.
const TightTitleContext = React.createContext(false);

/**
 * The part of an ActionBar's `start` that truncates (an object's name): up
 * to 32ch, and down to 12ch before the row gives up. A start without one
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
  /** `chrome` (a page toolbar or header) or `row` (a card's, a panel header's). */
  place: 'chrome' | 'row';
  /** The title or crumbs; an `ActionBarTitle` in it truncates, last. */
  start?: React.ReactNode;
  /** Tabs or a segmented group, as data: one picker when they don't fit. */
  views?: BarViews;
  /** A state of the work ("Unsaved changes"): a dot on the Main when tight. */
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
 * ActionBar): the title or crumbs, the views, a status, the actions with the
 * Main after them, and the ⋯. It reads its own width with a ResizeObserver
 * and the natural width of every part, in each form, from a hidden `inert`
 * copy; `fitActionBar` picks the forms in a layout effect, so nothing
 * flickers. Where nothing has a width (a test DOM, a hidden row) it draws
 * every part in full.
 */
function ActionBar({
  place,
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
  const [startMin, setStartMin] = React.useState<number>();

  const main = items.find(isMain);
  const others = items.filter(
    (item): item is ActionItem | RenderItem => !isMain(item),
  );
  const hasStatus = Boolean(status);
  const hasViews = Boolean(views && views.options.length > 0);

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
      start: start
        ? { full: width('start'), min: width('start-min') }
        : undefined,
      views: hasViews
        ? { tabs: width('views-tabs'), picker: width('views-picker') }
        : undefined,
      status: hasStatus ? width('status') : undefined,
      main: main
        ? { plain: width('main'), dotted: width('main-dot') }
        : undefined,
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
    setStartMin(start ? width('start-min') : undefined);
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
    overflows: false,
  };
  const formOf = (index: number): ItemForm => forms.items[index] ?? 'label';
  const dotted = forms.status === 'dot' && Boolean(main);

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
  ): React.ReactElement => {
    if (isRender(item)) return item.render(form);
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

  const renderMain = (item: MainItem, dot: boolean) => (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          type="button"
          place={place}
          onClick={item.onClick}
          loading={item.loading}
          disabled={item.disabled}
          aria-describedby={dot ? statusId : undefined}
        >
          {dot ? (
            <span
              aria-hidden="true"
              data-slot="action-bar-dot"
              className="bg-primary-foreground size-2 rounded-full"
            />
          ) : null}
          {item.label}
        </Button>
      </TooltipTrigger>
      {/* The status moved onto the Main: its words go to the tooltip. */}
      {dot ? (
        <TooltipContent side={place === 'chrome' ? 'bottom' : undefined}>
          {status}
        </TooltipContent>
      ) : null}
    </Tooltip>
  );

  const statusText = (
    <span
      data-slot="action-bar-status"
      className="text-muted-foreground mr-2 text-sm whitespace-nowrap"
    >
      {status}
    </span>
  );

  const renderViews = (form: 'tabs' | 'picker') =>
    views ? <BarViewsPart views={views} form={form} place={place} /> : null;

  const measureMenu = (
    <ActionMenu options={[]} triggerLabel="" size={menuSize} />
  );

  return (
    <div
      ref={rowRef}
      data-slot="action-bar"
      data-place={place}
      data-step={forms.step}
      className={cn(
        'relative flex w-full min-w-0 items-center gap-4',
        className,
      )}
    >
      {start || hasViews ? (
        <div
          data-slot="action-bar-lead"
          // Clipped only past the last step, so the crumbs' focus rings
          // stay whole while the row fits.
          className={cn(
            'flex min-w-0 items-center gap-6',
            forms.overflows && 'overflow-hidden',
          )}
        >
          {start ? (
            <div
              data-slot="action-bar-start"
              data-title={forms.title}
              // The floor: the start with its title at 12ch.
              className="flex min-w-(--start-min,0) items-center gap-2"
              style={
                startMin
                  ? ({ '--start-min': `${startMin}px` } as React.CSSProperties)
                  : undefined
              }
            >
              {start}
            </div>
          ) : null}
          {hasViews ? (
            <div className="flex shrink-0 items-center">
              {renderViews(forms.views === 'picker' ? 'picker' : 'tabs')}
            </div>
          ) : null}
        </div>
      ) : null}
      <div
        data-slot="action-bar-items"
        className="ml-auto flex shrink-0 items-center gap-2"
      >
        {hasStatus && forms.status === 'text' ? statusText : null}
        {others.map((item, index) =>
          formOf(index) === 'menu' ? null : (
            <React.Fragment key={isRender(item) ? index : item.label}>
              {renderItem(item, formOf(index) === 'icon' ? 'icon' : 'label')}
            </React.Fragment>
          ),
        )}
        {main ? renderMain(main, dotted) : null}
        {dotted ? (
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
          {start ? (
            <>
              <Measure name="start" className="gap-2">
                {start}
              </Measure>
              <TightTitleContext.Provider value>
                <Measure name="start-min" className="gap-2">
                  {start}
                </Measure>
              </TightTitleContext.Provider>
            </>
          ) : null}
          {hasViews ? (
            <>
              <Measure name="views-tabs">{renderViews('tabs')}</Measure>
              <Measure name="views-picker">{renderViews('picker')}</Measure>
            </>
          ) : null}
          {hasStatus ? <Measure name="status">{statusText}</Measure> : null}
          {main ? (
            <>
              <Measure name="main">{renderMain(main, false)}</Measure>
              <Measure name="main-dot">{renderMain(main, true)}</Measure>
            </>
          ) : null}
          {others.map((item, index) => (
            <React.Fragment key={index}>
              <Measure name={`item-${index}-label`}>
                {renderItem(item, 'label')}
              </Measure>
              <Measure name={`item-${index}-icon`}>
                {renderItem(item, 'icon')}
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

/** The views as route tabs or a segmented group, or as one picker. */
function BarViewsPart({
  views,
  form,
  place,
}: {
  views: BarViews;
  form: 'tabs' | 'picker';
  place: 'chrome' | 'row';
}) {
  const routes = views.options.every((option) => option.to !== undefined);
  const current =
    views.options.find((option) => option.value === views.value) ??
    views.options[0];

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

  const Wrapper = routes ? 'nav' : 'div';
  return (
    <Wrapper
      aria-label={views.label}
      role={routes ? undefined : 'group'}
      className="flex items-center"
    >
      <DropdownMenu>
        <DropdownMenuTrigger asChild>
          <Button
            type="button"
            variant="combobox"
            place={place}
            className="group shrink-0"
          >
            {current?.icon ? (
              <current.icon
                aria-hidden="true"
                className="text-muted-foreground"
              />
            ) : null}
            <span>{current?.label}</span>
            <ChevronDown
              aria-hidden="true"
              className="opacity-50 transition-transform duration-200 group-data-[state=open]:rotate-180"
            />
          </Button>
        </DropdownMenuTrigger>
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
  BarItem,
  BarViewOption,
  BarViews,
};
