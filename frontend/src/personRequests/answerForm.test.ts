import { numberProblem } from './answerForm';

// The same cases as tests/person_requests/test_state.py: the form and the server follow one rule.
describe('numberProblem', () => {
  it.each([
    '1,5',
    '-2,25',
    ',5',
    '0,125',
    '1.5',
    '2.375',
    '1000',
    ' +7 ',
    '12,0',
  ])('takes %s, with a decimal comma or point', (typed) =>
    expect(numberProblem(typed)).toBeNull(),
  );

  it.each(['1,000', '12,500', '-1,000', '1,000,000', '1.000,50', '1,000.50'])(
    'refuses the thousands separator in %s',
    (typed) => expect(numberProblem(typed)).toBe('separator'),
  );

  it.each([
    '0x10',
    'Infinity',
    '-inf',
    'NaN',
    '1e3',
    '1_000',
    '1.2.3',
    '1,',
    '.',
  ])('refuses %s', (typed) => expect(numberProblem(typed)).toBe('invalid'));
});
