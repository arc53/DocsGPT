import * as React from 'react';
import { Slot } from 'radix-ui';
import { cva, type VariantProps } from 'class-variance-authority';

import { Spinner } from '@/components/ui/spinner';
import { cn, destructiveRing, focusRing, invalidState } from '@/lib/utils';

// The option lists, hoisted so the /design gallery can derive its matrices
// from the same keys cva uses (buttonVariantNames, buttonSizeNames).
const buttonVariantOptions = {
  // Size comes before variant so a variant's own weight (combobox's
  // font-normal) wins over the size's font-medium. Type lives on the
  // size, not the base, so size="text" can inherit it. Every other size
  // sets font-sans, so a button never inherits font-mono.
  size: {
    xs: "h-7 gap-1 px-2 text-xs font-sans font-medium has-[>svg,>[data-slot=button-label]>svg]:px-1.5 [&_svg:not([class*='size-'])]:size-3.5",
    sm: 'h-8 gap-1.5 px-3 text-sm font-sans font-medium has-[>svg,>[data-slot=button-label]>svg]:px-2.5',
    default:
      'h-9 px-4 py-2 text-sm font-sans font-medium has-[>svg,>[data-slot=button-label]>svg]:px-3',
    lg: 'h-10 px-6 text-sm font-sans font-medium has-[>svg,>[data-slot=button-label]>svg]:px-4',
    // The form-row height (38px), shared with Input default/field and
    // SelectTrigger field, for pickers and buttons that sit among fields.
    field:
      'h-9.5 px-4 text-sm font-sans font-medium has-[>svg,>[data-slot=button-label]>svg]:px-3',
    'icon-xs': 'size-7 text-sm font-sans font-medium',
    'icon-sm': 'size-8 text-sm font-sans font-medium',
    icon: "size-9 text-sm font-sans font-medium [&_svg:not([class*='size-'])]:size-5",
    // A framed icon button among 38px fields or chrome pills (place sets it).
    'icon-field': 'size-9.5 text-sm font-sans font-medium',
    // A standalone link (Show all, a picker footer): no height or
    // padding, but 14px medium, so it still reads as a control.
    // Both link sizes draw an unsized icon at 12px: a trailing link icon
    // (ArrowRight, ExternalLink) is 12px. A leading icon sets its own size-4.
    inline:
      "h-auto p-0 text-sm font-sans font-medium [&_svg:not([class*='size-'])]:size-3",
    // A link in running text: no height or padding and no type of its
    // own, so it takes the sentence's size, weight and line-height and
    // wraps with the text. The variant's colour stays (the link token for link).
    // A bare label is inline text, so a long one breaks across lines with
    // the sentence instead of jumping down as one box; with an icon it
    // stays the inline-flex row, which keeps the icon's gap.
    text: "h-auto p-0 not-has-[>svg]:inline not-has-[>svg]:whitespace-normal [&_svg:not([class*='size-'])]:size-3",
  },
  variant: {
    default: 'bg-primary text-primary-foreground hover:bg-primary/90',
    secondary: 'bg-secondary text-secondary-foreground hover:bg-secondary/80',
    outline:
      'border bg-background shadow-xs hover:bg-accent hover:text-accent-foreground dark:bg-input/30 dark:hover:bg-input/50',
    'outline-primary':
      'border border-primary text-primary bg-transparent hover:bg-primary hover:text-primary-foreground',
    ghost: 'hover:bg-accent hover:text-accent-foreground',
    'ghost-muted':
      'text-muted-foreground hover:bg-accent hover:text-foreground',
    // Actions that lose something: red at rest with a label (grey until
    // hover is never red on touch); an icon size mutes it until hover
    // (the compound variant below). Text in the text-safe red, hovering
    // with a red tint like a destructive menu item (light /15 is under AA).
    'ghost-destructive':
      'text-destructive-text hover:bg-destructive/5 hover:text-destructive-text dark:hover:bg-destructive/15',
    // The same two on a row that is already bg-accent or
    // bg-sidebar-accent (a highlighted Command item, a hovered card or
    // sidebar row), where an accent hover would be invisible.
    'ghost-on-accent':
      'text-muted-foreground hover:bg-foreground/15 hover:text-foreground dark:hover:bg-foreground/20',
    'ghost-destructive-on-accent':
      'text-muted-foreground hover:bg-destructive/15 hover:text-destructive dark:hover:bg-destructive/20',
    link: 'text-link underline-offset-4 hover:underline',
    destructive: `bg-destructive text-destructive-foreground hover:bg-destructive/90 ${destructiveRing} dark:bg-destructive/60`,
    'destructive-outline': `border border-destructive text-destructive-text bg-transparent hover:bg-destructive hover:text-destructive-foreground ${destructiveRing}`,
    // Popover combobox triggers: mirrors SelectTrigger so the two sit
    // side by side. Set data-placeholder while empty to mute the text.
    // Rows in the navigation sidebar (Help, Settings, section links).
    // Pair with aria-current="page" for the active row; the compound
    // variant below sets the row's own padding and radius.
    'sidebar-item':
      'text-foreground hover:bg-sidebar-accent aria-[current=page]:bg-sidebar-accent',
    // A field, so it gives way in a row like Input and SelectTrigger do
    // (the base is shrink-0), keeping a neighbour's edit button in view.
    combobox:
      'min-w-0 shrink border border-input bg-card font-normal shadow-xs hover:bg-accent data-placeholder:text-muted-foreground',
    // A section panel's disclosure header (NewAgent's Advanced,
    // Guardrails): a foreground title with a primary chevron and a primary
    // underline on hover. It draws no ring of its own; the panel around it
    // shows focus with has-[[data-variant=section-toggle]:focus-visible].
    'section-toggle':
      'text-foreground underline-offset-4 decoration-primary hover:underline focus-visible:ring-0 [&>svg]:text-primary',
  },
  shape: {
    default: 'rounded-md',
    pill: 'rounded-full',
  },
  // current: the text colour comes from the context, hover included (a
  // link in a status Alert, on a dark overlay). Unset keeps the
  // variant's colour.
  tone: {
    current: 'text-current hover:text-current',
  },
};

