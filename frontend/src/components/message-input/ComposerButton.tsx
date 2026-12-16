import type { ComponentProps } from 'react';
import { Button } from '../ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';

export type ComposerFit = { compact?: boolean; measuring?: boolean };

/** The bar measures static content only. Keep one live trigger while fitting. */
export function ComposerButton({
  measuring,
  compact,
  // A collapsed picker that keeps a count needs room for both icon and badge.
  iconOnly = compact,
  label,
  children,
  ...props
}: ComposerFit & { label: string } & Omit<
    ComponentProps<typeof Button>,
    'place' | 'size' | 'shape'
  >) {
  if (measuring)
    return (
      <Button
        asChild
        place="row"
        variant="outline"
        iconOnly={iconOnly}
        className={props.className}
      >
        <span>{children}</span>
      </Button>
    );
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <Button
          place="row"
          variant="outline"
          type="button"
          iconOnly={iconOnly}
          aria-label={label}
          {...props}
        >
          {children}
        </Button>
      </TooltipTrigger>
      {compact && <TooltipContent>{label}</TooltipContent>}
    </Tooltip>
  );
}
