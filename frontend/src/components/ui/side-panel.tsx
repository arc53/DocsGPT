import * as React from 'react';
import { ArrowLeft, Maximize2, Minimize2, XIcon } from 'lucide-react';
import { Dialog as SheetPrimitive } from 'radix-ui';
import { useTranslation } from 'react-i18next';

import { IconButton } from '@/components/ui/icon-button';
import { Separator } from '@/components/ui/separator';
import { Sheet, SheetContent } from '@/components/ui/sheet';
import { useMediaQuery } from '@/hooks';
import { cn } from '@/lib/utils';

type SidePanelSize = 'default' | 'wide';
/** A docked panel's width: its `size`, half of the host, or all of it. */
type SidePanelWidth = 'compact' | 'half' | 'full';

const NEXT_WIDTH: Record<SidePanelWidth, SidePanelWidth> = {
  compact: 'half',
  half: 'full',
  full: 'compact',
};

const WIDTH_RANK: Record<SidePanelWidth, number> = {
  compact: 0,
  half: 1,
  full: 2,
};

/** The wider of a remembered width and a floor (`atLeast`). */
const widest = (
  width: SidePanelWidth,
  floor: SidePanelWidth | undefined,
): SidePanelWidth =>
  floor && WIDTH_RANK[floor] > WIDTH_RANK[width] ? floor : width;

// The panel grows its width from the host's right edge and shrinks back on
// close, so the page beside it narrows with it, like the sidebar. Never a
// transform: a panel translated off the edge overflows the host, and the
// host (overflow-hidden, still scrollable by focus) jumps sideways when the
// panel focuses a field.
const DOCKED_MS = 300;

// Per width, open and closing. Compact is the 480px default role (wide is a
// modal-only size); half is half of the host, never narrower than compact;
// full covers the `relative` host, the page keeping its scroll underneath,
// and fades, as `auto` can't animate.
const DOCKED_FULL = 'absolute inset-0 z-20 w-auto border-l-0';
const DOCKED_WIDTH: Record<SidePanelWidth, { open: string; closing: string }> =
  {
    compact: { open: 'w-120 starting:w-0', closing: 'w-0' },
    half: {
      open: 'w-1/2 min-w-120 starting:w-0 starting:min-w-0',
      closing: 'w-0 min-w-0',
    },
    full: {
      open: `${DOCKED_FULL} starting:opacity-0`,
      closing: `${DOCKED_FULL} opacity-0`,
    },
  };

const prefersReducedMotion = () =>
  typeof window.matchMedia === 'function' &&
  window.matchMedia('(prefers-reduced-motion: reduce)').matches;

const storageKey = (surface: string) => `docsgpt-side-panel:${surface}`;

function readWidth(surface?: string): SidePanelWidth {
  if (!surface) return 'compact';
  try {
    const value = localStorage.getItem(storageKey(surface));
    return value === 'half' || value === 'full' ? value : 'compact';
  } catch {
    return 'compact';
  }
}

function writeWidth(surface: string, width: SidePanelWidth) {
  try {
    localStorage.setItem(storageKey(surface), width);
  } catch {
    // A blocked store only loses the remembered width.
  }
}

type SidePanelContextValue = {
  /** Inside a Radix Dialog (modal, or docked on a phone). */
  inDialog: boolean;
  close: () => void;
  titleId: string;
  expand: {
    width: SidePanelWidth;
    next: () => void;
    /**
     * Steps a full-width panel back to half, leaving narrower ones alone,
     * and runs `onSettled` once it has stopped moving (straight away when
     * there is no width change): a caller that measures the page beside it
     * must do so in its final layout.
     */
    shrink: (onSettled?: () => void) => void;
    /** Drops a pending `shrink` callback, e.g. when its content changes. */
    cancelShrink: () => void;
  } | null;
};

const SidePanelContext = React.createContext<SidePanelContextValue | null>(
  null,
);

function useSidePanel() {
  const context = React.useContext(SidePanelContext);
  if (!context) {
    throw new Error('PanelHeader must be used inside a SidePanel');
  }
  return context;
}

/** The enclosing panel's context, or null where a panel does not host it. */
function useOptionalSidePanel() {
  return React.useContext(SidePanelContext);
}

type SidePanelBaseProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /**
   * Called once a closed panel has finished closing: for a page whose
   * layout beside a docked panel must change with it, not when it starts
   * to shrink.
   */
  onClosed?: () => void;
  /**
   * Docked: where focus goes on close when what opened the panel has left
   * the page, or (its phone sheet) when nothing had focus as it opened.
   * Without it focus is left where it lands.
   */
  focusFallback?: () => HTMLElement | null | undefined;
  /** Layout only. */
  className?: string;
  children: React.ReactNode;
} & Pick<
  React.ComponentProps<typeof SheetContent>,
  'onOpenAutoFocus' | 'aria-describedby'
