import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import { TimePicker } from './time-picker';

function render(minutesOnly = false): HTMLElement {
  const host = document.createElement('div');
  host.innerHTML = renderToStaticMarkup(
    <TimePicker
      value="09:30"
      onChange={() => undefined}
      ariaLabel="Run at"
      minutesOnly={minutesOnly}
    />,
  );
  return host;
}

describe('TimePicker', () => {
  it('marks its group with data-slot', () => {
    const group = render().querySelector('[data-slot="time-picker"]')!;
    expect(group.getAttribute('role')).toBe('group');
    expect(group.getAttribute('aria-label')).toBe('Run at');
  });

  it('uses the 38px field SelectTrigger wide enough for two 16px digits on phones (76px)', () => {
    const triggers = Array.from(
      render().querySelectorAll('[data-slot="select-trigger"]'),
    );
    expect(triggers).toHaveLength(2);
    for (const trigger of triggers) {
      expect(trigger.getAttribute('data-size')).toBe('field');
      const classes = trigger.getAttribute('class')!.split(' ');
      expect(classes).toContain('h-9.5');
      expect(classes).not.toContain('h-9');
      expect(classes).toContain('w-19');
      expect(classes).not.toContain('w-[4.25rem]');
    }
  });

  it('shows only the minutes, after the ":", when minutesOnly is set', () => {
    const host = render(true);
    const triggers = Array.from(
      host.querySelectorAll('[data-slot="select-trigger"]'),
    );
    expect(triggers).toHaveLength(1);
    expect(triggers[0].getAttribute('aria-label')).toBe('Run at minutes');
    expect(triggers[0].textContent).toContain('30');
    expect(host.textContent).toContain(':');
  });
});
