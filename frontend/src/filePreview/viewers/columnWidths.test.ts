import { describe, expect, it } from 'vitest';

import {
  defaultColumn,
  digitWidth,
  normalFont,
  numberDigit,
  sheetWidths,
  type XmlElement,
} from './columnWidths.js';

const px = (points: number) => (points * 96) / 72;

const el = (
  n: string,
  a: XmlElement['a'] = {},
  c: XmlElement[] = [],
): XmlElement => ({ n, a, c, t: '' });

const font = (name?: string, size?: string) =>
  el('font', {}, [
    ...(size === undefined ? [] : [el('sz', { val: size })]),
    ...(name === undefined ? [] : [el('name', { val: name })]),
  ]);

const styles = (fonts: XmlElement[], ...more: XmlElement[]) =>
  el('styleSheet', {}, [el('fonts', {}, fonts), ...more]);

describe('digitWidth', () => {
  it.each([
    ['Calibri', 11, 7],
    ['Carlito', 11, 7],
    ['Aptos Narrow', 11, 7],
    ['Arial', 10, 7],
    ['Arial', 11, 8],
    ['Arial', 12, 9],
    ['Liberation Sans', 12, 9],
    ['Times New Roman', 12, 8],
    ['Verdana', 10, 8],
    ['Yu Gothic UI', 11, 8],
    // Two pixel fonts of Chinese Excel: a digit is half of the size.
    ['宋体', 11, 8],
    ['SimSun', 12, 8],
  ])('gives Excel’s digit for %s %d', (name, points, digit) => {
    expect(digitWidth(name, px(points))).toBe(digit);
  });

  it('doesn’t care how the name is written', () => {
    expect(digitWidth(' ARIAL ', px(12))).toBe(9);
  });

  it('takes a middling digit for a font it doesn’t know', () => {
    expect(digitWidth('Corporate Sans', px(11))).toBe(8);
    expect(digitWidth('__proto__', px(11))).toBe(8);
    expect(digitWidth('constructor', px(11))).toBe(8);
  });

  it('never goes below the 7 px that office-engine takes', () => {
    expect(digitWidth('Times New Roman', px(8))).toBe(7);
    expect(digitWidth('Arial Narrow', px(1))).toBe(7);
  });

  it('reads a size that can’t be one as 11 pt, and stops at Excel’s largest', () => {
    for (const size of [0, -5, NaN, Infinity]) {
      expect(digitWidth('Arial', size)).toBe(8);
    }
    expect(digitWidth('Arial', 1e9)).toBe(digitWidth('Arial', px(409)));
  });
});

describe('normalFont', () => {
  it('takes the first font when Normal is missing', () => {
    const root = styles([font('Arial', '12'), font('Calibri')]);
    expect(normalFont(root)).toEqual({ index: 0, digit: 9 });
  });

  it('takes the font of the Normal style, wherever it is in the list', () => {
    const root = styles(
      [font('Calibri', '11'), font('Arial', '12')],
      el('cellStyleXfs', {}, [
        el('xf', { fontId: '0' }),
        el('xf', { fontId: '1' }),
      ]),
      el('cellStyles', {}, [
        el('cellStyle', { name: 'Good', builtinId: '26', xfId: '0' }),
        el('cellStyle', { name: 'Normal', builtinId: '0', xfId: '1' }),
      ]),
    );
    expect(normalFont(root)).toEqual({ index: 1, digit: 9 });
  });

  it('falls back to the first font when Normal points nowhere', () => {
    const root = styles(
      [font('Arial', '12')],
      el('cellStyleXfs', {}, [el('xf', { fontId: '7' })]),
      el('cellStyles', {}, [el('cellStyle', { builtinId: '0', xfId: '0' })]),
    );
    expect(normalFont(root)).toEqual({ index: 0, digit: 9 });
  });

  it('reads nothing but a place in the list from a file', () => {
    const root = styles(
      [font('Arial', '12')],
      el('cellStyleXfs', {}, [el('xf', { fontId: 'length' })]),
      el('cellStyles', {}, [el('cellStyle', { builtinId: '0', xfId: 'at' })]),
    );
    expect(normalFont(root)).toEqual({ index: 0, digit: 9 });
    root.c[2].c[0].a.xfId = '0';
    expect(normalFont(root)).toEqual({ index: 0, digit: 9 });
  });

  it('takes Calibri 11 for what a file leaves out', () => {
    expect(normalFont(undefined).digit).toBe(7);
    expect(normalFont(styles([])).digit).toBe(7);
    expect(normalFont(styles([font()])).digit).toBe(7);
    expect(normalFont(styles([font('Arial')])).digit).toBe(8);
    expect(normalFont(styles([font('Arial', 'big')])).digit).toBe(8);
  });
});

describe('defaultColumn', () => {
  it('keeps 64 px for eight digits of Calibri 11', () => {
    expect(defaultColumn(8, 7)).toBe(64);
  });

  // The pairs that XlsxWriter's author measured in Excel.
  it.each([
    [8, 72],
    [9, 80],
    [10, 88],
    [11, 96],
    [12, 104],
    [13, 120],
    [14, 128],
    [15, 136],
  ])('gives Excel’s default column for a digit of %d px', (digit, width) => {
    expect(defaultColumn(8, digit)).toBe(width);
  });
});

describe('sheetWidths', () => {
  it('gives a sheet the digit and the default column of its workbook', () => {
    expect(
      sheetWidths(
        { defaultColW: 64 },
        { converted: false, styles: { digit: 9 } },
      ),
    ).toEqual({ defaultColW: 80, digit: 9 });
  });

  it('leaves a converted file at 7 px, which its widths were written with', () => {
    expect(
      sheetWidths(
        { defaultColW: 64 },
        { converted: true, styles: { digit: 9 } },
      ),
    ).toEqual({ defaultColW: 64, digit: 7 });
  });
});

describe('numberDigit', () => {
  // office-engine makes a number narrower by 7 / (this width).
  const squeeze = (drawn: number, families: string, size?: number) =>
    Math.min(1, 7 / numberDigit(drawn, families, size)!);

  it('makes a number as narrow as a digit is wider than its column’s', () => {
    expect(squeeze(8.155, '"Arial", sans-serif', px(11))).toBeCloseTo(
      8 / 8.155,
    );
  });

  it('reads the size and the family from a CSS font', () => {
    expect(squeeze(8.155, `${px(11)}px "Arial", sans-serif`)).toBeCloseTo(
      8 / 8.155,
    );
    expect(squeeze(9, `italic bold 16px "Arial", sans-serif`)).toBe(1);
  });

  it('changes nothing for Calibri 11', () => {
    expect(numberDigit(7.43, '"Calibri", Carlito, sans-serif', px(11))).toBe(
      7.43,
    );
  });

  it('has nothing to say where nothing was measured', () => {
    expect(numberDigit(undefined, `16px "Arial"`)).toBeUndefined();
  });
});
