import { numberProblem, numberReadAs, readNumber } from './answerForm';

// The same cases as tests/person_requests/test_state.py: the form and the server follow one rule.
describe('numberProblem', () => {
  it.each([
    '1,5',
    '-2,25',
    ',5',
    '0,125',
    '0.125',
    '1.5',
    '2.3750',
    '2,3750',
    '1000',
    ' +7 ',
    '12,0',
  ])('takes %s, with a decimal comma or point', (typed) =>
    expect(numberProblem(typed)).toBeNull(),
  );

  it.each([
    '1,000',
    '12,500',
    '-1,000',
    '1,000,000',
    '1.000,50',
    '1,000.50',
    '1.000',
    '12.500',
    '-1.000',
    '2.375',
    '١,٠٠٠',
    '１,０００',
    '١٢,٥٠٠,٠٠٠',
  ])('refuses the thousands separator in %s', (typed) =>
    expect(numberProblem(typed)).toBe('separator'),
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

// The same cases as test_what_a_number_is_read_as / test_what_is_not_read_as_a_number in test_state.py.
describe('readNumber', () => {
  it.each([
    ['1,5', 1.5],
    ['-2,25', -2.25],
    [',5', 0.5],
    ['0,125', 0.125],
    ['1.5', 1.5],
    ['2.3750', 2.375],
    ['1000', 1000],
    [' +7 ', 7],
    ['12,0', 12],
    ['1.0000', 1],
    ['1.10', 1.1],
    ['007', 7],
    ['-0', 0],
    ['.5', 0.5],
    ['+7', 7],
    ['١٢', 12],
    ['１２', 12],
    ['٠,١٢٥', 0.125],
    ['１,５', 1.5],
    [' 1,5 ', 1.5],
    ['\x1c5\x1f', 5],
  ])('reads %j as %d, as the server does', (typed, number) =>
    expect(readNumber(typed)).toEqual({ value: number }),
  );

  it.each(['﻿5', '1'.repeat(400), '۱٫۵'])(
    'does not read %j as a number, as the server does not',
    (typed) => expect(readNumber(typed)).toEqual({ problem: 'invalid' }),
  );
});

describe('numberReadAs', () => {
  it.each([
    ['1.0000', '1'],
    ['1,5', '1.5'],
    ['.5', '0.5'],
    ['+7', '7'],
    ['007', '7'],
    ['1.10', '1.1'],
    ['１２', '12'],
    ['1'.repeat(30), '111111111111111105501764517888'],
  ])('says %j is read as %s', (typed, shown) =>
    expect(numberReadAs(typed, '.')).toBe(shown),
  );

  it.each(['1000', ' 12 ', '1.5', '-2.25', '', '   '])(
    'says nothing when %j is read as typed',
    (typed) => expect(numberReadAs(typed, '.')).toBeNull(),
  );

  it.each(['lots', '1,000', '1.000', '1e3'])(
    'says nothing for %j, which the form refuses instead',
    (typed) => expect(numberReadAs(typed, '.')).toBeNull(),
  );

  it("writes the value with the language's decimal comma", () => {
    expect(numberReadAs('1,5', ',')).toBeNull();
    expect(numberReadAs('1.5', ',')).toBe('1,5');
    expect(numberReadAs('1.0000', ',')).toBe('1');
    expect(numberReadAs(',5', ',')).toBe('0,5');
  });
});
