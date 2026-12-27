import * as React from 'react';
import { Dialog as SheetPrimitive } from 'radix-ui';
import { cva } from 'class-variance-authority';
import { useTranslation } from 'react-i18next';

import { BottomTintReset } from '@/components/ui/bar-tint-reset';
import { cn, focusRing, overlayScrim } from '@/lib/utils';
import { useBottomSheet } from '@/components/ui/use-bottom-sheet';
import { useFocusReturn } from '@/components/ui/use-focus-return';

// A swipe uses the same open state as Radix's trigger, Escape and scrim.
const SheetOpenChange = React.createContext<(open: boolean) => void>(() => {});

function Sheet({
  open,
  defaultOpen = false,
  onOpenChange,
  ...props
}: React.ComponentProps<typeof SheetPrimitive.Root>) {
  const [uncontrolledOpen, setUncontrolledOpen] = React.useState(defaultOpen);
  const changeOpen = React.useCallback(
    (next: boolean) => {
      if (open === undefined) setUncontrolledOpen(next);
      onOpenChange?.(next);
    },
    [open, onOpenChange],
  );
  return (
    <SheetOpenChange value={changeOpen}>
      <SheetPrimitive.Root
        data-slot="sheet"
        open={open ?? uncontrolledOpen}
        onOpenChange={changeOpen}
        {...props}
      />
    </SheetOpenChange>
  );
}

function SheetTrigger({
  ...props
}: React.ComponentProps<typeof SheetPrimitive.Trigger>) {
  return <SheetPrimitive.Trigger data-slot="sheet-trigger" {...props} />;
}

function SheetPortal({
  ...props
}: React.ComponentProps<typeof SheetPrimitive.Portal>) {
  return <SheetPrimitive.Portal data-slot="sheet-portal" {...props} />;
}

function SheetOverlay({
  className,
  ...props
}: React.ComponentProps<typeof SheetPrimitive.Overlay>) {
  return (
    <SheetPrimitive.Overlay
      data-slot="sheet-overlay"
      className={cn(
        `data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 fixed inset-0 z-50 ${overlayScrim}`,
        className,
      )}
      {...props}
    />
  );
}

/**
 * The phone bottom-sheet shape: card fill, 18px top corners, capped by
 * `max-h-sheet` so the scrim above it stays tappable. Shared with Modal's `mobileVariant="sheet"` so every bottom
 * sheet looks the same; the caller adds its own bottom padding (`pb-safe` or
 * `pb-safe-0`).
 */
const sheetBottomShape =
  'bottom-sheet inset-x-0 bottom-0 h-auto max-h-sheet rounded-t-2xl bg-card';

/** Keep the 44px target draggable even when there's no second stop to tap. */
function SheetHandle({
  sheet,
}: {
  sheet: Omit<ReturnType<typeof useBottomSheet>, 'ref'>;
}) {
  const { t } = useTranslation();
  const className =
    'relative z-10 mx-auto -mb-5 flex h-11 w-28 shrink-0 touch-none cursor-grab justify-center rounded-lg pt-2 active:cursor-grabbing';
  const bar = <span className="bg-border h-1.5 w-12 rounded-full" />;
  return sheet.canExpand ? (
    <button
      type="button"
      data-slot="sheet-handle"
      data-sheet-drag=""
      aria-label={t(sheet.expanded ? 'sidePanel.collapse' : 'sidePanel.expand')}
      aria-expanded={sheet.expanded}
      className={cn(className, focusRing)}
      onClick={sheet.toggle}
    >
      {bar}
    </button>
  ) : (
    <div
      data-slot="sheet-handle"
      data-sheet-drag=""
      aria-hidden="true"
      className={className}
    >
      {bar}
    </div>
  );
}

