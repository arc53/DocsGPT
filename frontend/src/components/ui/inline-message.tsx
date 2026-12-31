import * as React from 'react';

import { cn } from '@/lib/utils';

import {
  STATUS_LEVELS,
  type StatusLevel,
  TONE_ICONS,
  TONE_TEXT,
} from './status-level';

/** The levels a message in a tight place can have. */
export type InlineMessageLevel = Extract<
  StatusLevel,
  'danger' | 'warning' | 'info'
>;

type InlineMessageProps = React.ComponentProps<'p'> & {
  /** Picks the glyph and the colour (DESIGN.md › Status marks). */
  level: InlineMessageLevel;
};

/**
 * A message in a place too small for an Alert (a narrow row, a card's
 * action row, the composer): the level's 14px glyph, then the sentence in
 * the level's colour at 12px, no box, so the row keeps its height.
 * FormField's error line plus the glyph. Use it only where no tag and no
 * tinted icon sits on the same thing.
 *
 * It is `role="alert"` unless `role` says otherwise, since each one appears
 * after a click. `className` is for layout only (`basis-full`).
 */
function InlineMessage({
  level,
  role = 'alert',
  className,
  children,
  ...props
}: InlineMessageProps) {
  // The three levels all have a tone; only progress and neutral lack one.
  const tone = STATUS_LEVELS[level].tone ?? 'destructive';
  const Icon = TONE_ICONS[tone];
  return (
    <p
      data-slot="inline-message"
      data-level={level}
      role={role}
      className={cn(
        'flex items-start gap-1.5 text-xs',
        TONE_TEXT[tone],
        className,
      )}
      {...props}
    >
      {/* 14px on a 16px line: 1px down centres it on the first line. */}
      <Icon aria-hidden="true" className="mt-px size-3.5 shrink-0" />
      <span className="min-w-0">{children}</span>
    </p>
  );
}

export { InlineMessage };
