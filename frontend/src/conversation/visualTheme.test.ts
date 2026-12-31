import css from '../index.css?raw';
import { visualTheme } from './visualTheme';

const block = (selector: string) => {
  const start = css.indexOf(`\n${selector} {`);
  return css.slice(start, css.indexOf('\n}', start) + 2);
};

beforeAll(() => {
  const style = document.createElement('style');
  // The last rule: happy-dom doesn't inherit variables from the root.
  style.textContent = `${block(':root,\n.light')}
    ${block('.dark')}
    .light, .dark { --font-sans: Inter; --font-mono: monospace; --radius: 1px; }`;
  document.head.append(style);
});
afterEach(() => document.body.classList.remove('dark'));

it('has a value for every variable in both themes', () => {
  for (const scheme of ['light', 'dark'] as const) {
    const theme = visualTheme(scheme);
    expect(theme.scheme).toBe(scheme);
    const empty = Object.keys(theme.vars).filter((name) => !theme.vars[name]);
    expect(empty).toEqual([]);
  }
});

it('gives either theme whichever is on screen', () => {
  const light = visualTheme('light');
  const dark = visualTheme('dark');
  expect(light.vars['--background']).toBe('#ffffff');
  expect(dark.vars['--background']).toBe('#222327');
  document.body.classList.add('dark');
  expect(visualTheme('light')).toEqual(light);
  expect(visualTheme('dark')).toEqual(dark);
});

it('gives names a model would use the meaning it expects', () => {
  const { vars } = visualTheme('light');
  expect(vars['--accent']).toBe(vars['--primary']);
  expect(vars['--hover']).toBe('#ececec');
});