>;

/**
 * `modal`: over the blurred scrim, for a form, one record, editing or a
 * preview. `docked`: beside the page, which stays live, for what you read or
 * tweak alongside it (an artifact, sources, a node's settings). The union
 * keeps `size` on modal panels and `expandable` on docked ones.
 */
type SidePanelProps = SidePanelBaseProps &
  (
    | {
        variant?: 'modal';
        /**
         * The width by role: default (480px) for every panel, wide (800px)
         * only for a working surface (a trace, an agent preview, the source
         * editor).
         */
        size?: SidePanelSize;
        expandable?: never;
        atLeast?: never;
      }
    | {
        variant: 'docked';
        /** Always 480px compact; Expand widens it. */
        size?: never;
        /**
         * A key naming the surface ("artifact"). Adds the header's Expand
         * button, which steps compact, half and full, and remembers the last
         * width per surface.
         */
        expandable?: string;
        /**
         * While set, an expandable panel is at least this wide, without
         * changing the width it remembers: a second level that needs room
         * (a workflow step's prompt). Expand steps on from the width shown.
         */
        atLeast?: SidePanelWidth;
      }
  );

/**
 * A side panel's sheet opening (a modal panel, a docked panel's phone sheet):
 * focus goes to the sheet itself (it draws no ring) instead of its first
 * control, and a control inside that already took focus keeps it.
 *
 * Args:
 *   event: Radix's open auto-focus event, dispatched on the sheet.
 */
function focusSheet(event: Event) {
  event.preventDefault();
  const sheet = event.target;
  if (!(sheet instanceof HTMLElement)) return;
  if (sheet.contains(document.activeElement)) return;
  sheet.focus({ preventScroll: true });
}

/**
 * The one right-side panel (DESIGN.md "Side panels"). Compose a PanelHeader,
 * one PanelBody and an optional PanelFooter inside it. A docked panel is a
 * flex item: its host is a `relative flex` row with the page as a `min-w-0
 * flex-1` sibling. On a phone both variants are a full-width right sheet.
 */
