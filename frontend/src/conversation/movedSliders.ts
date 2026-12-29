import { createContext, useCallback, useMemo, useRef, useState } from 'react';

import type { SliderValue } from './conversationModels';

/** As many sliders, and as many results, as the server takes with a question. */
const MAX_VALUES = 10;

type MovedSlider = { visualId: string; slider: number; value: SliderValue };
/** A slider, or a result that its visual showed. */
type Known = Omit<MovedSlider, 'slider'> & { slider?: number };
type SliderReport = {
  move: (moved: MovedSlider) => void;
  /** Takes the new value of a slider that was moved before. */
  follow: (slider: MovedSlider) => void;
  /** Takes all the results a visual shows now, if a slider of it was moved. */
  show: (visualId: string, results: SliderValue[]) => void;
  /** Forgets what was moved in a visual that is gone or starts again. */
  drop: (visualId: string) => void;
};

/**
 * Takes the sliders the reader moves in the chat's visuals. Only a chat whose
 * next question can take them along has it.
 */
export const MovedSlidersContext = createContext<SliderReport | null>(null);

const slidersIn = (known: Known[]) =>
  known.filter(({ value }) => !value.result);
const resultsIn = (known: Known[]) => known.filter(({ value }) => value.result);

/** The sliders moved since the last question and their results, for the next. */
export function useMovedSliders() {
  const [known, setKnown] = useState<Known[]>([]);
  /** What the last question took, until it is known to be sent. */
  const taken = useRef<Known[]>([]);
  const report = useMemo<SliderReport>(() => {
    const change = (slider: MovedSlider, isMoved: boolean) =>
      setKnown((known) => {
        const isSame = (other: Known) =>
          other.visualId === slider.visualId && other.slider === slider.slider;
        if (known.some(isSame))
          return known.map((other) => (isSame(other) ? slider : other));
        return isMoved && slidersIn(known).length < MAX_VALUES
          ? [...known, slider]
          : known;
      });
    const isOf = (visualId: string) => (item: Known) =>
      item.visualId === visualId;
    return {
      move: (slider) => change(slider, true),
      follow: (slider) => change(slider, false),
      show: (visualId, results) =>
        setKnown((known) => {
          if (!known.some(isOf(visualId))) return known;
          const others = resultsIn(known).filter(
            (result) => !isOf(visualId)(result),
          );
          return [
            ...slidersIn(known),
            ...others,
            ...results.map((value) => ({ visualId, value })),
          ];
        }),
      drop: (visualId) => {
        const isOther = (item: Known) => !isOf(visualId)(item);
        taken.current = taken.current.filter(isOther);
        setKnown((known) =>
          known.every(isOther) ? known : known.filter(isOther),
        );
      },
    };
  }, []);
  const values = useMemo(
    () =>
      [...slidersIn(known), ...resultsIn(known).slice(0, MAX_VALUES)].map(
        ({ value }) => value,
      ),
    [known],
  );
  const clear = useCallback(() => {
    taken.current = [];
    setKnown([]);
  }, []);
  /** The values for the question that is sent now; the next one starts anew. */
  const take = useCallback(() => {
    clear();
    taken.current = known;
    return values.length ? values : undefined;
  }, [known, values, clear]);
  /** Has them back when that question was refused, unless more was moved. */
  const restore = useCallback(
    () => setKnown((known) => (known.length ? known : taken.current)),
    [],
  );
  return { values, report, clear, take, restore };
}
