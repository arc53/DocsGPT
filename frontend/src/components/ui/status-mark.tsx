import * as React from 'react';

import { cn, focusRing } from '@/lib/utils';

import { Badge } from './badge';
import { Spinner } from './spinner';
import {
  STATUS_LEVELS,
  type StatusLevel,
  TONE_ICONS,
  TONE_TEXT,
} from './status-level';
import { Tooltip, TooltipContent, TooltipTrigger } from './tooltip';

type StatusMarkProps = {
  level: StatusLevel;
  /** The state's word ("Couldn't fetch"): the tag's text and the mark's screen-reader name. */
  label: string;
  /** The tooltip, when it says more than the word: since when, the last error, a count. */
  hint?: React.ReactNode;
  /**
   * `false` inside a list that is one tab stop itself (a cmdk navigator):
   * the tooltip still opens on hover and the word is still read, and a click
   * on the mark selects the item. A focusable mark is a control of its own:
   * its click stays on it, so it never opens the row it sits in.
   */
  focusable?: boolean;
  className?: string;
} & Pick<React.ComponentProps<typeof Tooltip>, 'open' | 'onOpenChange'>;

/**
 * A row's status: a 16px icon after the name (DESIGN.md › Status marks) in a
 * focusable Tooltip trigger, named by its word. `progress` is the xs spinner;
 * `neutral` draws nothing in a row. One mark per row: pass the worst state
 * (`worstStatus`) and name the others in the hint.
 */
function StatusMark({
  level,
  label,
  hint,
  focusable = true,
  className,
  open,
  onOpenChange,
}: StatusMarkProps) {
  if (level === 'neutral') return null;
  const { tone } = STATUS_LEVELS[level];
  const Icon = tone ? TONE_ICONS[tone] : null;
  return (
    <Tooltip open={open} onOpenChange={onOpenChange}>
      <TooltipTrigger asChild>
        <span
          role="img"
          aria-label={label}
          tabIndex={focusable ? 0 : undefined}
          data-slot="status-mark"
          data-level={level}
          onClick={focusable ? (event) => event.stopPropagation() : undefined}
          className={cn(
            'inline-grid size-4 shrink-0 place-items-center rounded-full',
            tone ? TONE_TEXT[tone] : 'text-muted-foreground',
            focusable && cn('outline-none', focusRing),
            className,
          )}
        >
          {Icon && tone ? (
            // The tone on the icon too: a navigator item mutes any svg
            // without a text-* class of its own.
            <Icon
              aria-hidden="true"
              className={cn('size-4', TONE_TEXT[tone])}
            />
          ) : (
            <Spinner size="xs" aria-hidden="true" />
          )}
        </span>
      </TooltipTrigger>
      <TooltipContent>{hint ?? label}</TooltipContent>
    </Tooltip>
  );
}

/**
 * A status as a tag: on an opened object (an item bar, a panel header, a
 * reader's meta) and on a tile. A Badge of the level's variant with the
 * same icon as the row mark, so the tag teaches the glyph; `progress` is an
 * info tag with a pulsing dot, `neutral` a grey tag with no icon.
 */
function StatusTag({
  level,
  label,
  className,
}: {
  level: StatusLevel;
  label: string;
  className?: string;
}) {
  const { badge, tone } = STATUS_LEVELS[level];
  const Icon = tone ? TONE_ICONS[tone] : null;
  return (
    <Badge variant={badge} data-status-level={level} className={className}>
      {Icon ? <Icon aria-hidden="true" /> : null}
      {level === 'progress' ? (
        <span
          aria-hidden="true"
          className="bg-info size-1.5 animate-pulse rounded-full motion-reduce:animate-none"
        />
      ) : null}
      {label}
    </Badge>
  );
}

export { StatusMark, StatusTag };
export type { StatusMarkProps };
