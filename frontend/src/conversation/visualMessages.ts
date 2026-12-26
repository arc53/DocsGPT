// Checks for what a visual says. Its own code can send any message, so nothing
// from a frame is used before it went through one of these.

export const MIN_HEIGHT = 24;
export const MAX_HEIGHT = 8000;
const MAX_TEXT = 160;
const MAX_HOST = 60;
const MAX_CSV = 1_000_000;

/**
 * Text from a visual as one short line without control, invisible or direction
 * characters and without web addresses. Still plain text: never render it as
 * markup.
 */
export function cleanText(text: unknown): string {
  const line = String(text)
    .normalize('NFC')
    .replace(/[\p{C}\p{Z}]+/gu, ' ')
    .replace(/(\p{M}{2})\p{M}+/gu, '$1')
    .replace(/\b(?:[a-z][a-z+.-]*:\/\/|www\.)\S*/gi, '(address)')
    .trim();
  return line.length > MAX_TEXT ? `${line.slice(0, MAX_TEXT - 1)}…` : line;
}

// Show nothing, although they are letters, marks or symbols to `\p`.
const INVISIBLE = /[\p{Default_Ignorable_Code_Point}\u2800\ufffc]/gu;

/** Text from a visual as a name of at most `max` characters, all visible. */
export function cleanLabel(text: unknown, max: number): string {
  const characters = [...cleanText(String(text).replace(INVISIBLE, ''))];
  return characters.length > max
    ? `${characters.slice(0, max - 1).join('')}…`
    : characters.join('');
}

const MAX_LABEL = 40;
// A number as people write it, with a short unit before or after it. The
// server checks the same (`docsgpt/visuals/sliders.py`).
const SHOWN_NUMBER = /^[^\p{Nd}:]{0,4}\d[\d.,'’ ]{0,20}[^\p{Nd}:]{0,8}$/u;
const digitsOf = (text: string) => text.replace(/\D/g, '');

/**
 * A slider the visual says the reader moved, or null. Its value is the number
 * as the visual shows it, or the slider's own when that is another number.
 */
export function checkedSlider(
  message: Record<string, unknown>,
): { slider: number; label: string; value: string } | null {
  const { slider, value } = message;
  if (!Number.isInteger(slider) || !Number.isFinite(value)) return null;
  const label = cleanLabel(message.label ?? '', MAX_LABEL);
  const own = String(value);
  const shown = cleanLabel(message.shown ?? '', MAX_LABEL);
  const text = [shown, own].find(
    (number) => SHOWN_NUMBER.test(number) && digitsOf(number) === digitsOf(own),
  );
  return label && text
    ? { slider: slider as number, label, value: text }
    : null;
}

/**
 * A host name and nothing else, or ''. The end of a host name says whose it is,
 * so a long one loses its start.
 */
export function cleanHost(host: unknown): string {
  const name = String(host);
  if (!/^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$/i.test(name)) return '';
  return name.length > MAX_HOST ? `…${name.slice(1 - MAX_HOST)}` : name;
}

// The start of a cell, then a character that makes a spreadsheet run it. A cell
// that is a signed number and nothing else may keep its sign; in quotes only the
// last quote ends it.
const SIGNED = '[+-][\\d., \\u00a0\\u202f]*%?';
const CELL_END = '(?:[,;\\r\\n]|$)';
const FORMULA_START = new RegExp(
  `((?:^|[,;\\t\\n\\r])(?:"[^\\S\\t\\n\\r]*(?!${SIGNED}"${CELL_END})|[^\\S\\t\\n\\r]*(?!${SIGNED}${CELL_END})))([=@＝＠＋－+-])`,
  'g',
);

/** What a chart answered to an export, or null when it isn't such a file. */
export function checkedExport(
  format: 'csv' | 'png',
  data: unknown,
): string | null {
  if (typeof data !== 'string' || !data) return null;
  if (format === 'png')
    return /^data:image\/png;base64,iVBORw0KGgo[A-Za-z0-9+/]+=*$/.test(data)
      ? data
      : null;
  return data.length > MAX_CSV ? null : data.replace(FORMULA_START, "$1'$2");
}

const MAX_RISES = 60;
const MAX_TURNS = 30;
const MAX_TURNS_IN_A_SECOND = 4;

/**
 * Follows the height a visual reports. A page that takes its size from the
 * frame would shake the chat or grow for ever, so the height stays fixed once
 * it changed direction 4 times in a second, 30 times without a press in the
 * visual, or grew 60 times in a row.
 */
export function followHeight() {
  let previous: number | undefined;
  let held: number | undefined;
  let direction = 0;
  let recentTurns: number[] = [];
  let turns = 0;
  let rises = 0;
  let last = 0;
  return {
    /** The height to use for the one reported at `at` (milliseconds). */
    next(reported: number, at: number): number {
      if (held !== undefined) return held;
      const height = Math.min(
        MAX_HEIGHT,
        Math.max(MIN_HEIGHT, Math.ceil(reported)),
      );
      const change = Math.sign(height - (previous ?? height));
      if (change && change === -direction) {
        turns += 1;
        recentTurns = [...recentTurns.filter((turn) => at - turn < 1000), at];
        if (recentTurns.length >= MAX_TURNS_IN_A_SECOND || turns > MAX_TURNS)
          held = Math.max(height, previous ?? 0);
      }
      rises = change > 0 && at - last < 100 ? rises + 1 : 0;
      if (rises > MAX_RISES) held = height;
      last = at;
      if (change) direction = change;
      previous = height;
      return held ?? height;
    },
    /** The reader pressed something, so changes of height are expected. */
    pressed() {
      turns = 0;
    },
  };
}
