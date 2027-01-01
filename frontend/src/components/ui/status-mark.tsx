import * as React from 'react';
import { Circle } from 'lucide-react';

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

/** The 16px box every status glyph sits in, coloured for its level. */
function glyphBox(level: StatusLevel) {
  const { tone } = STATUS_LEVELS[level];
  return cn(
    'inline-grid size-4 shrink-0 place-items-center rounded-full',
    tone ? TONE_TEXT[tone] : 'text-muted-foreground',
  );
}

/**
 * The drawing inside a status box, shared by `StatusGlyph` and `StatusMark`
 * so the two can't drift. The tone goes on the icon too: a navigator item
 * mutes any svg without a text-* class of its own.
 */
function GlyphDrawing({ level }: { level: StatusLevel }) {
  const { tone } = STATUS_LEVELS[level];
  if (tone) {
    const Icon = TONE_ICONS[tone];
    return (
      <Icon aria-hidden="true" className={cn('size-4', TONE_TEXT[tone])} />
    );
  }
  if (level === 'progress') return <Spinner size="xs" aria-hidden="true" />;
  return <Circle aria-hidden="true" className="text-muted-foreground size-4" />;
}

/**
 * A level's glyph on its own: a named 16px box with no tooltip and no tab
 * stop, for a status column (a step timeline, a log line) whose step has no
 * hint; a step with one takes `StatusMark focusable={false}`. `neutral` is a
 * muted ring, because a timeline column can't have a hole, so a neutral step
 * takes this glyph even with a hint (`StatusMark` draws nothing for neutral).
 */
function StatusGlyph({
  level,
  label,
  className,
}: {
  level: StatusLevel;
  /** The state's word, the glyph's screen-reader name. */
  label: string;
  className?: string;
}) {
  return (
    <span
      role="img"
      aria-label={label}
      data-slot="status-glyph"
      data-level={level}
      className={cn(glyphBox(level), className)}
    >
      <GlyphDrawing level={level} />
    </span>
  );
}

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
   * its click stays on it, so it never opens the row it sits in, and a tap
   * opens its tooltip.
   */
  focusable?: boolean;
  className?: string;
} & Pick<React.ComponentProps<typeof Tooltip>, 'open' | 'onOpenChange'> &
  /** `bottom` in a header, where nothing is above the mark. */
  Pick<React.ComponentProps<typeof TooltipContent>, 'side'>;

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
  side,
}: StatusMarkProps) {
  if (level === 'neutral') return null;
  return (
    <Tooltip open={open} onOpenChange={onOpenChange} openOnTap={focusable}>
      <TooltipTrigger asChild>
        <span
          role="img"
          aria-label={label}
          tabIndex={focusable ? 0 : undefined}
          data-slot="status-mark"
          data-level={level}
          onClick={focusable ? (event) => event.stopPropagation() : undefined}
          className={cn(
            glyphBox(level),
            focusable && cn('outline-none', focusRing),
            className,
          )}
        >
          <GlyphDrawing level={level} />
        </span>
      </TooltipTrigger>
      <TooltipContent side={side}>{hint ?? label}</TooltipContent>
    </Tooltip>
  );
}

type StatusTagProps = {
  level: StatusLevel;
  /** The state's word. A long one truncates: pass a `max-w-*` to cap it. */
  label: string;
  /**
   * The detail behind the word (the reason, since when): the tag becomes a
   * Tooltip trigger holding it.
   */
  hint?: React.ReactNode;
  /**
   * With a hint, the tag is a tab stop with the focus ring, and a tap opens
   * the hint. `false` inside a row that is itself a button or a picker item:
   * the hint opens on hover only, and a tap belongs to the row. No effect
   * without a hint, which leaves the tag no tab stop.
   */
  focusable?: boolean;
  className?: string;
};

/**
 * A status as a tag: on an opened object (an item bar, a panel header, a
 * reader's meta) and on a tile. A Badge of the level's variant with the
 * same icon as the row mark, so the tag teaches the glyph; `progress` is an
 * info tag with a pulsing dot, `neutral` a grey tag with no icon.
 */
function StatusTag({
  level,
  label,
  hint,
  focusable = true,
  className,
}: StatusTagProps) {
  const { badge, tone } = STATUS_LEVELS[level];
  const Icon = tone ? TONE_ICONS[tone] : null;
  const tabStop = hint != null && focusable;
  const tag = (
    <Badge
      variant={badge}
      data-status-level={level}
      tabIndex={tabStop ? 0 : undefined}
      // A tab stop is a control of its own, like a focusable mark: its click
      // stays on it, so it never opens the row it sits in.
      onClick={tabStop ? (event) => event.stopPropagation() : undefined}
      className={cn(
        'max-w-full',
        // focusRing, spelled out: the lint checks a Badge's classes only
        // when they are literal strings.
        tabStop &&
          'focus-visible:ring-ring/50 outline-none focus-visible:ring-3',
        className,
      )}
    >
      {/* Size and tone on the icon too, as in GlyphDrawing: a picker row
          sizes and mutes any svg without a size-* and text-* class of its own. */}
      {tone && Icon ? (
        <Icon
          aria-hidden="true"
          className={cn('size-3 shrink-0', TONE_TEXT[tone])}
        />
      ) : null}
      {level === 'progress' ? (
        <span
          aria-hidden="true"
          className="bg-info size-1.5 shrink-0 animate-pulse rounded-full motion-reduce:animate-none"
        />
      ) : null}
      <span className="truncate">{label}</span>
    </Badge>
  );
  if (hint == null) return tag;
  // A tap opens the hint too, unless the tap belongs to the row around it.
  return (
    <Tooltip openOnTap={focusable}>
      <TooltipTrigger asChild>{tag}</TooltipTrigger>
      <TooltipContent>{hint}</TooltipContent>
    </Tooltip>
  );
}

export { StatusGlyph, StatusMark, StatusTag };
export type { StatusMarkProps, StatusTagProps };
