import { buttonVariants } from './button';
import { cn } from '@/lib/utils';

/** Dense selectors keep a 28px option inside a larger group or track. */
export function toggleStyles(size: 'xs' | 'sm', pressed = false) {
  return cn(
    buttonVariants({ variant: 'ghost-muted', size: 'sm', shape: 'pill' }),
    size === 'xs' &&
      "h-7 gap-1 px-2 text-xs has-[>svg,>[data-slot=button-label]>svg]:px-1.5 [&_svg:not([class*='size-'])]:size-3.5",
    pressed &&
      'bg-secondary text-secondary-foreground hover:bg-secondary/80 hover:text-secondary-foreground',
  );
}
