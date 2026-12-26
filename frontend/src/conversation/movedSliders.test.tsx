import { act } from 'react';
import { createRoot } from 'react-dom/client';

import { useMovedSliders } from './movedSliders';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let sliders: ReturnType<typeof useMovedSliders>;
const root = createRoot(document.createElement('div'));
beforeEach(() => act(() => root.render(<Reader key={crypto.randomUUID()} />)));
function Reader() {
  sliders = useMovedSliders();
  return null;
}

const move = (visualId: string, slider: number, value: string) =>
  act(() =>
    sliders.report.move({
      visualId,
      slider,
      value: { visual: visualId, label: `slider ${slider}`, value },
    }),
  );
const shown = () =>
  sliders.values.map(({ visual, label, value }) => [visual, label, value]);

it('keeps the last value of each slider, in the order they were moved', () => {
  move('a', 1, '5');
  move('b', 1, '6');
  move('a', 1, '7');
  expect(shown()).toEqual([
    ['a', 'slider 1', '7'],
    ['b', 'slider 1', '6'],
  ]);
});

it('takes ten sliders at most, and still follows those', () => {
  for (let slider = 0; slider < 1000; slider++) move('a', slider, '1');
  expect(shown()).toHaveLength(10);
  move('a', 9, '2');
  expect(shown().at(-1)).toEqual(['a', 'slider 9', '2']);
});

it('forgets a visual that is gone, or all of them', () => {
  move('a', 1, '5');
  move('b', 1, '6');
  act(() => sliders.report.drop('a'));
  expect(shown()).toEqual([['b', 'slider 1', '6']]);
  act(() => sliders.clear());
  expect(shown()).toEqual([]);
});
