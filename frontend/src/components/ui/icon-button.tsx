import * as React from 'react';
import type { VariantProps } from 'class-variance-authority';

import {
  Button,
  buttonVariants,
  type ButtonPlace,
} from '@/components/ui/button';
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from '@/components/ui/tooltip';
import { cn } from '@/lib/utils';

type IconButtonPlace = Exclude<ButtonPlace, 'footer'>;
type IconButtonSize = Extract<
  VariantProps<typeof buttonVariants>['size'],
  'icon' | 'icon-xs' | 'icon-sm' | 'icon-field'
>;
type IconButtonShape = NonNullable<
  VariantProps<typeof buttonVariants>['shape']
>;

// What each place resolves to for an icon-only button (DESIGN.md › Button ›
// Which place). A framed one (filled or outline) is 38 like the fields and
// pills beside it, and square in a form; a borderless one is a 36 pill.
const iconPlaces: Record<
  IconButtonPlace,
  Record<'bare' | 'framed', { size: IconButtonSize; shape: IconButtonShape }>
> = {
  chrome: {
    bare: { size: 'icon', shape: 'pill' },
    framed: { size: 'icon-field', shape: 'pill' },
  },
  row: {
    bare: { size: 'icon-sm', shape: 'pill' },
    framed: { size: 'icon-sm', shape: 'pill' },
  },
  form: {
    bare: { size: 'icon', shape: 'pill' },
    framed: { size: 'icon-field', shape: 'default' },
  },
};

const FRAMED_VARIANTS = new Set<string>([
  'default',
  'secondary',
  'destructive',
  'outline',
  'outline-primary',
  'destructive-outline',
]);

type IconButtonProps = Omit<
  React.ComponentProps<typeof Button>,
  'aria-label' | 'title' | 'size' | 'place'
> & {
  /** The accessible name, and the tooltip text unless `hint` is set. */
  label: string;
  /** A lucide (or svg component) icon, rendered aria-hidden. */
  icon?: React.ComponentType<React.SVGProps<SVGSVGElement>>;
  /** Tooltip text when it differs from the name ("Undo (Ctrl+Z)"). */
  hint?: React.ReactNode;
  /** Tooltip side: `bottom` for header buttons, `top` (default) under text. */
  side?: React.ComponentProps<typeof TooltipContent>['side'];
  /**
   * Where it sits, which sets its size and shape: `chrome`, `row` or `form`.
   * There is no footer place: a footer holds labelled buttons.
   */
  place?: IconButtonPlace;
  /** For `ui/` parts; app code names the place instead. */
  size?: IconButtonSize;
  /**
   * Makes it a toggle (the code frame's Code): `aria-pressed`, `ghost-muted`
   * while off and the `secondary` tint while on, like a ToggleChip.
   */
  pressed?: boolean;
  /**
   * For a dialog's or panel's close X only: Escape while its tooltip is open
   * also clicks it, so one press closes the tooltip and what the X closes.
   * Without it Escape closes only the tooltip, the top layer.
   */
  closesOnEscape?: boolean;
};

/**
 * An icon-only Button with its name and tooltip in one prop. It never sets
 * a native `title`. Pass `children` instead of `icon` for a custom glyph
 * (a spinner, an asset svg); the button stays `aria-label`-named. It is a
 * pill unless a framed one sits in a form.
 */
function IconButton({
  label,
  icon: Icon,
  hint,
  side,
  place,
  size,
  shape,
  pressed,
  // After `pressed`: a toggle defaults to ghost-muted.
  variant = pressed === undefined ? 'default' : 'ghost-muted',
  type = 'button',
  closesOnEscape = false,
  className,
  children,
  ref,
  ...props
}: IconButtonProps) {
  const resolved = place
    ? iconPlaces[place][
        FRAMED_VARIANTS.has(variant ?? 'default') ? 'framed' : 'bare'
      ]
    : undefined;
  // closesOnEscape clicks the button itself, so it runs whatever closes
  // (the X's onClick, or DialogClose's handler merged into it) exactly as a
  // click would. The caller's ref (DialogClose passes one) still gets it.
  const buttonRef = React.useRef<HTMLButtonElement | null>(null);
  const setRef = React.useCallback(
    (node: HTMLButtonElement | null) => {
      buttonRef.current = node;
      const cleanup = typeof ref === 'function' ? ref(node) : undefined;
      if (ref && typeof ref !== 'function') ref.current = node;
      return () => {
        buttonRef.current = null;
        if (typeof cleanup === 'function') cleanup();
        else if (typeof ref === 'function') ref(null);
        else if (ref) ref.current = null;
      };
    },
    [ref],
  );
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          ref={closesOnEscape ? setRef : ref}
          aria-label={label}
          variant={variant}
          place={place}
          size={size ?? resolved?.size ?? 'icon'}
          shape={shape ?? resolved?.shape ?? 'pill'}
          type={type}
          aria-pressed={pressed}
          className={cn(
            pressed !== undefined &&
              'aria-pressed:bg-secondary aria-pressed:text-secondary-foreground aria-pressed:hover:bg-secondary/80',
            className,
          )}
          {...props}
        >
          {children ?? (Icon ? <Icon aria-hidden="true" /> : null)}
        </Button>
      </TooltipTrigger>
      <TooltipContent
        side={side}
        // The open tooltip is the top layer, so the dialog under it never
        // sees this Escape: no double close. With the tooltip shut, the
        // dialog's own Escape runs as usual.
        onEscapeKeyDown={
          closesOnEscape ? () => buttonRef.current?.click() : undefined
        }
      >
        {hint ?? label}
      </TooltipContent>
    </Tooltip>
  );
}

export { IconButton };
export type { IconButtonProps };
