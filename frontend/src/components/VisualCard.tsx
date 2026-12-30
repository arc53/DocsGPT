import { type LucideIcon, Maximize2, XIcon } from 'lucide-react';
import {
  type MouseEvent as ReactMouseEvent,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { flushSync } from 'react-dom';
import { useTranslation } from 'react-i18next';

import { BottomTintReset } from './ui/bar-tint-reset';
import { Button } from './ui/button';
import { Collapsible, CollapsibleTrigger } from './ui/collapsible';
import { ActionMenu } from './ui/dropdown-menu';
import { IconButton } from './ui/icon-button';
import { SheetHandle, sheetBottomShape } from './ui/sheet';
import { useBottomSheet } from './ui/use-bottom-sheet';
import { useMediaQuery } from '@/hooks';
import { cn } from '@/lib/utils';

type VisualAction = { label: string; icon: LucideIcon; onClick: () => void };

type VisualCardProps = {
  /** Names the large view. */
  title: string;
  cardRef: RefObject<HTMLDialogElement | null>;
  /** Has the drawing a heading of its own? Then the large view shows none. */
  isTitled?: boolean;
  /** The same elements in both sizes: a frame that moves in the page restarts. */
  drawing: ReactNode;
  /** Has it something to show? Without it there are no buttons. */
  isReady: boolean;
  /** The other way to show it: first in the menu, and a button in the large view. */
  view?: VisualAction;
  /** The rest of the menu. */
  options: VisualAction[];
  expanded: boolean;
  onExpandedChange: (expanded: boolean) => void;
  /** The margins on the left and right. */
  className: string;
  /** Where the menu and Expand stand, when something else is in the corner. */
  buttonsAt?: string;
  /** The reader is at work in it, so the buttons make way. */
  inUse?: boolean;
  /** The reader came back to it, or pressed something `elsewhere`. */
  onRested?: (elsewhere: boolean) => void;
  /** What is said about it, in the answer only. */
  children: ReactNode;
};

/**
 * What the model drew, as part of the answer's text: no box, the menu and
 * Expand in its top right corner, and a large view of the same elements.
 */
export default function VisualCard({
  title,
  cardRef,
  isTitled = false,
  drawing,
  isReady,
  view,
  options,
  expanded,
  onExpandedChange,
  className,
  buttonsAt,
  inUse = false,
  onRested,
  children,
}: VisualCardProps) {
  const { t } = useTranslation();
  const slotRef = useRef<HTMLDivElement>(null);
  const expandRef = useRef<HTMLButtonElement>(null);
  const bodyRef = useRef<HTMLDivElement>(null);
  const { isMobile } = useMediaQuery();
  const isSheet = expanded && isMobile;
  const [closing, setClosing] = useState(false);
  const openedAt = useRef(0);
  const hadFocus = useRef(false);

  const reset = useCallback(() => {
    onExpandedChange(false);
    setClosing(false);
  }, [onExpandedChange]);
  /** Every way out of the large view starts here and ends in `onClose`. */
  const collapse = useCallback(() => {
    if (cardRef.current?.open) setClosing(true);
  }, [cardRef]);
  useEffect(() => {
    const card = cardRef.current;
    if (!closing || !card) return;
    let isCurrent = true;
    const moves = card.getAnimations().map((move) => move.finished);
    void Promise.allSettled(moves).then(() => {
      if (!isCurrent) return;
      // Safari paints between `close()` and its event: a large view outside the
      // dialog's layer, for one frame.
      flushSync(reset);
      card.close();
    });
    return () => {
      isCurrent = false;
    };
  }, [closing, cardRef, reset]);

  // Taken away while it was open: nothing closes it then.
  const hasDrawing = !!drawing;
  useEffect(() => reset, [hasDrawing, reset]);

  // Only once the visual is back in the answer: a slot that is empty for a
  // moment makes the chat shorter, and it jumps.
  useLayoutEffect(() => {
    if (!expanded && slotRef.current) slotRef.current.style.minHeight = '';
  }, [expanded]);

  // Chrome lets Tab go from a modal dialog into a frame behind it.
  useEffect(() => {
    if (!expanded) return;
    const takeBack = () =>
      setTimeout(() => {
        const card = cardRef.current;
        const { activeElement } = document;
        if (
          activeElement?.tagName === 'IFRAME' &&
          !card?.contains(activeElement)
        )
          card?.focus();
      });
    window.addEventListener('blur', takeBack);
    return () => window.removeEventListener('blur', takeBack);
  }, [expanded, cardRef]);

  // On the window: a drawer around the answer listens for Escape on the
  // document, before the dialog sees the key, and would close too.
  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (event: KeyboardEvent) => {
      // The search opens, and nothing can over a modal dialog.
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'k')
        cardRef.current?.close();
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      event.preventDefault();
      collapse();
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [expanded, collapse, cardRef]);

  // A finger never leaves it as a pointer does: it presses something else.
  useEffect(() => {
    if (!inUse) return;
    const onPress = (event: Event) => {
      if (!slotRef.current?.contains(event.target as Node)) onRested?.(true);
    };
    document.addEventListener('pointerdown', onPress, true);
    return () => document.removeEventListener('pointerdown', onPress, true);
  }, [inUse, onRested]);

  // What stands around the drawing, for one that shrinks to fit the height.
  // Before the sheet measures itself.
  useLayoutEffect(() => {
    const card = cardRef.current;
    const body = bodyRef.current;
    if (!expanded || !card || !body) return;
    const measure = () =>
      card.style.setProperty(
        '--around',
        `${card.offsetHeight - body.offsetHeight}px`,
      );
    measure();
    const sizes = new ResizeObserver(measure);
    sizes.observe(card);
    return () => sizes.disconnect();
  }, [expanded, isSheet, cardRef]);

  const sheet = useBottomSheet({
    enabled: isSheet,
    onDismiss: collapse,
    fitContent: true,
    forwardedRef: cardRef,
  });
  const expand = () => {
    const slot = slotRef.current;
    if (slot) slot.style.minHeight = `${slot.offsetHeight}px`;
    hadFocus.current = document.activeElement === expandRef.current;
    cardRef.current?.showModal();
    // Not on its first button, which would get a ring.
    cardRef.current?.focus({ preventScroll: true });
    openedAt.current = performance.now();
    onExpandedChange(true);
  };
  const onClose = () => {
    reset();
    // Safari gives a tapped button no focus, and one that gets it here a ring.
    if (hadFocus.current)
      requestAnimationFrame(() =>
        expandRef.current?.focus({ preventScroll: true }),
      );
  };
  const onPressCard = (event: ReactMouseEvent<HTMLDialogElement>) => {
    const card = event.currentTarget;
    if (!card.open || event.target !== card) return;
    const { left, right, top, bottom } = card.getBoundingClientRect();
    const { clientX, clientY } = event;
    const isInside =
      clientX >= left &&
      clientX <= right &&
      clientY >= top &&
      clientY <= bottom;
    // The second of two quick taps on Expand falls on the scrim.
    if (!isInside && performance.now() - openedAt.current > 400) collapse();
  };

  return (
    <div
      ref={slotRef}
      data-visual
      onPointerEnter={() => onRested?.(false)}
      // No margins above and below: the 8px a drawing keeps free around it are
      // the distance that the other parts of an answer have.
      className={cn(
        'group/visual relative isolate min-h-10 min-w-0 [overflow-anchor:none]',
        className,
      )}
    >
      {drawing && (
        <dialog
          ref={sheet.ref}
          tabIndex={-1} // Firefox makes a dialog a stop of its own
          aria-label={title}
          role={expanded ? undefined : 'group'}
          onClose={onClose}
          // Android's back gesture, and a visual that stopped or got Escape.
          onCancel={(event) => {
            event.preventDefault();
            collapse();
          }}
          onClick={onPressCard}
          data-state={expanded ? (closing ? 'closed' : 'open') : undefined}
          data-mobile-sheet={isSheet ? '' : undefined}
          className={cn(
            'text-foreground static m-0 block h-auto max-h-none w-auto max-w-none overflow-visible border-0 bg-transparent p-0 outline-none',
            expanded &&
              'bg-card fixed flex flex-col overflow-hidden backdrop:bg-black/25 backdrop:backdrop-blur-xs dark:backdrop:bg-black/50',
            expanded &&
              (closing
                ? 'backdrop:animate-out backdrop:fade-out-0'
                : 'backdrop:animate-in backdrop:fade-in-0'),
            expanded &&
              !isSheet &&
              'shadow-modal data-[state=open]:animate-in data-[state=closed]:animate-out data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95 inset-0 m-auto h-fit max-h-(--card-height) w-[min(92vw,1176px)] gap-2 rounded-2xl p-4 transition-none duration-200 [--card-height:min(86dvh,calc(100dvh-80px))] backdrop:duration-200',
            isSheet &&
              `${sheetBottomShape} pb-safe top-auto w-full gap-3 px-4 shadow-lg [--card-height:calc(100dvh-env(safe-area-inset-top)-3rem)] backdrop:duration-(--sheet-duration)`,
          )}
        >
          {isSheet && (
            <>
              <BottomTintReset />
              {/* The whole width at the top moves the sheet, not only the handle. */}
              <div
                data-sheet-drag=""
                aria-hidden
                className="absolute inset-x-0 top-0 z-10 h-11 touch-none"
              />
              <SheetHandle sheet={sheet} />
            </>
          )}
          {expanded && !(isSheet && isTitled) && (
            <div
              data-sheet-drag={isSheet ? '' : undefined}
              className={cn(
                'flex shrink-0 items-center gap-3',
                isSheet && 'touch-none',
              )}
            >
              {!isTitled && (
                <h2 className="min-w-0 text-xl leading-tight font-semibold wrap-break-word">
                  {title}
                </h2>
              )}
              {!isSheet && (
                <div className="ml-auto flex shrink-0 items-center gap-3">
                  {view && (
                    <Button place="row" variant="ghost" onClick={view.onClick}>
                      <view.icon aria-hidden />
                      {view.label}
                    </Button>
                  )}
                  <IconButton
                    place="row"
                    variant="ghost-muted"
                    side="bottom"
                    label={t('close')}
                    icon={XIcon}
                    onClick={collapse}
                  />
                </div>
              )}
            </div>
          )}
          {!expanded && isReady && (
            // A slider's value stands in the same corner, so they are gone
            // while the reader moves it, and a finger reaches what is there.
            // A layer of its own: Safari on a phone paints it under a drawing that scrolls.
            <div
              className={cn(
                'bg-background absolute top-1 right-2 z-20 flex rounded-full border opacity-0 shadow-xs transition-opacity will-change-transform hover:opacity-100 has-focus-visible:opacity-100 has-data-[state=open]:opacity-100 motion-reduce:transition-none',
                inUse
                  ? 'pointer-coarse:pointer-events-none'
                  : 'group-hover/visual:opacity-100 pointer-coarse:opacity-100',
                buttonsAt,
              )}
            >
              <ActionMenu
                size="panel"
                options={view ? [view, ...options] : options}
                triggerLabel={t('conversation.visual.more')}
              />
              <IconButton
                ref={expandRef}
                place="row"
                variant="ghost-muted"
                side="bottom"
                label={t('sidePanel.expand')}
                icon={Maximize2}
                onClick={expand}
              />
            </div>
          )}
          <div
            ref={bodyRef}
            data-sheet-scroll={isSheet ? '' : undefined}
            className={
              expanded
                ? 'scrollbar-overlay relative -mx-2 min-h-0 grow overflow-y-auto overscroll-contain'
                : 'contents'
            }
          >
            <div>{drawing}</div>
          </div>
          {isSheet && view && (
            <div className="flex shrink-0 flex-col sm:flex-row sm:justify-end">
              <Button place="footer" variant="outline" onClick={view.onClick}>
                <view.icon aria-hidden />
                {view.label}
              </Button>
            </div>
          )}
        </dialog>
      )}
      {children}
    </div>
  );
}

/** The error behind a visual's plain words, closed at first. */
export function VisualDetails({ message }: { message: string }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <>
      <CollapsibleTrigger open={open} onOpenChange={setOpen} controls={id}>
        {t('conversation.toolApproval.details')}
      </CollapsibleTrigger>
      <Collapsible id={id} open={open}>
        <p className="text-muted-foreground">
          {t('conversation.visual.reported')}{' '}
          <code className="text-xs wrap-anywhere whitespace-pre-wrap">
            {message}
          </code>
        </p>
      </Collapsible>
    </>
  );
}
