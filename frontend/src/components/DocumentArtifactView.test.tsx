import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type { DocumentArtifact } from './artifactViewUtils';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const renderMermaidDiagramMock = vi.hoisted(() => vi.fn());

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('react-redux', () => ({ useSelector: () => null }));
vi.mock('../api/services/userService', () => ({ default: {} }));
vi.mock('./MarkdownPreview', () => ({ default: () => null }));
vi.mock('./mermaidSecurity', () => ({
  renderMermaidDiagram: renderMermaidDiagramMock,
}));

import DocumentArtifactView from './DocumentArtifactView';

const diagram: DocumentArtifact = {
  id: 'a1',
  kind: 'mermaid',
  title: 'Flow',
  current_version: 1,
  versions: [],
  spec: { source: 'flowchart LR\nA --> B' },
};

describe('DocumentArtifactView', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    localStorage.setItem('selectedTheme', 'Dark');
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    localStorage.removeItem('selectedTheme');
  });

  it('draws a saved diagram light in a dark app: its page is white', async () => {
    renderMermaidDiagramMock.mockResolvedValue({ svg: '<iframe></iframe>' });
    await act(async () => {
      root.render(
        <DocumentArtifactView artifact={diagram} onRefresh={() => undefined} />,
      );
    });
    expect(renderMermaidDiagramMock).toHaveBeenCalledWith(
      expect.objectContaining({ isDarkTheme: false, securityLevel: 'sandbox' }),
    );
    expect(container.querySelector('iframe')?.srcdoc).toContain(
      'background:#fff',
    );
  });
});