// What each place resolves to (DESIGN.md › Button › Which place). An
// explicit size or shape on the Button still wins; IconButton has its own
// table for icon-only buttons.
const buttonPlaces = {
  chrome: { size: 'field', shape: 'pill' },
  footer: { size: 'lg', shape: 'pill' },
  row: { size: 'sm', shape: 'pill' },
  form: { size: 'field', shape: 'default' },
} as const;

const buttonVariants = cva(
  `${focusRing} ${invalidState} inline-flex items-center justify-center gap-2 whitespace-nowrap transition disabled:pointer-events-none disabled:opacity-50 [&_svg]:pointer-events-none [&_svg:not([class*='size-'])]:size-4 shrink-0 [&_svg]:shrink-0 outline-none focus-visible:border-ring`,
  // Icon padding (has-[>svg]) also matches an svg inside the invisible label
  // wrapper that `loading` adds, so a busy icon button keeps its width.
  {
    variants: buttonVariantOptions,
    compoundVariants: [
      // Pills read as cramped at the rectangular paddings, so widen them.
      {
        shape: 'pill',
        size: 'default',
        class: 'px-5 has-[>svg,>[data-slot=button-label]>svg]:px-4',
      },
      {
        shape: 'pill',
        size: 'lg',
        class: 'px-6 has-[>svg,>[data-slot=button-label]>svg]:px-5',
      },
      // Text starts 21px in, like the Input and SelectTrigger pills beside it.
      {
        shape: 'pill',
        size: 'field',
        class: 'px-5 has-[>svg,>[data-slot=button-label]>svg]:px-4',
      },
      // An icon-only remove (a row's trash) stays muted until hover.
      {
        variant: 'ghost-destructive',
        size: ['icon-xs', 'icon-sm', 'icon', 'icon-field'],
        class: 'text-muted-foreground',
      },
      // A combobox is a field: 16px text on phones (like Input, so the row
      // reads one size), 14px from md. The small sizes stay 14px.
      {
        variant: 'combobox',
        size: ['default', 'field', 'lg'],
        class: 'text-base md:text-sm',
      },
      // Nav rows line their icons up on the left edge at every size/shape.
      {
        variant: 'sidebar-item',
        class:
          'justify-start gap-2.5 rounded-full pr-0 pl-3 font-normal has-[>svg,>[data-slot=button-label]>svg]:pr-0 has-[>svg,>[data-slot=button-label]>svg]:pl-3',
      },
    ],
    defaultVariants: {
      variant: 'default',
      size: 'default',
      shape: 'default',
    },
  },
);

