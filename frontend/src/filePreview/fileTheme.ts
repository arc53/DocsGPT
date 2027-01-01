/** The colours around a file, by the names office-engine has for them. */
const TOKENS = {
  bg: 'muted',
  chrome: 'background',
  border: 'border',
  text: 'foreground',
  muted: 'muted-foreground',
  accent: 'primary',
};

export type FileTheme = {
  scheme: 'light' | 'dark';
  /** What is around the pages. A document keeps its own colours. */
  colors: Record<keyof typeof TOKENS, string>;
};

/** The app's colours as the frame of a file gets them, whichever theme is on. */
export function fileTheme(scheme: FileTheme['scheme']): FileTheme {
  // The classes `light` and `dark` set all tokens for what is inside them.
  const probe = document.createElement('div');
  probe.className = scheme;
  probe.hidden = true;
  document.body.append(probe);
  const css = getComputedStyle(probe);
  const colors = Object.fromEntries(
    Object.entries(TOKENS).map(([name, token]) => [
      name,
      css.getPropertyValue(`--${token}`).trim(),
    ]),
  ) as FileTheme['colors'];
  probe.remove();
  return { scheme, colors };
}
