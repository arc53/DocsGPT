import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const renderMermaidDiagramMock = vi.hoisted(() => vi.fn());
const downloadBlobMock = vi.hoisted(() => vi.fn());
const isDark = vi.hoisted(() => ({ value: false }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { format?: string }) =>
      opts?.format ? `${key} ${opts.format}` : key,
  }),
}));
vi.mock('react-redux', () => ({ useSelector: () => 'idle' }));
vi.mock('../hooks', () => ({ useDarkTheme: () => [isDark.value] }));
vi.mock('../utils/browserUtils', () => ({ downloadBlob: downloadBlobMock }));
vi.mock('./CopyButton', () => ({ default: () => null }));
vi.mock('./mermaidSecurity', () => ({
  renderMermaidDiagram: renderMermaidDiagramMock,
}));

import MermaidRenderer from './MermaidRenderer';

describe('MermaidRenderer', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    renderMermaidDiagramMock.mockReset();
    downloadBlobMock.mockReset();
    isDark.value = false;
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
  });

  it('keeps its visible host when Mermaid removes its temporary render ID', async () => {
    renderMermaidDiagramMock.mockImplementation(
      async ({ id }: { id: string }) => {
        // Mermaid removes an existing node with the supplied render ID.
        document.getElementById(id)?.remove();
        return { svg: '<svg data-rendered="true"></svg>' };
      },
    );

    await act(async () => {
      root.render(
        <MermaidRenderer code={'flowchart LR\nA --> B'} isLoading={false} />,
      );
    });

    // The diagram host is the only <pre> while the code view is closed.
    expect(container.querySelectorAll('pre')).toHaveLength(1);
    expect(container.querySelector('pre')?.id).toMatch(/^mermaid-/);
    expect(container.querySelector('svg[data-rendered="true"]')).not.toBeNull();
  });

  it('draws a diagram it drew before in its first paint', async () => {
    const code = 'flowchart LR\nReopen --> Drawn';
    renderMermaidDiagramMock.mockResolvedValue({
      svg: '<svg data-drawn="true"></svg>',
    });
    await act(async () => {
      root.render(<MermaidRenderer code={code} isLoading={false} />);
    });
    expect(renderMermaidDiagramMock).toHaveBeenCalledTimes(1);

    // Reopened: in place on the synchronous render, with no second render.
    act(() => root.unmount());
    root = createRoot(container);
    act(() => {
      root.render(<MermaidRenderer code={code} isLoading={false} />);
    });
    expect(container.querySelector('svg[data-drawn="true"]')).not.toBeNull();
    expect(renderMermaidDiagramMock).toHaveBeenCalledTimes(1);
  });

  it('opens the Download menu with a menu item per format', async () => {
    renderMermaidDiagramMock.mockResolvedValue({ svg: '<svg></svg>' });

    await act(async () => {
      root.render(
        <MermaidRenderer code={'flowchart LR\nA --> B'} isLoading={false} />,
      );
    });

    const trigger = container.querySelector<HTMLButtonElement>(
      'button[aria-haspopup="menu"]',
    );
    expect(trigger).not.toBeNull();
    expect(trigger?.getAttribute('aria-label')).toBe('mermaid.download');
    expect(trigger?.hasAttribute('title')).toBe(false);
    expect(trigger?.getAttribute('aria-haspopup')).toBe('menu');
    expect(document.querySelector('[role="menu"]')).toBeNull();

    await act(async () => {
      trigger?.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });

    expect(trigger?.getAttribute('aria-expanded')).toBe('true');
    const items = Array.from(
      document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
    ).map((item) => item.textContent);
    expect(items).toEqual([
      'mermaid.downloadAs SVG',
      'mermaid.downloadAs PNG',
      'mermaid.downloadAs MMD',
    ]);
  });

  it('stops shrinking a wide drawing while its text can still be read', async () => {
    renderMermaidDiagramMock.mockResolvedValue({
      svg: '<svg viewBox="0 0 1000 200"></svg>',
    });
    await act(async () => {
      root.render(
        <MermaidRenderer code={'flowchart LR\nWide'} isLoading={false} />,
      );
    });
    // 14px text at 0.86 is 12px.
    expect(container.querySelector<SVGElement>('pre svg')!.style.minWidth).toBe(
      '860px',
    );
  });

  describe('files', () => {
    async function download(format: string, code: string) {
      isDark.value = true;
      renderMermaidDiagramMock.mockResolvedValue({
        svg: '<svg viewBox="0 0 300 200"></svg>',
      });
      await act(async () => {
        root.render(<MermaidRenderer code={code} isLoading={false} />);
      });
      renderMermaidDiagramMock.mockClear();
      await act(async () => {
        container
          .querySelector('button[aria-haspopup="menu"]')!
          .dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
          );
      });
      await act(async () => {
        Array.from(document.querySelectorAll<HTMLElement>('[role="menuitem"]'))
          .find((item) => item.textContent === `mermaid.downloadAs ${format}`)!
          .click();
      });
    }

    it('saves the light drawing on white as SVG from a dark page', async () => {
      await download('SVG', 'flowchart LR\nSvg');
      expect(renderMermaidDiagramMock).toHaveBeenCalledWith(
        expect.objectContaining({ isDarkTheme: false }),
      );
      const [blob, name] = downloadBlobMock.mock.calls[0];
      expect(name).toBe('diagram.svg');
      const text = await (blob as Blob).text();
      expect(text).toContain('width="300"');
      expect(text).toContain('height="200"');
      expect(text).toMatch(/background:\s*(#fff|white)/);
    });

    it('saves the PNG on white at twice the size', async () => {
      const painted: unknown[] = [];
      const canvas = { fillStyle: '' };
      vi.spyOn(HTMLImageElement.prototype, 'decode').mockResolvedValue();
      vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(
        Object.assign(canvas, {
          fillRect: (...box: number[]) => painted.push(canvas.fillStyle, box),
          drawImage: () => painted.push('drawing'),
        }) as unknown as null,
      );
      vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(
        (done) => done(new Blob(['png'])),
      );
      await download('PNG', 'flowchart LR\nPng');
      expect(painted).toEqual(['#fff', [0, 0, 600, 400], 'drawing']);
      expect(downloadBlobMock).toHaveBeenCalledWith(
        expect.any(Blob),
        'diagram.png',
      );
    });

    it('saves the source as it was written', async () => {
      await download('MMD', 'flowchart LR\nstyle A fill:#f00');
      const [blob, name] = downloadBlobMock.mock.calls[0];
      expect(name).toBe('diagram.mmd');
      expect(await (blob as Blob).text()).toBe(
        'flowchart LR\nstyle A fill:#f00',
      );
    });
  });

  it('shows Code as a pressed pill toggle', async () => {
    renderMermaidDiagramMock.mockResolvedValue({ svg: '<svg></svg>' });
    await act(async () => {
      root.render(
        <MermaidRenderer code={'flowchart LR\nA --> B'} isLoading={false} />,
      );
    });
    const code = Array.from(container.querySelectorAll('button')).find(
      (b) => b.getAttribute('aria-label') === 'mermaid.code',
    )!;
    expect(code.dataset.place).toBe('row');
    expect(code.dataset.shape).toBe('pill');
    expect(code.dataset.size).toBe('icon-sm');
    expect(code.getAttribute('aria-pressed')).toBe('false');
    await act(async () => code.click());
    expect(code.getAttribute('aria-pressed')).toBe('true');
    expect(code.dataset.variant).toBe('ghost-muted');
  });

  // Mermaid renders inside chat answers, so its header is the chat code
  // header (answer-surface), the shared ui/code-block CodeFrame.
  it('draws its header on answer-surface like a chat code block', async () => {
    renderMermaidDiagramMock.mockResolvedValue({ svg: '<svg></svg>' });
    await act(async () => {
      root.render(
        <MermaidRenderer code={'flowchart LR\nA --> B'} isLoading={false} />,
      );
    });
    const frame = container.firstElementChild as HTMLElement;
    const header = frame.firstElementChild as HTMLElement;
    expect(header.textContent).toContain('mermaid');
    expect(header.className).toContain('bg-answer-surface');
    expect(header.className).not.toContain('bg-muted');
    // The diagram stands on the page's own colour, as its labels do.
    expect(
      container.querySelector('pre[id^="mermaid-"]')!.closest('.bg-background'),
    ).not.toBeNull();
  });
});
