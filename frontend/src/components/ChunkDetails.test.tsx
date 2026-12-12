import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import ChunkDetails from './ChunkDetails';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('ChunkDetails', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (
    metadata: Record<string, unknown>,
    onOpenDocument = vi.fn(),
  ) => {
    await act(async () => {
      root.render(
        <ChunkDetails
          metadata={metadata}
          open
          onOpenChange={() => {}}
          onOpenDocument={onOpenDocument}
          sourceName="Contracts"
        />,
      );
    });
    return Array.from(container.querySelectorAll('dt')).map((dt) => [
      dt.textContent,
      dt.nextElementSibling?.textContent,
    ]);
  };

  it("names no document, and no title from the source's name, for a chunk added outside any file", async () => {
    // A flat source's add sends the source's own name as `source`.
    expect(
      await render({
        chunk_origin: 'manual',
        source: 'Contracts',
        title: 'Note',
      }),
    ).toEqual([['settings.sources.chunkDetails.title', 'Note']]);
    expect(container.querySelector('dd button')).toBeNull();
  });

  it('draws nothing for a chunk added outside any file with no title', async () => {
    await render({ chunk_origin: 'manual', source: 'Contracts' });
    expect(container.querySelector('[data-testid="chunk-details"]')).toBeNull();
  });

  it('still opens the file a chunk added by hand names', async () => {
    const onOpenDocument = vi.fn();
    await render(
      { chunk_origin: 'manual', source: 'a/b.md', path: 'a/b.md' },
      onOpenDocument,
    );
    await act(async () =>
      container.querySelector<HTMLButtonElement>('dd button')!.click(),
    );
    expect(onOpenDocument).toHaveBeenCalledWith({
      path: 'a/b.md',
      docId: undefined,
    });
  });

  it("keeps an indexed chunk whose source is the source's name", async () => {
    // Only a chunk added by hand reads the source's name as "no file".
    expect(await render({ source: 'Contracts' })).toContainEqual([
      'settings.sources.chunkDetails.document',
      'Contracts',
    ]);
  });
});
