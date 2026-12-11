import { describe, expect, it } from 'vitest';

import de from './de.json';
import en from './en.json';
import es from './es.json';
import fr from './fr.json';
import jp from './jp.json';
import ru from './ru.json';
import zhTW from './zh-TW.json';
import zh from './zh.json';

type Tree = { [key: string]: string | Tree };

const LOCALES = { de, en, es, fr, jp, ru, zh, zhTW };

const CHART_KEYS = [
  'chart.downloadPng',
  'chart.errors.dataLengthMismatch',
  'chart.errors.invalidJson',
  'chart.errors.invalidShape',
  'chart.errors.tooLarge',
  'chart.errors.unsupportedType',
  'chart.label',
  'chart.other',
  'chart.series',
];

function valueAt(tree: Tree, path: string): string | undefined {
  const value = path
    .split('.')
    .reduce<string | Tree | undefined>(
      (node, key) => (typeof node === 'string' ? undefined : node?.[key]),
      tree,
    );
  return typeof value === 'string' ? value : undefined;
}

describe('chart locale strings', () => {
  it.each(Object.entries(LOCALES))(
    '%s has every chart string',
    (_name, locale) => {
      const missing = CHART_KEYS.filter((key) => !valueAt(locale as Tree, key));
      expect(missing).toEqual([]);
    },
  );

  it('rejects a string before the end of a translation path', () => {
    const badLocale = { chart: { errors: 'Invalid chart' } };
    expect(valueAt(badLocale, 'chart.errors.invalidJson')).toBeUndefined();
    expect(valueAt(badLocale, 'chart.errors')).toBe('Invalid chart');
  });

  it('leaves the series label with its count placeholder', () => {
    expect(valueAt(en as Tree, 'chart.series')).toContain('{{number}}');
  });
});
