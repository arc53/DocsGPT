import * as React from 'react';
import { Tooltip as TooltipPrimitive } from 'radix-ui';

import { cn } from '@/lib/utils';

/** Hover delay before a tooltip opens: 400ms, not shadcn's 0 (DESIGN.md). */
const TOOLTIP_DELAY_MS = 400;

/** True under a TooltipProvider, so a Tooltip knows not to add its own. */
const InProviderContext = React.createContext(false);

/**
 * Mount once near the app root: tooltips under one provider share Radix's
 * skip-delay, so moving along a row of icon buttons opens each at once
 * after the first.
 */
function TooltipProvider({
  delayDuration = TOOLTIP_DELAY_MS,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Provider>) {
  return (
    <InProviderContext.Provider value>
      <TooltipPrimitive.Provider
        data-slot="tooltip-provider"
        delayDuration={delayDuration}
        {...props}
      />
    </InProviderContext.Provider>
  );
}

/**
 * Set by a Tooltip with `openOnTap`: its open state, which a tap on the
 * trigger toggles, and the id that marks the trigger.
 */
type TapState = {
  open: boolean;
  setOpen: (open: boolean) => void;
  id: string;
};
const TapContext = React.createContext<TapState | null>(null);

/** True when a pointer event landed on the trigger of this tap tooltip. */
function isOnTapTrigger(tap: TapState, target: EventTarget | null) {
  return (
    target instanceof Element &&
    target.closest('[data-tap-trigger]')?.getAttribute('data-tap-trigger') ===
      tap.id
  );
}

/**
 * Uses the app-level provider when there is one, else carries its own.
 * `openOnTap`: a tap with a touch or pen pointer toggles it, for a hint a
 * phone must reach (a status mark or tag). A tap outside, Escape or a scroll
 * closes it; mouse and keyboard behave as without it.
 */
function Tooltip({
  openOnTap = false,
  open: openProp,
  defaultOpen,
  onOpenChange,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Root> & {
  openOnTap?: boolean;
}) {
  const inProvider = React.useContext(InProviderContext);
  const id = React.useId();
  const [ownOpen, setOwnOpen] = React.useState(defaultOpen ?? false);
  const open = openProp ?? ownOpen;
  const setOpen = React.useCallback(
    (next: boolean) => {
      setOwnOpen(next);
      onOpenChange?.(next);
    },
    [onOpenChange],
  );
  const tap = React.useMemo(
    () => (openOnTap ? { open, setOpen, id } : null),
    [openOnTap, open, setOpen, id],
  );
  // A tap tooltip keeps its open state here, so the trigger can toggle it
  // past Radix, which closes on the trigger's pointerdown and click.
  const root = tap ? (
    <TapContext.Provider value={tap}>
      <TooltipPrimitive.Root
        data-slot="tooltip"
        open={open}
        onOpenChange={setOpen}
        {...props}
      />
    </TapContext.Provider>
  ) : (
    <TooltipPrimitive.Root
      data-slot="tooltip"
      open={openProp}
      defaultOpen={defaultOpen}
      onOpenChange={onOpenChange}
      {...props}
    />
  );
  return inProvider ? root : <TooltipProvider>{root}</TooltipProvider>;
}

function TooltipTrigger({
  onFocus,
  onPointerDown,
  onClick,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Trigger>) {
  const tap = React.useContext(TapContext);
  // Whether the tooltip was open when a touch or pen tap began; null when
  // no tap is under way.
  const openAtTap = React.useRef<boolean | null>(null);
  return (
    <TooltipPrimitive.Trigger
      data-slot="tooltip-trigger"
      data-tap-trigger={tap?.id}
      onFocus={(event) => {
        onFocus?.(event);
        // Focus handed back by script after a tap or click (a phone sheet
        // closing onto its opener) isn't the keyboard: Radix skips opening
        // on a default-prevented focus. The element that took focus is read,
        // not the trigger: a trigger wrapping a switch or radio never
        // matches :focus-visible itself.
        if (!(event.target as Element).matches(':focus-visible'))
          event.preventDefault();
      }}
      onPointerDown={(event) => {
        onPointerDown?.(event);
        openAtTap.current = null;
        if (!tap || event.pointerType === 'mouse') return;
        // Radix closes on pointerdown; a prevented event skips its handler,
        // and the tap toggles on click instead (a touch that turns into a
        // scroll never clicks).
        event.preventDefault();
        openAtTap.current = tap.open;
      }}
      onClick={(event) => {
        onClick?.(event);
        if (!tap || openAtTap.current === null) return;
        const next = !openAtTap.current;
        openAtTap.current = null;
        // Radix closes on click too.
        event.preventDefault();
        if (next !== tap.open) tap.setOpen(next);
      }}
      {...props}
    />
  );
}

/** A tooltip keeps this far from the screen edge (DESIGN.md). */
const TOOLTIP_EDGE_PADDING_PX = 8;

function TooltipContent({
  className,
  sideOffset = 4,
  collisionPadding = TOOLTIP_EDGE_PADDING_PX,
  onPointerDownOutside,
  children,
  ...props
}: React.ComponentProps<typeof TooltipPrimitive.Content>) {
  const tap = React.useContext(TapContext);
  return (
    <TooltipPrimitive.Portal>
      <TooltipPrimitive.Content
        data-slot="tooltip-content"
        sideOffset={sideOffset}
        collisionPadding={collisionPadding}
        onPointerDownOutside={(event) => {
          onPointerDownOutside?.(event);
          // A tap on the trigger is the trigger's to toggle, not a tap
          // outside that closes.
          if (tap && isOnTapTrigger(tap, event.detail.originalEvent.target))
            event.preventDefault();
        }}
        className={cn(
          'bg-foreground text-background animate-in fade-in-0 zoom-in-95 data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=closed]:zoom-out-95 data-[side=bottom]:slide-in-from-top-2 data-[side=left]:slide-in-from-right-2 data-[side=right]:slide-in-from-left-2 data-[side=top]:slide-in-from-bottom-2 z-200 w-fit max-w-[min(var(--container-xs),var(--radix-tooltip-content-available-width))] origin-(--radix-tooltip-content-transform-origin) rounded-md px-3 py-1.5 text-xs text-pretty wrap-anywhere',
          className,
        )}
        {...props}
      >
        {children}
        <TooltipPrimitive.Arrow className="bg-foreground fill-foreground z-200 size-2.5 translate-y-[calc(-50%_-_2px)] rotate-45 rounded-xs" />
      </TooltipPrimitive.Content>
    </TooltipPrimitive.Portal>
  );
}

export {
  Tooltip,
  TooltipTrigger,
  TooltipContent,
  TooltipProvider,
  TOOLTIP_DELAY_MS,
};
