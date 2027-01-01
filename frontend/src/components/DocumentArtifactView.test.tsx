import { act, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import type { DocumentArtifact } from './artifactViewUtils';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const renderMermaidDiagramMock = vi.hoisted(() => vi.fn());

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('react-redux', () => ({ useSelector: () => null }));
vi.mock('../api/services/userService', () => ({ default: {} }));
vi.mock('../api/client', () => ({ baseURL: 'https://api.example' }));
vi.mock('./mermaidSecurity', () => ({
  renderMermaidDiagram: renderMermaidDiagramMock,
}));

// A new release has taken this part of the app away.
vi.mock('../filePreview/FilePreview', () => {
  throw new Error('gone');
});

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
    const svg = '<body><svg><text>café</text></svg></body>';
    const bytes = btoa(String.fromCharCode(...new TextEncoder().encode(svg)));
    renderMermaidDiagramMock.mockResolvedValue({
      svg: `<iframe src="data:text/html;charset=UTF-8;base64,${bytes}" sandbox=""></iframe>`,
    });
    await act(async () => {
      root.render(
        <DocumentArtifactView artifact={diagram} onRefresh={() => undefined} />,
      );
    });
    expect(renderMermaidDiagramMock).toHaveBeenCalledWith(
      expect.objectContaining({ isDarkTheme: false, securityLevel: 'sandbox' }),
    );
    const frame = container.querySelector('iframe')!;
    expect(frame.src).toBe('https://api.example/api/file-viewer?mode=document');
    expect(frame.getAttribute('sandbox')).toBe('allow-scripts');
    expect(frame.hasAttribute('srcdoc')).toBe(false);
    const send = vi.fn();
    vi.spyOn(frame, 'contentWindow', 'get').mockReturnValue({
      postMessage: send,
    } as unknown as Window);
    const ready = (source: Window) =>
      window.dispatchEvent(
        new MessageEvent('message', {
          source,
          data: { documentPreview: 1, type: 'frame' },
        }),
      );
    ready(window);
    expect(send).not.toHaveBeenCalled();
    ready(frame.contentWindow!);
    ready(frame.contentWindow!);
    expect(send).toHaveBeenCalledTimes(1);
    expect(send).toHaveBeenCalledWith({ type: 'start', html: svg }, '*');
  });

  it('keeps the diagram source when Mermaid cannot supply its document', async () => {
    renderMermaidDiagramMock.mockResolvedValue({ svg: '<iframe></iframe>' });
    await act(async () => {
      root.render(
        <DocumentArtifactView artifact={diagram} onRefresh={() => undefined} />,
      );
    });
    expect(container.querySelector('iframe')).toBeNull();
    expect(container.textContent).toContain('flowchart LR');
  });

  it('shows the card when the preview itself cannot be loaded', async () => {
    const version = {
      version: 1,
      filename: 'plan.docx',
      mime_type: null,
      size: 10,
      sha256: null,
      preview_text: null,
      produced_by: null,
      created_at: null,
    };
    const renderPanel = vi.fn((body: ReactNode) => body);
    await act(async () => {
      root.render(
        <DocumentArtifactView
          artifact={{ ...diagram, kind: 'document', versions: [version] }}
          onRefresh={() => undefined}
          renderPanel={renderPanel}
        />,
      );
    });
    await vi.waitFor(() =>
      expect(container.textContent).toContain(
        'components.artifact.file.failed',
      ),
    );
    expect(renderPanel).toHaveBeenLastCalledWith(
      expect.anything(),
      expect.anything(),
      expect.anything(),
      expect.objectContaining({ isEdgeToEdge: false, canDiffer: false }),
    );
  });
});