const sheetContentVariants = cva(
  'bg-background fixed z-50 flex flex-col gap-4 shadow-lg outline-none',
  {
    variants: {
      side: {
        right:
          'data-[state=open]:animate-in data-[state=closed]:animate-out transition ease-in-out data-[state=closed]:duration-300 data-[state=open]:duration-500 data-[state=closed]:slide-out-to-right data-[state=open]:slide-in-from-right inset-y-0 right-0 h-full border-l',
        // A bottom sheet stacks its handle and parts flush; its content
        // brings its own padding.
        bottom: `${sheetBottomShape} pb-safe-0 gap-0`,
      },
      // A right drawer's width by role (DESIGN.md "Side panels"): default
      // (480px) for every panel; wide (800px) only for a working surface:
      // a trace, an agent preview, the source editor. Both fill the screen
      // below lg, including tablets and landscape phones.
      size: {
        default: '',
        wide: '',
      },
    },
    compoundVariants: [
      { side: 'right', size: 'default', class: 'w-full lg:max-w-120' },
      {
        side: 'right',
        size: 'wide',
        class: 'w-full lg:max-w-[800px]',
      },
    ],
    defaultVariants: { side: 'right', size: 'default' },
  },
);

function SheetContent({
  ref,
  className,
  children,
  side = 'right',
  size = 'default',
  handle = false,
  title,
  onOpenAutoFocus,
  onCloseAutoFocus,
  focusFallback,
  ...props
}: React.ComponentProps<typeof SheetPrimitive.Content> & {
  /**
   * `right`: SidePanel's drawer. `bottom`: a phone sheet. It draws no X: a
   * SidePanel's PanelHeader brings the close, and a bottom sheet closes by
   * dragging down, pressing Escape or tapping the scrim.
   */
  side?: 'right' | 'bottom';
  /** Width of a right drawer: default (480px) or wide (800px). */
  size?: 'default' | 'wide';
  /** Draw the grab bar first (bottom sheets). */
  handle?: boolean;
  // Accessible name for the dialog. Radix warns when a Dialog has no Title;
  // pass this to render a visually-hidden one when the panel has no visible
  // heading of its own (omit it if the children already render a SheetTitle).
  title?: string;
  /**
   * Where focus goes on close when nothing had it as the sheet opened (or
   * that has left the page); SidePanel passes its own `focusFallback`.
   */
  focusFallback?: () => HTMLElement | null | undefined;
}) {
  const bottom = side === 'bottom';
  const changeOpen = React.useContext(SheetOpenChange);
  const sheet = useBottomSheet({
    enabled: bottom,
    picker: true,
    onDismiss: () => changeOpen(false),
    forwardedRef: ref,
  });
  const focusReturn = useFocusReturn(
    onOpenAutoFocus,
    onCloseAutoFocus,
    focusFallback,
  );
  return (
    <SheetPortal>
      <SheetOverlay className={bottom ? 'bottom-sheet-overlay' : undefined} />
      <SheetPrimitive.Content
        ref={bottom ? sheet.ref : ref}
        data-slot="sheet-content"
        data-side={side}
        className={cn(sheetContentVariants({ side, size }), className)}
        {...props}
        {...focusReturn}
      >
        {title ? <SheetTitle className="sr-only">{title}</SheetTitle> : null}
        {bottom && <BottomTintReset />}
        {bottom && handle && <SheetHandle sheet={sheet} />}
        {bottom ? (
          // With the keyboard up, scroll the picker and its footer together.
          // The footer stays outside cmdk's keyboard handlers in both layouts.
          <div
            data-sheet-scroll={sheet.keyboardOpen ? '' : undefined}
            className={
              sheet.keyboardOpen ? 'min-h-0 overflow-y-auto' : 'contents'
            }
          >
            {children}
          </div>
        ) : (
          children
        )}
      </SheetPrimitive.Content>
    </SheetPortal>
  );
}

function SheetTitle({
  className,
  ...props
}: React.ComponentProps<typeof SheetPrimitive.Title>) {
  return (
    <SheetPrimitive.Title
      data-slot="sheet-title"
      className={cn(
        'text-foreground text-xl leading-tight font-semibold',
        className,
      )}
      {...props}
    />
  );
}

export {
  sheetBottomShape,
  Sheet,
  SheetTrigger,
  SheetContent,
  SheetHandle,
  SheetTitle,
};
