import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const { panels } = vi.hoisted(() => ({
  panels: [] as { sourceId: string; path: string; open: boolean }[],
}));

vi.mock('./DocumentDetailsPanel', () => ({
  default: (props: { sourceId: string; path: string; open: boolean }) => {
    panels.push({
      sourceId: props.sourceId,
      path: props.path,
      open: props.open,
    });
    return (
      <div data-testid="panel" data-open={String(props.open)}>
        {props.sourceId}:{props.path}
      </div>
    );
  },
}));

import { useDocumentDetails } from './useDocumentDetails';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let openDocument: ((document: { path: string }) => void) | null = null;

function Host({ sourceId }: { sourceId: string }) {
  const details = useDocumentDetails(sourceId);
  openDocument = details.open;
  return <>{details.panel}</>;
}

describe('useDocumentDetails', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    panels.length = 0;
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  it("opens a document's panel in its source", async () => {
    await act(async () => root.render(<Host sourceId="s1" />));
    await act(async () => openDocument!({ path: 'a/report.pdf' }));
    expect(container.textContent).toBe('s1:a/report.pdf');
  });

  it("never shows one source's document under another, nor again on the way back", async () => {
    await act(async () => root.render(<Host sourceId="s1" />));
    await act(async () => openDocument!({ path: 'a/report.pdf' }));
    panels.length = 0;

    await act(async () => root.render(<Host sourceId="s2" />));
    expect(panels.filter((p) => p.sourceId === 's2')).toEqual([]);
    expect(container.textContent).toBe('');

    await act(async () => root.render(<Host sourceId="s1" />));
    expect(container.textContent).toBe('');
  });
});
