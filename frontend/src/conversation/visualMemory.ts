// What the browser remembers about visuals between visits, by the visual's id.
// Only sizes and times, nothing of what a visual shows.

import { MAX_HEIGHT } from './visualMessages';

function store<T>(key: string) {
  return {
    read(): Record<string, T> {
      try {
        return JSON.parse(localStorage.getItem(key) ?? '') ?? {};
      } catch {
        return {};
      }
    },
    write(all: Record<string, T>) {
      try {
        localStorage.setItem(key, JSON.stringify(all));
      } catch {
        // Full or switched off: a visual then starts as if never seen.
      }
    },
  };
}

const MAX_VISUALS = 200;
const MAX_WIDTHS = 4;
const SAME_WIDTH = 8; // px: a scrollbar more or less

const heights = store<Record<string, number>>('visualHeights');

/**
 * The height a visual had last time at the width nearest to `width`. A frame
 * that starts with it doesn't move the text below when the visual is drawn.
 */
export function rememberedHeight(
  id: string,
  width: number,
): number | undefined {
  const [nearest] = Object.entries(heights.read()[id] ?? {}).sort(
    ([a], [b]) => Math.abs(Number(a) - width) - Math.abs(Number(b) - width),
  );
  return nearest && Math.min(MAX_HEIGHT, Number(nearest[1]) || 0);
}

/** Keeps a height for up to 4 widths of the 200 visuals seen last. */
export function rememberHeight(id: string, width: number, height: number) {
  if (!width) return;
  const { [id]: known = {}, ...others } = heights.read();
  const otherWidths = Object.entries(known)
    .filter(([at]) => Math.abs(Number(at) - width) > SAME_WIDTH)
    .slice(1 - MAX_WIDTHS);
  heights.write({
    ...Object.fromEntries(Object.entries(others).slice(1 - MAX_VISUALS)),
    [id]: { ...Object.fromEntries(otherWidths), [Math.round(width)]: height },
  });
}

/**
 * A visual that is running now, or that was when its tab froze: in Firefox and
 * Safari a hang in a frame holds the whole tab, and without this memory the
 * chat would freeze again each time it is opened.
 */
type Run = {
  /** The last sign of life of its tab; none after a clean end. */
  seenAt?: number;
  /** It has not yet run for a few seconds without trouble. */
  early?: boolean;
  /** How often it froze after a good start. */
  freezes?: number;
};

const STALE_MS = 4000; // a fresher sign of life is another open tab
const GOOD_RUN_MS = 60_000;

const runs = store<Run>('visualRuns');

const broke = (run?: Run) =>
  !!run?.seenAt && Date.now() - run.seenAt > STALE_MS;

function changeRun(id: string, change: (run?: Run) => Run | undefined) {
  const { [id]: run, ...others } = runs.read();
  const next = change(run);
  if (next || run) runs.write(next ? { ...others, [id]: next } : others);
}

/** Whether the visual should wait for a click: it froze its tab last time. */
export function frozeLastTime(id: string): boolean {
  const run = runs.read()[id];
  return broke(run) && (!!run.early || !!run.freezes);
}

export function runBegins(id: string) {
  changeRun(id, (run) => ({
    seenAt: Date.now(),
    early: true,
    freezes: (run?.freezes ?? 0) + (broke(run) ? 1 : 0),
  }));
}

/** It has answered for some seconds: one freeze later on is forgiven. */
export function runIsGood(id: string) {
  changeRun(id, (run) => run && { ...run, early: false });
}

/** `lived` is how long it ran; a good long run clears earlier freezes. */
export function runEnds(id: string, lived: number) {
  changeRun(id, (run) =>
    run?.freezes && lived < GOOD_RUN_MS ? { freezes: run.freezes } : undefined,
  );
}

/** The tab of these visuals is alive. Called every second. */
export function runsAreAlive(ids: string[]) {
  const all = runs.read();
  const alive = ids.filter((id) => all[id]?.seenAt);
  if (!alive.length) return;
  for (const id of alive) all[id].seenAt = Date.now();
  runs.write(all);
}