function SidePanel({
  open,
  onOpenChange,
  onClosed,
  variant = 'modal',
  size = 'default',
  expandable,
  atLeast,
  className,
  children,
  onOpenAutoFocus,
  focusFallback,
  ...contentProps
}: SidePanelProps) {
  const { isMobile } = useMediaQuery();
  const titleId = React.useId();
  // One slot can swap surfaces (sources, then an artifact): each brings back
  // its own remembered width.
  const [state, setState] = React.useState(() => ({
    surface: expandable,
    width: readWidth(expandable),
  }));
  if (state.surface !== expandable) {
    setState({ surface: expandable, width: readWidth(expandable) });
  }
  // The width shown: the remembered one, widened to `atLeast` while set.
  const width = widest(state.width, atLeast);
  const close = React.useCallback(() => onOpenChange(false), [onOpenChange]);
  const next = React.useCallback(() => {
    setState((current) => {
      const nextWidth = NEXT_WIDTH[widest(current.width, atLeast)];
      if (current.surface) writeWidth(current.surface, nextWidth);
      return { ...current, width: nextWidth };
    });
  }, [atLeast]);
  // One settle timer per shrink: calling shrink again, closing the panel or
  // swapping what it shows must not let an older callback land afterwards.
  // The token guards a timer that already fired its callback start.
  const shrinkTimer = React.useRef<number | null>(null);
  const shrinkToken = React.useRef(0);
  const cancelShrink = React.useCallback(() => {
    shrinkToken.current += 1;
    if (shrinkTimer.current === null) return;
    window.clearTimeout(shrinkTimer.current);
    shrinkTimer.current = null;
  }, []);
  const shrink = React.useCallback(
    (onSettled?: () => void) => {
      cancelShrink();
      if (width !== 'full' || !expandable) {
        onSettled?.();
        return;
      }
      writeWidth(expandable, 'half');
      setState((current) =>
        current.width === 'full' ? { ...current, width: 'half' } : current,
      );
      if (!onSettled) return;
      const token = shrinkToken.current;
      shrinkTimer.current = window.setTimeout(
        () => {
          shrinkTimer.current = null;
          if (shrinkToken.current !== token) return;
          onSettled();
        },
        prefersReducedMotion() ? 0 : DOCKED_MS,
      );
    },
    [width, expandable, cancelShrink],
  );
  // A closed panel has nothing left to measure: cancel before the shrink-out
  // finishes, and once the panel unmounts.
  React.useEffect(() => {
    if (!open) cancelShrink();
  }, [open, cancelShrink]);
  React.useEffect(() => cancelShrink, [cancelShrink]);

  // A docked panel stays mounted while it shrinks out, showing what it held
  // when it closed (callers often drop the content with the open flag).
  const [present, setPresent] = React.useState(open);
  if (open && !present) setPresent(true);
  const closing = present && !open;
  // A ref, not state: the content is a new element on most page renders,
  // and state would render the panel twice each time to remember it. Kept
  // after each open commit, so the closing render shows what was last on
  // screen.
  const lastChildren = React.useRef(children);
  React.useLayoutEffect(() => {
    if (open) lastChildren.current = children;
  });
  // Settled once it has grown in. Only while it moves does the content keep
  // the compact width; at rest it fills the panel, which a host narrower
  // than compact (or the panel's own border) would otherwise clip.
  const [settled, setSettled] = React.useState(false);
  if (!open && settled) setSettled(false);
  // The page's latest callback, without restarting the timer on each render.
  const finish = React.useEffectEvent(() => {
    if (open) {
      setSettled(true);
      return;
    }
    setPresent(false);
    onClosed?.();
  });
  React.useEffect(() => {
    if (open ? settled : !present) return;
    const timer = window.setTimeout(
      finish,
      prefersReducedMotion() ? 0 : DOCKED_MS,
    );
    return () => window.clearTimeout(timer);
  }, [open, present, settled]);

  const dialog = variant === 'modal' || isMobile;

  // A docked panel gives focus back to what opened it, as a dialog does:
  // closing (its X, Escape, a button inside) otherwise leaves focus on the
  // inert panel or <body>. Its own effects run before the page's, so the
  // opener is still focused when it opens. An opener that has left the
  // page hands over to `focusFallback`.
  const asideRef = React.useRef<HTMLElement>(null);
  const opener = React.useRef<HTMLElement | null>(null);
  React.useLayoutEffect(() => {
    if (dialog) return;
    if (open) {
      const active = document.activeElement;
      opener.current =
        active instanceof HTMLElement && active !== document.body
          ? active
          : null;
      return;
    }
    const back = opener.current;
    opener.current = null;
    const active = document.activeElement;
    const lost =
      !active ||
      active === document.body ||
      (asideRef.current?.contains(active) ?? false);
    if (!lost || !back) return;
    if (back.isConnected) back.focus();
    else focusFallback?.()?.focus();
  }, [open, dialog]);

  const context = React.useMemo<SidePanelContextValue>(
    () => ({
      inDialog: dialog,
      close,
      titleId,
      expand:
        !dialog && expandable ? { width, next, shrink, cancelShrink } : null,
    }),
    [dialog, close, titleId, expandable, width, next, shrink, cancelShrink],
  );

  if (dialog) {
    return (
      <Sheet open={open} onOpenChange={onOpenChange}>
        <SheetContent
          side="right"
          size={size}
          className={cn('gap-0 p-0', variant === 'modal' && className)}
          // Every side panel opens on the panel, not with a ring and a
          // tooltip on its first control (a header action), which also took
          // a second Escape (DESIGN.md "Focus"). The sheet itself takes focus,
          // so it doesn't stay on the page behind it.
          onOpenAutoFocus={onOpenAutoFocus ?? focusSheet}
          focusFallback={focusFallback}
          {...contentProps}
        >
          <SidePanelContext.Provider value={context}>
            {children}
          </SidePanelContext.Provider>
        </SheetContent>
      </Sheet>
    );
  }

  if (!present) return null;
  const current = expandable ? width : 'compact';
  return (
    <SidePanelContext.Provider value={context}>
      <aside
        ref={asideRef}
        data-slot="side-panel"
        data-width={current}
        data-state={closing ? 'closed' : 'open'}
        aria-labelledby={titleId}
        inert={closing}
        className={cn(
          // z-20: above the app's floating top actions (Share, account, z-10),
          // which the open panel covers.
          'bg-background border-border relative z-20 flex max-w-full shrink-0 flex-col overflow-clip border-l transition-[width,min-width,opacity] duration-300 ease-in-out motion-reduce:transition-none',
          DOCKED_WIDTH[current][closing ? 'closing' : 'open'],
          className,
        )}
      >
        {/* Pinned right and, while the panel moves, at least the compact
            width, so the content slides with the edge instead of
            reflowing. */}
        <div
          data-slot="side-panel-content"
          className={cn(
            'absolute inset-y-0 right-0 flex w-full flex-col',
            !settled && 'min-w-120',
          )}
        >
          {closing ? lastChildren.current : children}
        </div>
      </aside>
    </SidePanelContext.Provider>
  );
}