type ButtonPlace = keyof typeof buttonPlaces;

function Button({
  className,
  variant = 'default',
  place,
  size: sizeProp,
  iconOnly,
  shape: shapeProp,
  tone,
  asChild = false,
  loading = false,
  disabled,
  children,
  ...props
}: React.ComponentProps<'button'> &
  VariantProps<typeof buttonVariants> & {
    asChild?: boolean;
    /**
     * Where the button sits, which sets its size and shape: `chrome` (page
     * toolbars and headers), `footer` (modal and panel footers), `row` (rows,
     * cards, panel headers), `form` (beside a field). An explicit `size` or
     * `shape` wins.
     */
    place?: ButtonPlace;
    /** A framed secondary whose label collapsed in a narrow toolbar. */
    iconOnly?: boolean;
    /**
     * Disables the button and draws a 16px spinner over its label. The label
     * stays in the layout (invisible), so the width doesn't jump. A link
     * (`size="text"` or `"inline"`) has no frame to hold that space, so its
     * label stays readable where it is and the spinner follows it.
     */
    loading?: boolean;
  }) {
  const Comp = asChild ? Slot.Root : 'button';
  const size = iconOnly
    ? place === 'row'
      ? 'icon-sm'
      : 'icon-field'
    : (sizeProp ?? (place ? buttonPlaces[place].size : 'default'));
  const shape = shapeProp ?? (place ? buttonPlaces[place].shape : 'default');
  const linkSized = size === 'text' || size === 'inline';

  return (
    <Comp
      data-slot="button"
      data-variant={variant}
      data-place={place}
      data-size={size}
      data-shape={shape}
      data-tone={tone ?? undefined}
      data-loading={loading ? '' : undefined}
      aria-busy={loading || undefined}
      disabled={disabled || loading}
      className={cn(
        buttonVariants({ variant, size, shape, tone }),
        loading && !linkSized && 'relative',
        className,
      )}
      {...props}
    >
      {loading && !asChild && linkSized ? (
        <>
          {children}
          <Spinner size="xs" />
        </>
      ) : loading && !asChild ? (
        <>
          <span data-slot="button-label" className="invisible contents">
            {children}
          </span>
          <span className="absolute inset-0 flex items-center justify-center">
            <Spinner size="xs" />
          </span>
        </>
      ) : (
        children
      )}
    </Comp>
  );
}

type ButtonVariant = keyof typeof buttonVariantOptions.variant;
type ButtonSize = keyof typeof buttonVariantOptions.size;

/** Every `variant` key, in declaration order. */
const buttonVariantNames = Object.keys(
  buttonVariantOptions.variant,
) as ButtonVariant[];

/** Every `size` key, in declaration order. */
const buttonSizeNames = Object.keys(buttonVariantOptions.size) as ButtonSize[];

/** Every `place`, in declaration order. */
const buttonPlaceNames = Object.keys(buttonPlaces) as ButtonPlace[];

export {
  Button,
  buttonPlaceNames,
  buttonSizeNames,
  buttonVariantNames,
  buttonVariants,
};
export type { ButtonPlace };

/** Field-style trigger for a custom picker that opens a sheet or popover. */
export function PickerButton(
  props: Omit<
    React.ComponentProps<typeof Button>,
    'variant' | 'size' | 'shape'
  >,
) {
  return <Button {...props} variant="combobox" />;
}
