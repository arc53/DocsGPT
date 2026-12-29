/** Design tokens a visual gets under their own names (`src/index.css`). */
const TOKENS = [
  'font-sans',
  'font-mono',
  'radius',
  'background',
  'foreground',
  'card',
  'popover',
  'popover-foreground',
  'primary',
  'primary-foreground',
  'secondary',
  'secondary-foreground',
  'link',
  'muted',
  'muted-foreground',
  'border',
  'ring',
  'success',
  'warning',
  'destructive',
  'destructive-text',
  'info',
  'chart-1',
  'chart-2',
  'chart-3',
  'chart-4',
  'chart-5',
  'chart-6',
  'chart-7',
  'chart-8',
  'chart-other',
  'chart-quiet',
];

/** Names in a visual whose token has another name in the app. */
const RENAMED = {
  // Models write `--accent` for the brand colour; in the app it is a grey.
  accent: 'primary',
  'accent-foreground': 'primary-foreground',
  hover: 'accent',
};

export type VisualTheme = {
  scheme: 'light' | 'dark';
  /** CSS variables by name, for example `--chart-1`. */
  vars: Record<string, string>;
};

/** The app's colours and fonts as a visual gets them, whichever theme is on. */
export function visualTheme(scheme: VisualTheme['scheme']): VisualTheme {
  // The classes `light` and `dark` set all tokens for what is inside them.
  const probe = document.createElement('div');
  probe.className = scheme;
  probe.hidden = true;
  document.body.append(probe);
  const css = getComputedStyle(probe);
  const token = (name: string) => css.getPropertyValue(`--${name}`).trim();
  const vars: Record<string, string> = {};
  for (const name of TOKENS) vars[`--${name}`] = token(name);
  for (const [name, from] of Object.entries(RENAMED))
    vars[`--${name}`] = token(from);
  probe.remove();
  return { scheme, vars };
}
