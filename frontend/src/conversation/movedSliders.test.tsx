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
const show = (visualId: string, ...results: string[]) =>
  act(() =>
    sliders.report.show(
      visualId,
      results.map((value) => ({
        visual: visualId,
        label: 'fee',
        value,
        result: true,
      })),
    ),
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

it('follows a slider that a button set, once the reader had moved it', () => {
  const follow = (slider: number, value: string) =>
    act(() =>
      sliders.report.follow({
        visualId: 'a',
        slider,
        value: { visual: 'a', label: `slider ${slider}`, value },
      }),
    );
  follow(1, '4');
  expect(shown()).toEqual([]);
  move('a', 1, '5');
  follow(1, '6');
  follow(2, '7');
  expect(shown()).toEqual([['a', 'slider 1', '6']]);
  act(() => sliders.clear());
  follow(1, '7');
  expect(shown()).toEqual([]);
});

it('keeps the last results of a visual with a moved slider, after the sliders', () => {
  show('a', '1');
  expect(shown()).toEqual([]);
  move('a', 1, '5');
  show('a', '1', '2');
  show('b', '3');
  move('b', 1, '6');
  show('b', '4');
  show('a', '9');
  move('a', 2, '7');
  expect(shown()).toEqual([
    ['a', 'slider 1', '5'],
    ['b', 'slider 1', '6'],
    ['a', 'slider 2', '7'],
    ['b', 'fee', '4'],
    ['a', 'fee', '9'],
  ]);
  show('a');
  expect(shown()).toHaveLength(4);
});

it('takes ten results at most, besides ten sliders', () => {
  for (let slider = 0; slider < 20; slider++) move('a', slider, '1');
  move('b', 1, '1');
  show('b', '1');
  expect(shown()).toHaveLength(10);
  show('a', ...'x'.repeat(5000));
  expect(shown()).toHaveLength(20);
});

it('forgets a visual that is gone, or all of them', () => {
  move('a', 1, '5');
  show('a', '1');
  move('b', 1, '6');
  act(() => sliders.report.drop('a'));
  expect(shown()).toEqual([['b', 'slider 1', '6']]);
  act(() => sliders.clear());
  expect(shown()).toEqual([]);
  show('b', '1');
  expect(shown()).toEqual([]);
});

it('brings back what a question took that was not sent', () => {
  move('a', 1, '5');
  show('a', '1');
  const before = shown();
  act(() => void sliders.take());
  expect(shown()).toEqual([]);
  act(() => sliders.restore());
  expect(shown()).toEqual(before);
});

it('keeps what was moved since over what an unsent question took', () => {
  move('a', 1, '5');
  act(() => void sliders.take());
  move('a', 1, '6');
  act(() => sliders.restore());
  expect(shown()).toEqual([['a', 'slider 1', '6']]);
});

it.each([
  ['the reader took away', () => sliders.clear()],
  ['a visual that is gone had', () => sliders.report.drop('a')],
])('does not bring back what %s since', (_, forget) => {
  move('a', 1, '5');
  act(() => void sliders.take());
  act(forget);
  act(() => sliders.restore());
  expect(shown()).toEqual([]);
});
