import { ArrowLeft, ArrowRight, XIcon, type LucideIcon } from 'lucide-react';
import { Dialog as DialogPrimitive, VisuallyHidden } from 'radix-ui';
import * as React from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import { BottomTintReset } from '@/components/ui/bar-tint-reset';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogClose,
  DialogDescription,
  DialogOverlay,
  DialogPortal,
  DialogTitle,
} from '@/components/ui/dialog';
import { IconButton } from '@/components/ui/icon-button';
import { SheetHandle, sheetBottomShape } from '@/components/ui/sheet';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { useBottomSheet } from '@/components/ui/use-bottom-sheet';
import { focusSheet, useFocusReturn } from '@/components/ui/use-focus-return';
import { useMediaQuery } from '@/hooks';
import { useSmallScreen } from '@/hooks/useSmallScreen';
import { cn, focusRing } from '@/lib/utils';

type ModalSize = 'sm' | 'md' | 'lg' | 'xl';
type ModalMobileVariant = 'dialog' | 'sheet';

const SIZE_CLASSES: Record<ModalSize, string> = {
  sm: 'sm:max-w-sm',
  md: 'sm:max-w-lg',
  lg: 'sm:max-w-2xl',
  xl: 'sm:max-w-4xl',
};

export type ModalProps = {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  title?: React.ReactNode;
  description?: React.ReactNode;
  /** Before the title and description: a connector icon tile. */
  leading?: React.ReactNode;
  /**
   * Adds a Back arrow first in the header, for a second step inside the
   * modal (as PanelHeader's `onBack`). The step's title and summary go in
   * `title` and `description`.
   */
  onBack?: () => void;
  /** The Back arrow's name and tooltip; defaults to "Back". */
  backLabel?: string;
  hideTitle?: boolean;
  children: React.ReactNode;
  footer?: React.ReactNode;
  className?: string;
  contentClassName?: string;
  showCloseButton?: boolean;
  isPerformingTask?: boolean;
  size?: ModalSize;
  /**
   * The surface on phones (below lg): a bottom `sheet` (the default, for
   * every form, picker and viewer) or a centred `dialog`, only for a yes/no
   * confirmation. Desktop is always the centred dialog.
   */
  mobileVariant?: ModalMobileVariant;
  /** Open a long form at full height on phones, before its first field takes focus. */
  longForm?: boolean;
  /**
   * Where focus goes on open, instead of the first focusable: call
   * `preventDefault()` and focus it. A phone sheet ignores this callback
   * and focuses its container to keep the keyboard down.
   */
  onOpenAutoFocus?: (event: Event) => void;
  /** Where focus returns if the original trigger unmounts while open. */
  focusFallback?: () => HTMLElement | null | undefined;
};

