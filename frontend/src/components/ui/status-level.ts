import {
  CircleAlert,
  CircleCheck,
  Info,
  TriangleAlert,
  type LucideIcon,
} from 'lucide-react';

/**
 * How much a state asks of the reader (DESIGN.md › Status marks). One level
 * picks the colour and the icon; the surface picks the form: an icon in a
 * row (`StatusMark`), a tag on an opened object or a tile (`StatusTag`), a
 * sentence in an `Alert`.
 *
 * - `danger`: a known failure (failed, timed out, couldn't index), paused
 *   itself after failures, or blocked from use (a deactivated user, a
 *   control that is on but can't run).
 * - `warning`: needs you, degraded (couldn't fetch 5+ times, partly
 *   indexed), missed, or an unknown outcome (a job `lost`, shown as
 *   Interrupted: it may or may not have finished).
 * - `progress`: running, indexing, pending, waiting on someone else.
 * - `info`: worth knowing, nothing to do yet (a fetch that failed 1–4 times).
 * - `success`: done; shown only where a list mixes states.
 * - `neutral`: a person's choice, no problem (paused by you, skipped, draft).
 *
 * Who acts decides between `warning` and `progress`: waiting for you is
 * warning, waiting on someone else is progress.
 */
export type StatusLevel =
  'danger' | 'warning' | 'progress' | 'info' | 'success' | 'neutral';

/** The four tones a status colours with: Alert's variants, Badge's status variants. */
export type StatusTone = 'destructive' | 'warning' | 'info' | 'success';

/**
 * The glyph of each tone. Alert draws it for its variant, and a status mark
 * and its tag draw it for their level, so a row's icon, its tag and its page
 * Alert always match.
 */
export const TONE_ICONS: Record<StatusTone, LucideIcon> = {
  destructive: CircleAlert,
  warning: TriangleAlert,
  info: Info,
  success: CircleCheck,
};

/** The text colour of each tone (literal classes, so Tailwind sees them). */
export const TONE_TEXT: Record<StatusTone, string> = {
  destructive: 'text-destructive',
  warning: 'text-warning',
  info: 'text-info',
  success: 'text-success',
};

interface StatusLevelStyle {
  /** The Badge variant of the level's tag. */
  badge: StatusTone | 'neutral';
  /** The tone of its icon and Alert; none for in progress and neutral. */
  tone: StatusTone | null;
}

/** Each level's tag variant and icon tone. */
export const STATUS_LEVELS: Record<StatusLevel, StatusLevelStyle> = {
  danger: { badge: 'destructive', tone: 'destructive' },
  warning: { badge: 'warning', tone: 'warning' },
  // Progress is not a notice: a spinner in rows, an info tag once opened.
  progress: { badge: 'info', tone: null },
  info: { badge: 'info', tone: 'info' },
  success: { badge: 'success', tone: 'success' },
  neutral: { badge: 'neutral', tone: null },
};

/** Most urgent first: a row in several states shows the first one. */
export const STATUS_LEVEL_ORDER: readonly StatusLevel[] = [
  'danger',
  'warning',
  'progress',
  'info',
  'success',
  'neutral',
];

/**
 * The level a row or a container shows: the worst of its states (a folder
 * carries its worst child's).
 *
 * @param levels The states, in any order.
 * @returns The most urgent level, or null for none.
 */
export function worstStatus(levels: Iterable<StatusLevel>): StatusLevel | null {
  let worst: number | null = null;
  for (const level of levels) {
    const rank = STATUS_LEVEL_ORDER.indexOf(level);
    if (worst === null || rank < worst) worst = rank;
  }
  return worst === null ? null : STATUS_LEVEL_ORDER[worst];
}
