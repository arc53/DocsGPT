import * as React from 'react';
import { ArrowLeft, Maximize2, Minimize2, XIcon } from 'lucide-react';
import { Dialog as SheetPrimitive } from 'radix-ui';
import { useTranslation } from 'react-i18next';

import { IconButton } from '@/components/ui/icon-button';
import { Separator } from '@/components/ui/separator';
import { Sheet, SheetContent } from '@/components/ui/sheet';
import { focusSheet } from '@/components/ui/use-focus-return';
import { useMediaQuery } from '@/hooks';
import { cn } from '@/lib/utils';

import { type StartWidth, useSidePanelResize } from './use-side-panel-resize';

type SidePanelSize = 'default' | 'wide';
const DOCKED_MS = 300;

const prefersReducedMotion = () =>
  typeof window.matchMedia === 'function' &&
  window.matchMedia('(prefers-reduced-motion: reduce)').matches;

type SidePanelContextValue = {
  /** Inside a Radix Dialog (modal, or docked on a phone). */
  inDialog: boolean;
  close: () => void;
  titleId: string;
  expand: ReturnType<typeof useSidePanelResize>['expand'];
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
 * keeps `size` on modal panels and `surface` on docked ones.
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
        surface?: never;
        startWidth?: never;
        atLeast?: never;
        onCoverChange?: never;
      }
    | {
        variant: 'docked';
        size?: never;
        /** The key for this panel's remembered width. Related surfaces can share it. */
        surface: string;
        /**
         * The width until the reader drags the edge, and after a double-click
         * on it: default (480px), or half of the host (480px or more when
         * there is room) for a file, which needs a page's width.
         */
        startWidth?: StartWidth;
        /** A subview's temporary floor, subject to the page minimum. */
        atLeast?: 'half';
        /** The panel covering the page, or null once the page is live again. */
        onCoverChange?: (panel: HTMLElement | null) => void;
      }
  );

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
  surface,
  startWidth,
  atLeast,
  onCoverChange,
  className,
  children,
  onOpenAutoFocus,
  focusFallback,
  ...contentProps
}: SidePanelProps) {
  const { isMobile } = useMediaQuery();
  const titleId = React.useId();
  const panelId = React.useId();
  const { t } = useTranslation();
  const close = React.useCallback(() => onOpenChange(false), [onOpenChange]);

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
  // its opening width. At rest it fills the panel inside its border.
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

  const resize = useSidePanelResize({
    panelRef: asideRef,
    surface,
    startWidth,
    atLeast,
    open: open && !dialog,
    settled,
  });

  // Keyboard focus must not land on the page covered by a full panel.
  React.useLayoutEffect(() => {
    const panel = asideRef.current;
    const page = panel?.previousElementSibling;
    if (!open || !resize.full || !(page instanceof HTMLElement) || page.inert)
      return;
    if (page.contains(document.activeElement))
      panel?.focus({ preventScroll: true });
    page.inert = true;
    onCoverChange?.(panel);
    return () => {
      page.inert = false;
      onCoverChange?.(null);
    };
  }, [open, dialog, resize.full, onCoverChange]);

  const context: SidePanelContextValue = {
    inDialog: dialog,
    close,
    titleId,
    expand: dialog ? null : resize.expand,
  };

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
  return (
    <SidePanelContext.Provider value={context}>
      <aside
        id={panelId}
        tabIndex={-1}
        ref={asideRef}
        data-slot="side-panel"
        data-width={resize.full ? 'full' : resize.width}
        data-state={closing ? 'closed' : 'open'}
        aria-labelledby={titleId}
        inert={closing}
        className={cn(
          // Grow from the right without a transform. A translated panel can
          // overflow its host and make it scroll sideways on focus.
          'group/panel bg-background border-border relative z-20 max-w-full shrink-0 transition-[width,margin-left] ease-in-out outline-none data-[drag=free]:transition-none data-[drag=full]:border-transparent motion-reduce:transition-none',
          settled ? 'duration-200' : 'duration-300',
          !resize.full && 'border-l',
          closing
            ? 'w-0'
            : 'ml-[calc(var(--panel-space)-var(--panel-width))] w-(--panel-width) starting:ml-0 starting:w-0',
          className,
        )}
      >
        <div className="absolute inset-0 overflow-clip">
          <div
            data-slot="side-panel-content"
            className={cn(
              'absolute inset-y-0 right-0 flex w-full flex-col',
              !settled && 'min-w-(--panel-width)',
            )}
          >
            {closing ? lastChildren.current : children}
          </div>
        </div>
        {!resize.full && (
          <div
            role="separator"
            aria-label={t('sidePanel.resize')}
            aria-orientation="vertical"
            aria-controls={panelId}
            tabIndex={0}
            className="hover:after:bg-primary focus-visible:after:bg-primary group-data-[drag]/panel:after:bg-primary absolute inset-y-0 -left-1.5 z-10 flex w-3 cursor-col-resize touch-none justify-center outline-none select-none group-data-[drag=full]/panel:opacity-0 after:w-0.5"
            {...resize.edge}
          />
        )}
      </aside>
      {/* Iframes in the page or panel must not swallow a resize gesture. */}
      <div
        ref={resize.coverRef}
        data-slot="panel-resize-cover"
        className="absolute inset-0 z-50 cursor-col-resize touch-none select-none"
        aria-hidden="true"
        hidden
      />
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
  /** Labels that can move below the title when space is tight. */
  metadata?: React.ReactNode;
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
  metadata,
  actions,
  onBack,
  backLabel,
  children,
}: PanelHeaderProps) {
  const { t } = useTranslation();
  const { inDialog, close, titleId, expand } = useSidePanel();
  const full = expand?.full;

  return (
    <>
      <div
        data-slot="panel-header"
        className={cn(
          'flex shrink-0 flex-col gap-4 px-6 pt-6 pb-4',
          metadata && '@container',
        )}
      >
        <div className={cn('flex items-start gap-3', metadata && 'flex-wrap')}>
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
          {metadata ? (
            <div
              data-slot="panel-metadata"
              className="flex items-center gap-1 @max-sm:order-last @max-sm:basis-full @sm:-mr-2 @sm:h-6"
            >
              {metadata}
            </div>
          ) : null}
          <div className="-mt-1 -mr-2 flex shrink-0 items-center gap-1">
            {actions}
            {expand ? (
              <IconButton
                variant="ghost-muted"
                size="icon-sm"
                side="bottom"
                label={full ? t('sidePanel.collapse') : t('sidePanel.expand')}
                icon={full ? Minimize2 : Maximize2}
                ref={expand.ref}
                onClick={expand.toggle}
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
        className={cn(
          'flex shrink-0 flex-wrap justify-end gap-3 px-6 py-4',
          className,
        )}
        {...props}
      />
    </>
  );
}

export { SidePanel, PanelHeader, PanelBody, PanelFooter };
export type { SidePanelProps, SidePanelSize };
