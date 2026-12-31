import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';

import ToolCallCard from './ToolCallCard';

/** The card's header row: the title, the meta and the state. */
const header = (html: string): Element => {
  const root = document.createElement('div');
  root.innerHTML = html;
  return root.firstElementChild!.firstElementChild!;
};

describe('ToolCallCard header', () => {
  it('renders no meta span when there is no meta, and keeps the state at the end', () => {
    const row = header(
      renderToStaticMarkup(
        <ToolCallCard
          title="Approve rate exception"
          state={<span>Needs your answer</span>}
          actions={null}
        />,
      ),
    );
    // Title and state only: no empty span costs the title a gap.
    expect(row.children).toHaveLength(2);
    expect(row.children[1].className).toContain('ml-auto');
  });

  it('keeps a duration readable when the status wraps', () => {
    const row = header(
      renderToStaticMarkup(
        <ToolCallCard
          wrapHeader
          title="Running code"
          meta="1m 15s"
          state="Waiting for device"
          actions={null}
        />,
      ),
    );
    expect(row.className).toContain('flex-wrap');
    expect(row.children[1].className).toContain('shrink-0');
    expect(row.children[2].textContent).toBe('Waiting for device');
  });

  it('puts the meta between the title and the state', () => {
    const row = header(
      renderToStaticMarkup(
        <ToolCallCard
          title="GitHub · Create issue"
          meta={<span>{'{"title": "Bug"}'}</span>}
          state={<span>Approval</span>}
          actions={null}
        />,
      ),
    );
    expect(row.children).toHaveLength(3);
    expect(row.children[1].className).toContain('flex-1');
    expect(row.children[1].textContent).toBe('{"title": "Bug"}');
  });
});
