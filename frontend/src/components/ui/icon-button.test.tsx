import * as React from 'react';
import { Copy } from 'lucide-react';
import { createRoot } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';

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

describe('IconButton closesOnEscape', () => {
  const { act } = React;
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

  const settle = () =>
    act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });

  // Rests the pointer on the button, which opens its tooltip.
  const hover = async (el: HTMLElement) => {
    await act(async () => {
      const event = new MouseEvent('pointermove', { bubbles: true });
      Object.defineProperty(event, 'pointerType', { value: 'mouse' });
      el.dispatchEvent(event);
    });
    await settle();
  };

  const pressEscape = async () => {
    await act(async () => {
      document.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
      );
    });
    await settle();
  };

  const tooltip = () => document.querySelector('[data-slot="tooltip-content"]');

  const mount = async (element: React.ReactElement) => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    await act(async () =>
      root.render(
        <TooltipProvider delayDuration={0}>{element}</TooltipProvider>,
      ),
    );
    return async () => {
      await act(async () => root.unmount());
      host.remove();
    };
  };

  it('clicks the button once when Escape closes its open tooltip', async () => {
    const onClick = vi.fn();
    const unmount = await mount(
      <IconButton label="Close" icon={Copy} closesOnEscape onClick={onClick} />,
    );
    await hover(document.querySelector('button[aria-label="Close"]')!);
    expect(tooltip()).not.toBeNull();
    await pressEscape();
    expect(onClick).toHaveBeenCalledTimes(1);
    expect(tooltip()).toBeNull();
    await unmount();
  });

  it('does nothing on Escape while its tooltip is closed', async () => {
    const onClick = vi.fn();
    const unmount = await mount(
      <IconButton label="Close" icon={Copy} closesOnEscape onClick={onClick} />,
    );
    await pressEscape();
    expect(onClick).not.toHaveBeenCalled();
    await unmount();
  });

  it('only closes the tooltip without it', async () => {
    const onClick = vi.fn();
    const unmount = await mount(
      <IconButton label="Copy" icon={Copy} onClick={onClick} />,
    );
    await hover(document.querySelector('button[aria-label="Copy"]')!);
    expect(tooltip()).not.toBeNull();
    await pressEscape();
    expect(onClick).not.toHaveBeenCalled();
    expect(tooltip()).toBeNull();
    await unmount();
  });

  it('keeps a ref passed to it', async () => {
    const ref = React.createRef<HTMLButtonElement>();
    const unmount = await mount(
      <IconButton label="Close" icon={Copy} closesOnEscape ref={ref} />,
    );
    expect(ref.current?.getAttribute('aria-label')).toBe('Close');
    await unmount();
  });
});