const Modal = React.forwardRef<HTMLDivElement, ModalProps>(function Modal(
  {
    open,
    onOpenChange,
    title,
    description,
    leading,
    onBack,
    backLabel,
    hideTitle = false,
    children,
    footer,
    className,
    contentClassName,
    showCloseButton = true,
    isPerformingTask = false,
    size = 'md',
    mobileVariant = 'sheet',
    longForm = false,
    onOpenAutoFocus,
    focusFallback,
  },
  ref,
) {
  const { t } = useTranslation();
  const { isMobile } = useMediaQuery();
  const isMobileSheet = mobileVariant === 'sheet' && isMobile;
  const sheet = useBottomSheet({
    enabled: isMobileSheet,
    forwardedRef: ref,
    onDismiss: () => onOpenChange(false),
    dismissible: !isPerformingTask,
    longForm,
  });
  const shouldShowCloseButton = showCloseButton && !isPerformingTask;
  const focusReturn = useFocusReturn(
    isMobileSheet ? focusSheet : onOpenAutoFocus,
    undefined,
    focusFallback,
  );

  // Keep the outside-click and swipe lock while the task runs. Escape
  // remains available, including for the one-time token dialog.
  const blockOutsideInteractions = isPerformingTask
    ? (event: Event) => event.preventDefault()
    : undefined;

  // Radix requires a DialogTitle in the a11y tree. If the consumer wants the
  // title hidden visually, wrap it in VisuallyHidden so screen readers still
  // announce it. If no title was supplied at all, provide a sensible default
  // ("Dialog") behind VisuallyHidden so Radix never warns.
  const resolvedTitle = title ?? 'Dialog';
  const showTitle = Boolean(title) && !hideTitle;

  const descriptionNode = description ? (
    <DialogDescription className={showTitle ? 'mt-2' : undefined}>
      {description}
    </DialogDescription>
  ) : (
    <VisuallyHidden.Root>
      <DialogDescription>{resolvedTitle}</DialogDescription>
    </VisuallyHidden.Root>
  );

  // A visible title and its description share one flex item, so the
  // description sits 8px under the title rather than the column's 16px.
  // A Back arrow and a `leading` tile sit beside that pair, as in
  // PanelHeader.
  const backNode = onBack ? (
    <IconButton
      variant="ghost-muted"
      size="icon-sm"
      side="bottom"
      className="-mt-1 -ml-2 shrink-0"
      label={backLabel ?? t('sidePanel.back')}
      icon={ArrowLeft}
      onClick={onBack}
    />
  ) : null;

  const headerNode = showTitle ? (
    <div
      data-slot="modal-header"
      data-sheet-drag={isMobileSheet ? '' : undefined}
      className={cn(
        'shrink-0',
        isMobileSheet && 'touch-none',
        (backNode || leading) && 'flex items-start gap-3',
      )}
    >
      {backNode}
      {leading}
      {backNode || leading ? (
        <div className="min-w-0 flex-1">
          <DialogTitle>{title}</DialogTitle>
          {descriptionNode}
        </div>
      ) : (
        <>
          <DialogTitle>{title}</DialogTitle>
          {descriptionNode}
        </>
      )}
    </div>
  ) : (
    <>
      <VisuallyHidden.Root>
        <DialogTitle>{resolvedTitle}</DialogTitle>
      </VisuallyHidden.Root>
      {descriptionNode}
    </>
  );

  // Keep the same parent across tablet rotation and keyboard changes so
  // stateful fields (including connector file picks) stay mounted.
  const scrollWithFooter = isMobileSheet && sheet.keyboardOpen;
  const body = (
    <div
      data-sheet-scroll={scrollWithFooter ? '' : undefined}
      className={
        scrollWithFooter
          ? 'no-scrollbar flex min-h-0 grow flex-col gap-3 overflow-y-auto'
          : 'contents'
      }
    >
      <div
        data-slot="modal-body"
        data-sheet-scroll={isMobileSheet && !scrollWithFooter ? '' : undefined}
        className={cn(
          // Reserve room above a floating label in the first field.
          'text-foreground px-1 pt-3 pb-0.5',
          scrollWithFooter
            ? 'shrink-0'
            : 'no-scrollbar min-h-0 grow overflow-y-auto',
          contentClassName,
        )}
      >
        {children}
      </div>
      {footer ? (
        // Phones stack the buttons full width, primary on top; from sm
        // up they sit in one right-aligned row. ModalActions puts its
        // DOM in the stacked order below sm, so Tab follows the stack;
        // any other footer lists its primary last and is reversed.
        <div
          data-slot="modal-footer"
          className={cn(
            'flex shrink-0 gap-3 sm:flex-row sm:justify-end',
            React.isValidElement(footer) && footer.type === ModalActions
              ? 'flex-col'
              : 'flex-col-reverse',
          )}
        >
          {footer}
        </div>
      ) : null}
    </div>
  );

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogPortal>
        <DialogOverlay
          className={isMobileSheet ? 'bottom-sheet-overlay' : undefined}
        />
        <DialogPrimitive.Content
          ref={isMobileSheet ? sheet.ref : ref}
          data-slot="modal-content"
          data-mobile-sheet={isMobileSheet ? '' : undefined}
          onPointerDownOutside={blockOutsideInteractions}
          onInteractOutside={blockOutsideInteractions}
          {...focusReturn}
          // Radix portals this to <body> in the DOM, but React still bubbles
          // synthetic events through the JSX tree. Stop the bubble at the
          // modal boundary so consumers mounted inside clickable cards (e.g.
          // MoveToFolderModal inside AgentCard) don't trigger the card's
          // onClick when the user interacts inside the modal.
          onClick={(event) => event.stopPropagation()}
          className={cn(
            'bg-card text-foreground fixed z-50 outline-none',
            isMobileSheet
              ? // The shared bottom-sheet shape and the sheet elevation;
                // pb-safe clears the iPhone home indicator and keeps 1rem
                // under the footer elsewhere.
                `${sheetBottomShape} pb-safe flex w-full flex-col gap-3 px-4 shadow-lg`
              : cn(
                  'shadow-modal data-[state=open]:animate-in data-[state=closed]:animate-out duration-200',
                  'data-[state=closed]:fade-out-0 data-[state=open]:fade-in-0 data-[state=closed]:zoom-out-95 data-[state=open]:zoom-in-95 top-1/2 left-1/2 flex max-h-[85dvh] w-full max-w-[calc(100%-2rem)] -translate-x-1/2 -translate-y-1/2 flex-col gap-4 rounded-2xl p-8',
                  SIZE_CLASSES[size],
                  className,
                ),
          )}
        >
          {isMobileSheet && <BottomTintReset />}
          {isMobileSheet && <SheetHandle sheet={sheet} />}
          {headerNode}
          {body}
          {shouldShowCloseButton && !isMobileSheet && (
            <DialogClose asChild>
              <IconButton
                variant="ghost-muted"
                size="icon-sm"
                side="bottom"
                label={t('close')}
                icon={XIcon}
                closesOnEscape
                className="absolute top-2 right-2"
              />
            </DialogClose>
          )}
        </DialogPrimitive.Content>
      </DialogPortal>
    </Dialog>
  );
});

/**
 * The footer's third choice, at its start: a Quiet `action` with its glyph
 * (Test, Sync now, New folder; `destructive` for Don't save), a `link` to
 * the next place, or a `note` (a status line, not a button).
 */
