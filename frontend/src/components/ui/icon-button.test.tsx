import type React from 'react';
import { Copy } from 'lucide-react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { IconButton } from './icon-button';
import { TooltipProvider } from './tooltip';

describe('IconButton', () => {
  it('names the button with its label and hides the icon', () => {
    const html = renderToStaticMarkup(
      <IconButton
        label="Copy"
        icon={Copy}
        variant="ghost-muted"
        size="icon-sm"
      />,
    );
    expect(html).toContain('aria-label="Copy"');
    expect(html).toContain('aria-hidden="true"');
    expect(html).toContain('data-slot="tooltip-trigger"');
    expect(html).toContain('size-8');
  });

  it('never sets a native title, even with a hint', () => {
    const html = renderToStaticMarkup(
      <IconButton label="Undo" hint="Undo (Ctrl+Z)" icon={Copy} />,
    );
    expect(html).not.toContain('title=');
    expect(html).toContain('aria-label="Undo"');
  });

  it('defaults to a 36px round icon button', () => {
    const html = renderToStaticMarkup(<IconButton label="Copy" icon={Copy} />);
    expect(html).toContain('size-9');
    expect(html).toContain('rounded-full');
    expect(html).toContain('data-shape="pill"');
    expect(html).toContain('type="button"');
  });

  it('renders children in place of the icon', () => {
    const html = renderToStaticMarkup(
      <IconButton label="Send">
        <svg data-testid="custom" />
      </IconButton>,
    );
    expect(html).toContain('data-testid="custom"');
  });

  it('works inside an app-level provider', () => {
    const html = renderToStaticMarkup(
      <TooltipProvider>
        <IconButton label="Copy" icon={Copy} />
      </TooltipProvider>,
    );
    expect(html).toContain('aria-label="Copy"');
  });
});

describe('IconButton place', () => {
  const parse = (element: React.ReactElement) => {
    const host = document.createElement('div');
    host.innerHTML = renderToStaticMarkup(element);
    return host.querySelector('button')!;
  };

  it.each([
    // [place, variant, size, shape]
    ['chrome', 'ghost-muted', 'icon', 'pill'],
    ['chrome', 'outline', 'icon-field', 'pill'],
    ['chrome', 'default', 'icon-field', 'pill'],
    ['row', 'ghost-muted', 'icon-sm', 'pill'],
    ['row', 'ghost-destructive', 'icon-sm', 'pill'],
    ['row', 'outline', 'icon-sm', 'pill'],
    ['row', 'default', 'icon-sm', 'pill'],
    ['form', 'ghost', 'icon', 'pill'],
    ['form', 'outline', 'icon-field', 'default'],
    ['form', 'destructive', 'icon-field', 'default'],
  ] as const)('place="%s" with %s is %s, %s', (place, variant, size, shape) => {
    const button = parse(
      <IconButton place={place} variant={variant} label="Edit" icon={Copy} />,
    );
    expect(button.getAttribute('data-place')).toBe(place);
    expect(button.getAttribute('data-size')).toBe(size);
    expect(button.getAttribute('data-shape')).toBe(shape);
  });

  it('an explicit size or shape wins over the place', () => {
    const button = parse(
      <IconButton
        place="chrome"
        variant="outline"
        size="icon"
        shape="default"
        label="Edit"
        icon={Copy}
      />,
    );
    expect(button.getAttribute('data-size')).toBe('icon');
    expect(button.getAttribute('data-shape')).toBe('default');
    expect(button.getAttribute('data-place')).toBe('chrome');
  });

  it('has no footer place (a footer holds labelled buttons)', () => {
    // A type check only: the element is never rendered.
    // @ts-expect-error place="footer" is not allowed on an IconButton
    const element = <IconButton place="footer" label="Edit" icon={Copy} />;
    expect(element.props.place).toBe('footer');
  });
});

describe('IconButton pressed', () => {
  const parse = (element: React.ReactElement) => {
    const host = document.createElement('div');
    host.innerHTML = renderToStaticMarkup(element);
    return host.querySelector('button')!;
  };

  // The code frame's Code: a toggle, off ghost-muted, on the secondary tint.
  it('is a ghost-muted toggle that says whether it is on', () => {
    const off = parse(
      <IconButton place="row" pressed={false} label="Code" icon={Copy} />,
    );
    expect(off.getAttribute('aria-pressed')).toBe('false');
    expect(off.getAttribute('data-variant')).toBe('ghost-muted');
    expect(off.className).toContain('aria-pressed:bg-secondary');
    const on = parse(
      <IconButton place="row" pressed label="Code" icon={Copy} />,
    );
    expect(on.getAttribute('aria-pressed')).toBe('true');
    expect(on.getAttribute('data-size')).toBe('icon-sm');
  });

  it('is no toggle without pressed', () => {
    const button = parse(<IconButton label="Copy" icon={Copy} />);
    expect(button.hasAttribute('aria-pressed')).toBe(false);
    expect(button.className).not.toContain('aria-pressed:bg-secondary');
  });
});
