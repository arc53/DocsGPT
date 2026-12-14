import type { ComponentProps } from 'react';
import { Button } from '../ui/button';
import { Tooltip, TooltipContent, TooltipTrigger } from '../ui/tooltip';

export type ComposerFit = { compact?: boolean; measuring?: boolean };

/** The bar measures static content only. Keep one live trigger while fitting. */
export function ComposerButton({
  measuring,
  compact,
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
        iconOnly={compact}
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
          iconOnly={compact}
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
