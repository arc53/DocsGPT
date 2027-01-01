import css from '../index.css?raw';
import { fileTheme } from './fileTheme';

const block = (selector: string) => {
  const start = css.indexOf(`\n${selector} {`);
  return css.slice(start, css.indexOf('\n}', start) + 2);
};

beforeAll(() => {
  const style = document.createElement('style');
  style.textContent = `${block(':root,\n.light')} ${block('.dark')}`;
  document.head.append(style);
});
afterEach(() => document.body.classList.remove('dark'));

it('has every colour in both themes', () => {
  for (const scheme of ['light', 'dark'] as const) {
    const theme = fileTheme(scheme);
    expect(theme.scheme).toBe(scheme);
    expect(Object.values(theme.colors).filter((color) => !color)).toEqual([]);
  }
});

it('gives either theme whichever is on screen', () => {
  const light = fileTheme('light');
  const dark = fileTheme('dark');
  expect(light.colors).toMatchObject({ bg: '#f6f6f6', chrome: '#ffffff' });
  expect(dark.colors).toMatchObject({ bg: '#35363b', chrome: '#222327' });
  document.body.classList.add('dark');
  expect(fileTheme('light')).toEqual(light);
  expect(fileTheme('dark')).toEqual(dark);
});

it('leaves nothing on the page', () => {
  const before = document.body.childElementCount;
  fileTheme('dark');
  expect(document.body.childElementCount).toBe(before);
});