type ModalExtra =
  | {
      kind: 'action';
      label: string;
      icon: LucideIcon;
      onClick: () => void;
      /** Red at rest (`ghost-destructive`), for a choice that loses work. */
      destructive?: boolean;
      loading?: boolean;
      disabled?: boolean;
      /** Why it is off: a tooltip while `disabled`. */
      disabledReason?: string;
    }
  | { kind: 'link'; label: string; to: string; onNavigate?: () => void }
  | { kind: 'note'; text: string };

type ModalActionsProps = {
  cancelLabel: React.ReactNode;
  onCancel: () => void;
  /**
   * Leave out for a footer with one button (a read-only view's Close, a
   * Done): the lone button is the Main.
   */
  submitLabel?: React.ReactNode;
  onSubmit?: () => void;
  /** Spinner on the submit button (it is also disabled). */
  pending?: boolean;
  /** Disables submit without a spinner (the form isn't valid yet). */
  disabled?: boolean;
  /** A red submit, for deletes. */
  destructive?: boolean;
  /** The third choice, pinned to the footer's start from sm up. */
  extra?: ModalExtra;
  /** Extra props for the submit (type="submit", form, data-testid). */
  submitProps?: Omit<
    React.ComponentProps<typeof Button>,
    'children' | 'className'
  >;
  /** Extra props for Cancel. */
  cancelProps?: Omit<React.ComponentProps<typeof Button>, 'children'>;
};

function ModalExtraNode({ extra }: { extra: ModalExtra }) {
  if (extra.kind === 'note')
    return <p className="text-muted-foreground text-sm">{extra.text}</p>;
  if (extra.kind === 'link')
    return (
      <Button variant="link" size="inline" asChild>
        <Link
          to={extra.to}
          onClick={(event) => {
            if (
              !extra.onNavigate ||
              event.button !== 0 ||
              event.metaKey ||
              event.ctrlKey ||
              event.shiftKey ||
              event.altKey
            )
              return;
            event.preventDefault();
            extra.onNavigate();
          }}
        >
          {extra.label}
          <ArrowRight aria-hidden="true" />
        </Link>
      </Button>
    );
  const Icon = extra.icon;
  const button = (
    <Button
      type="button"
      variant={extra.destructive ? 'ghost-destructive' : 'ghost'}
      place="footer"
      onClick={extra.onClick}
      loading={extra.loading}
      disabled={extra.disabled}
    >
      <Icon aria-hidden="true" />
      {extra.label}
    </Button>
  );
  if (!extra.disabled || !extra.disabledReason) return button;
  // A disabled button gets no pointer events, so the tooltip hangs on a
  // focusable wrapper.
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span
          tabIndex={0}
          className={cn('flex flex-col rounded-full outline-none', focusRing)}
        >
          {button}
        </span>
      </TooltipTrigger>
      <TooltipContent>{extra.disabledReason}</TooltipContent>
    </Tooltip>
  );
}

/**
 * The standard modal footer, every button an lg pill: the extra at the
 * start, a ghost Cancel, then a primary (or destructive) submit. Pass it as
 * Modal's `footer`. Without `submitLabel` the lone button is the Main. Below
 * 640px the stack reads Main, the extra, then Cancel at the bottom, and the
 * DOM (so Tab and a screen reader) follows it.
 */
function ModalActions({
  cancelLabel,
  onCancel,
  submitLabel,
  onSubmit,
  pending = false,
  disabled = false,
  destructive = false,
  extra,
  submitProps,
  cancelProps,
}: ModalActionsProps) {
  const stacked = useSmallScreen();
  const start = extra ? (
    // Centred on the row from sm up, so a link or note (shorter than the
    // buttons) lines up with Cancel and Save.
    <div
      key="extra"
      data-slot="modal-footer-start"
      className="flex flex-col sm:mr-auto sm:justify-center"
    >
      <ModalExtraNode extra={extra} />
    </div>
  ) : null;
  const cancel = (
    <Button
      key="cancel"
      type="button"
      variant={submitLabel ? 'ghost' : 'default'}
      place="footer"
      onClick={onCancel}
      {...cancelProps}
    >
      {cancelLabel}
    </Button>
  );
  const submit = submitLabel ? (
    <Button
      key="submit"
      type="button"
      variant={destructive ? 'destructive' : 'default'}
      place="footer"
      onClick={onSubmit}
      disabled={disabled}
      loading={pending}
      {...submitProps}
    >
      {submitLabel}
    </Button>
  ) : null;
  // The footer is a plain column below sm (Modal sees ModalActions), so the
  // DOM order is the stack's: Tab and a screen reader read it top down.
  // Keyed, so a resize across sm moves the buttons instead of remounting.
  // Without a submit the lone button is the Main, so it stays on top.
  const stack = submit ? [submit, start, cancel] : [cancel, start];
  return <>{stacked ? stack : [start, cancel, submit]}</>;
}

export { Modal, ModalActions };
export type { ModalActionsProps, ModalExtra };
