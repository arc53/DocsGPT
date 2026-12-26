import { createContext, useCallback, useMemo, useState } from 'react';

import type { SliderValue } from './conversationModels';

/** As many as the server takes with one question. */
const MAX_VALUES = 10;

type MovedSlider = { visualId: string; slider: number; value: SliderValue };
type SliderReport = {
  move: (moved: MovedSlider) => void;
  /** Forgets what was moved in a visual that is gone or starts again. */
  drop: (visualId: string) => void;
};

/**
 * Takes the sliders the reader moves in the chat's visuals. Only a chat whose
 * next question can take them along has it.
 */
export const MovedSlidersContext = createContext<SliderReport | null>(null);

/** The sliders moved since the last question, for the next one. */
export function useMovedSliders() {
  const [moved, setMoved] = useState<MovedSlider[]>([]);
  const report = useMemo<SliderReport>(
    () => ({
      move: (slider) =>
        setMoved((known) => {
          const isSame = (other: MovedSlider) =>
            other.visualId === slider.visualId &&
            other.slider === slider.slider;
          if (known.some(isSame))
            return known.map((other) => (isSame(other) ? slider : other));
          return known.length < MAX_VALUES ? [...known, slider] : known;
        }),
      drop: (visualId) =>
        setMoved((known) =>
          known.some((slider) => slider.visualId === visualId)
            ? known.filter((slider) => slider.visualId !== visualId)
            : known,
        ),
    }),
    [],
  );
  const values = useMemo(() => moved.map(({ value }) => value), [moved]);
  const clear = useCallback(() => setMoved([]), []);
  /** The values for the question that is sent now; the next one starts anew. */
  const take = useCallback(() => {
    clear();
    return values.length ? values : undefined;
  }, [values, clear]);
  return { values, report, clear, take };
}