const titleClass =
  'text-foreground text-xl leading-tight font-semibold wrap-break-word';
const descriptionClass = 'text-muted-foreground text-sm';

type PanelHeaderProps = {
  title: React.ReactNode;
  /**
   * One muted line under the title (a type, a path, a count). Wrap it in a
   * span for its own typography (`font-mono text-xs` for a path).
   */
  description?: React.ReactNode;
  /** Before the title: a node tile or a connector icon. */
  leading?: React.ReactNode;
  /** Before Expand and the X: a badge, a ⋯ menu, a download. */
  actions?: React.ReactNode;
  /** Adds a Back arrow first, for a second level inside the panel. */
  onBack?: () => void;
  backLabel?: string;
  /** Under the title row, still fixed (a team's tabs). */
  children?: React.ReactNode;
};

/**
 * The fixed top of every side panel: title and description, then actions,
 * Expand and the X in the same row, and a Separator under it. It never
 * scrolls.
 */
function PanelHeader({
  title,
  description,
  leading,
  actions,
  onBack,
  backLabel,
  children,
}: PanelHeaderProps) {
  const { t } = useTranslation();
  const { inDialog, close, titleId, expand } = useSidePanel();
  const full = expand?.width === 'full';

  return (
    <>
      <div
        data-slot="panel-header"
        className="flex shrink-0 flex-col gap-4 px-6 pt-6 pb-4"
      >
        <div className="flex items-start gap-3">
          {onBack ? (
            <IconButton
              variant="ghost-muted"
              size="icon-sm"
              side="bottom"
              className="-mt-1 -ml-2"
              label={backLabel ?? t('sidePanel.back')}
              icon={ArrowLeft}
              onClick={onBack}
            />
          ) : null}
          {leading}
          <div className="flex min-w-0 flex-1 flex-col gap-1">
            {inDialog ? (
              <SheetPrimitive.Title
                data-slot="sheet-title"
                className={titleClass}
              >
                {title}
              </SheetPrimitive.Title>
            ) : (
              <h2 id={titleId} className={titleClass}>
                {title}
              </h2>
            )}
            {description ? (
              inDialog ? (
                <SheetPrimitive.Description
                  data-slot="sheet-description"
                  className={descriptionClass}
                >
                  {description}
                </SheetPrimitive.Description>
              ) : (
                <p className={descriptionClass}>{description}</p>
              )
            ) : null}
          </div>
          <div className="-mt-1 -mr-2 flex shrink-0 items-center gap-1">
            {actions}
            {expand ? (
              <IconButton
                variant="ghost-muted"
                size="icon-sm"
                side="bottom"
                label={full ? t('sidePanel.collapse') : t('sidePanel.expand')}
                icon={full ? Minimize2 : Maximize2}
                onClick={expand.next}
              />
            ) : null}
            <IconButton
              variant="ghost-muted"
              size="icon-sm"
              side="bottom"
              label={t('sidePanel.close')}
              icon={XIcon}
              onClick={close}
              // Only where Escape closes the panel anyway: a docked panel
              // beside the page doesn't take Escape.
              closesOnEscape={inDialog}
            />
          </div>
        </div>
        {children}
      </div>
      <Separator />
    </>
  );
}

/**
 * The one scroller of a side panel: its sections stacked 24px apart
 * (`gap-6`, DESIGN.md "Rhythm") at `px-6 py-6`. `scroll={false}` for content
 * that owns its scroller (an artifact's iframe or code view).
 */
function PanelBody({
  scroll = true,
  className,
  ...props
}: React.ComponentProps<'div'> & { scroll?: boolean }) {
  return (
    <div
      data-slot="panel-body"
      className={cn(
        'flex min-h-0 flex-1 flex-col gap-6 px-6 py-6',
        scroll ? 'scrollbar-overlay overflow-y-auto' : 'overflow-hidden',
        className,
      )}
      {...props}
    />
  );
}

/** The action row under the body: a Separator, then buttons at the right. */
function PanelFooter({ className, ...props }: React.ComponentProps<'div'>) {
  return (
    <>
      <Separator />
      <div
        data-slot="panel-footer"
        className={cn('flex shrink-0 justify-end gap-3 px-6 py-4', className)}
        {...props}
      />
    </>
  );
}

export { SidePanel, PanelHeader, PanelBody, PanelFooter, useOptionalSidePanel };
export type { SidePanelProps, SidePanelSize, SidePanelWidth };
