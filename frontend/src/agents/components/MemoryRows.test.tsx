import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import type { MemoryConfig } from '../types';
import MemoryRows from './MemoryRows';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const KEYS = [
  'update_after_conversation',
  'save_before_compression',
  'search',
] as const;

describe('MemoryRows', () => {
  let container: HTMLDivElement;
  let root: Root;
  const onChange = vi.fn();
  beforeEach(() => {
    onChange.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const render = (value?: Partial<MemoryConfig>, hasMemoryTool = true) =>
    act(() =>
      root.render(
        <MemoryRows
          value={value}
          hasMemoryTool={hasMemoryTool}
          onChange={onChange}
        />,
      ),
    );
  const control = (key: string) =>
    container.querySelector<HTMLButtonElement>(
      `[data-memory-switch="${key}"] [role="switch"]`,
    )!;

  it('shows the defaults for an agent that never saved them', () => {
    render();
    expect(
      KEYS.map((key) => control(key).getAttribute('aria-checked')),
    ).toEqual(['false', 'false', 'true']);
  });

  it.each(KEYS)('changes %s and leaves the other two as they are', (key) => {
    const value = {
      update_after_conversation: true,
      save_before_compression: false,
      search: false,
    };
    render(value);
    act(() => control(key).click());
    expect(onChange).toHaveBeenCalledExactlyOnceWith({
      ...value,
      [key]: !value[key],
    });
  });

  it('says it needs the Memory tool, only while the agent has none', () => {
    render({}, false);
    expect(container.textContent).toContain('memory.needsTool');
    render({}, true);
    expect(container.textContent).not.toContain('memory.needsTool');
  });
});
