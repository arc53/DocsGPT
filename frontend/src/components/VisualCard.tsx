import { type LucideIcon, Maximize2, Minimize2 } from 'lucide-react';
import {
  type MouseEvent as ReactMouseEvent,
  type ReactNode,
  type RefObject,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';

import { resetBottomTint } from './ui/bar-tint-reset';
import { Button } from './ui/button';
import { Collapsible, CollapsibleTrigger } from './ui/collapsible';
import { ActionMenu } from './ui/dropdown-menu';
import { IconButton } from './ui/icon-button';
import { cn } from '@/lib/utils';

type VisualAction = { label: string; icon: LucideIcon; onClick: () => void };

type VisualCardProps = {
  /** Names the large view. */
  title: string;
  cardRef: RefObject<HTMLDialogElement | null>;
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
  /** The colour of the large view. */
  ground?: 'bg-card' | 'bg-background';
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
  drawing,
  isReady,
  view,
  options,
  expanded,
  onExpandedChange,
  ground = 'bg-card',
  className,
  buttonsAt,
  inUse = false,
  onRested,
  children,
}: VisualCardProps) {
  const { t } = useTranslation();
  const slotRef = useRef<HTMLDivElement>(null);
  const expandRef = useRef<HTMLButtonElement>(null);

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
          card?.querySelector('button')?.focus();
      });
    window.addEventListener('blur', takeBack);
    return () => window.removeEventListener('blur', takeBack);
  }, [expanded, cardRef]);

  // On the window: a drawer around the answer listens for Escape on the
  // document, before the dialog sees the key, and would close too.
  useEffect(() => {
    if (!expanded) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      event.preventDefault();
      cardRef.current?.close();
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => window.removeEventListener('keydown', onKeyDown, true);
  }, [expanded, cardRef]);

  // A finger never leaves it as a pointer does: it presses something else.
  useEffect(() => {
    if (!inUse) return;
    const onPress = (event: Event) => {
      if (!slotRef.current?.contains(event.target as Node)) onRested?.(true);
    };
    document.addEventListener('pointerdown', onPress, true);
    return () => document.removeEventListener('pointerdown', onPress, true);
  }, [inUse, onRested]);

  const collapse = () => cardRef.current?.close();
  const expand = () => {
    const slot = slotRef.current;
    if (slot) slot.style.minHeight = `${slot.offsetHeight}px`;
    cardRef.current?.showModal();
    onExpandedChange(true);
  };
  const onClose = () => {
    onExpandedChange(false);
    resetBottomTint();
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
    if (!isInside) collapse();
  };

  return (
    <div
      ref={slotRef}
      data-visual
      onPointerEnter={() => onRested?.(false)}
      // No margins above and below: the 8px a drawing keeps free around it are
      // the distance that the other parts of an answer have.
      className={cn(
        'group/visual relative min-h-10 min-w-0 [overflow-anchor:none]',
        className,
      )}
    >
      {drawing && (
        <dialog
          ref={cardRef}
          tabIndex={-1} // Firefox makes a dialog a stop of its own
          aria-label={title}
          role={expanded ? undefined : 'group'}
          onClose={onClose}
          onClick={onPressCard}
          className={cn(
            'text-foreground static m-0 block h-auto max-h-none w-auto max-w-none overflow-visible border-0 bg-transparent p-0',
            expanded &&
              'shadow-modal fixed inset-0 m-auto h-fit max-h-(--card-height) w-[min(92vw,1176px)] overflow-auto overscroll-contain rounded-2xl p-4 [--card-height:min(86dvh,calc(100dvh-80px))] backdrop:bg-black/25 backdrop:backdrop-blur-xs max-sm:h-dvh max-sm:max-h-none max-sm:w-screen max-sm:rounded-none max-sm:[--card-height:100dvh] dark:backdrop:bg-black/50',
            expanded && ground,
          )}
        >
          {expanded ? (
            <div
              className={cn(
                // Up to the edge of the card, or what is scrolled away shows above it.
                'sticky -top-4 z-10 -mt-4 mb-2 flex justify-end gap-2 pt-4',
                ground,
              )}
            >
              {view && (
                <Button place="row" variant="ghost" onClick={view.onClick}>
                  <view.icon aria-hidden />
                  {view.label}
                </Button>
              )}
              <Button place="row" variant="ghost" autoFocus onClick={collapse}>
                <Minimize2 aria-hidden />
                {t('sidePanel.collapse')}
              </Button>
            </div>
          ) : (
            isReady && (
              // A slider's value stands in the same corner, so they are gone
              // while the reader moves it, and a finger reaches what is there.
              <div
                className={cn(
                  'bg-background absolute top-1 right-2 z-20 flex rounded-full border opacity-0 shadow-xs transition-opacity hover:opacity-100 has-focus-visible:opacity-100 has-data-[state=open]:opacity-100 motion-reduce:transition-none',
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
            )
          )}
          {drawing}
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
