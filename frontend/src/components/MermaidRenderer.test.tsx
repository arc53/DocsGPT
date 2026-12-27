import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const renderMermaidDiagramMock = vi.hoisted(() => vi.fn());
const downloadBlobMock = vi.hoisted(() => vi.fn());
const isDark = vi.hoisted(() => ({ value: false, set: (_: boolean) => {} }));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { format?: string }) =>
      opts?.format ? `${key} ${opts.format}` : key,
  }),
}));
vi.mock('../hooks', async () => {
  const { useState } = await import('react');
  return {
    useDarkTheme: () => {
      const [value, set] = useState(isDark.value);
      isDark.set = set;
      return [value];
    },
  };
});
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
    HTMLDialogElement.prototype.showModal = function () {
      this.open = true;
    };
    HTMLDialogElement.prototype.close = function () {
      if (!this.open) return;
      this.open = false;
      this.dispatchEvent(new Event('close'));
    };
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  const draw = async (code: string, svg = '<svg></svg>') => {
    renderMermaidDiagramMock.mockResolvedValue({ svg });
    await act(async () => {
      root.render(<MermaidRenderer code={code} />);
    });
  };
  const button = (name: string) =>
    [...container.querySelectorAll('button')].find(
      (each) =>
        each.getAttribute('aria-label') === name || each.textContent === name,
    );
  const click = (name: string) => act(async () => button(name)!.click());
  const openMenu = () =>
    act(async () => {
      button('conversation.visual.more')!.dispatchEvent(
        new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }),
      );
    });
  const menuItems = () => [
    ...document.querySelectorAll<HTMLElement>('[role="menuitem"]'),
  ];
  const choose = (name: string) =>
    act(async () =>
      menuItems()
        .find((item) => item.textContent === name)!
        .click(),
    );

  it('keeps its visible host when Mermaid removes its temporary render ID', async () => {
    renderMermaidDiagramMock.mockImplementation(
      async ({ id }: { id: string }) => {
        // Mermaid removes an existing node with the supplied render ID.
        document.getElementById(id)?.remove();
        return { svg: '<svg data-rendered="true"></svg>' };
      },
    );

    await act(async () => {
      root.render(<MermaidRenderer code={'flowchart LR\nA --> B'} />);
    });

    expect(container.querySelectorAll('pre')).toHaveLength(1);
    expect(container.querySelector('pre')?.id).toMatch(/^mermaid-/);
    expect(container.querySelector('svg[data-rendered="true"]')).not.toBeNull();
  });

  it('draws a diagram it drew before in its first paint', async () => {
    const code = 'flowchart LR\nReopen --> Drawn';
    await draw(code, '<svg data-drawn="true"></svg>');
    expect(renderMermaidDiagramMock).toHaveBeenCalledTimes(1);

    // Reopened: in place on the synchronous render, with no second render.
    act(() => root.unmount());
    root = createRoot(container);
    act(() => {
      root.render(<MermaidRenderer code={code} />);
    });
    expect(container.querySelector('svg[data-drawn="true"]')).not.toBeNull();
    expect(button('sidePanel.expand')).toBeDefined();
    expect(renderMermaidDiagramMock).toHaveBeenCalledTimes(1);
  });

  it('says that it is being drawn, and has no buttons until it is', async () => {
    let finish = (_: { svg: string }) => {};
    renderMermaidDiagramMock.mockReturnValue(
      new Promise((done) => (finish = done)),
    );
    await act(async () => {
      root.render(<MermaidRenderer code={'flowchart LR\nSlow'} />);
    });
    expect(container.textContent).toBe(
      'conversation.streamingStatus.drawingVisual',
    );
    expect(container.querySelector('button')).toBeNull();
    await act(async () => finish({ svg: '<svg></svg>' }));
    expect(container.textContent).toBe('');
    expect(button('sidePanel.expand')).toBeDefined();
  });

  // The labels of a drawing are filled with the page's own colour.
  it('sits in the text on the page colour, without a frame or a title', async () => {
    await draw('flowchart LR\nNo box');
    expect(container.textContent).toBe('');
    expect(container.querySelector('dialog')!.className).toContain(
      'bg-transparent',
    );
    await click('sidePanel.expand');
    expect(container.querySelector('dialog')!.className).toContain(
      'bg-background',
    );
  });

  it('opens the same drawing large and gives the focus back', async () => {
    await draw('flowchart LR\nLarge');
    const drawing = container.querySelector('pre svg');
    const dialog = container.querySelector('dialog')!;
    await click('sidePanel.expand');
    expect(dialog.open).toBe(true);
    expect(dialog.getAttribute('aria-label')).toBe('mermaid.title');
    expect(dialog.querySelector('pre svg')).toBe(drawing);
    await click('sidePanel.collapse');
    expect(dialog.open).toBe(false);
    await act(
      () => new Promise<void>((done) => requestAnimationFrame(() => done())),
    );
    expect(document.activeElement).toBe(button('sidePanel.expand'));
    expect(renderMermaidDiagramMock).toHaveBeenCalledTimes(1);
  });

  it('closes only the large view on Escape, not the drawer around it', async () => {
    await draw('flowchart LR\nEscape');
    await click('sidePanel.expand');
    // A drawer listens on the document, ahead of the elements in it.
    const drawer = vi.fn();
    document.addEventListener('keydown', drawer, true);
    const press = () =>
      act(async () => {
        container
          .querySelector('dialog')!
          .dispatchEvent(
            new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
          );
      });
    await press();
    expect(container.querySelector('dialog')!.open).toBe(false);
    expect(drawer).not.toHaveBeenCalled();
    await press();
    expect(drawer).toHaveBeenCalledTimes(1);
    document.removeEventListener('keydown', drawer, true);
  });

  it('has the code view and a download for each format in its menu', async () => {
    await draw('flowchart LR\nMenu --> Code');
    await openMenu();
    expect(menuItems().map((item) => item.textContent)).toEqual([
      'mermaid.showCode',
      'mermaid.downloadAs SVG',
      'mermaid.downloadAs PNG',
      'mermaid.downloadAs MMD',
    ]);
    await choose('mermaid.showCode');
    expect(container.textContent).toContain('Menu --> Code');
    expect(
      container.querySelector('pre[id^="mermaid-"]')!.closest('.hidden'),
    ).not.toBeNull();

    // The large view has the same switch beside Collapse.
    await click('sidePanel.expand');
    await click('mermaid.showDrawing');
    expect(container.textContent).not.toContain('Menu --> Code');
    expect(container.querySelector('.hidden pre')).toBeNull();
  });

  it('has its buttons beside the copy button of the code, not on it', async () => {
    await draw('flowchart LR\nBeside --> Copy');
    const buttons = () => button('sidePanel.expand')!.parentElement!.classList;
    expect(buttons().contains('right-2')).toBe(true);
    await openMenu();
    await act(async () => menuItems()[0].click());
    expect(buttons().contains('right-12')).toBe(true);
    expect(buttons().contains('right-2')).toBe(false);
  });

  it('has no buttons over it after a tap, until one elsewhere', async () => {
    await draw('graph TD\nTap --> Gone');
    const isGone = () =>
      button('sidePanel.expand')!.parentElement!.classList.contains(
        'pointer-coarse:pointer-events-none',
      );
    expect(isGone()).toBe(false);
    await act(async () => {
      container
        .querySelector('pre svg')!
        .dispatchEvent(new MouseEvent('click', { bubbles: true }));
    });
    expect(isGone()).toBe(true);
    await act(async () => {
      document.body.dispatchEvent(
        new MouseEvent('pointerdown', { bubbles: true }),
      );
    });
    expect(isGone()).toBe(false);
  });

  it('says in plain words that it could not be drawn, and shows the code', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderMermaidDiagramMock.mockRejectedValue(
      new Error("Expecting 'SQE', got 'PS'"),
    );
    await act(async () => {
      root.render(<MermaidRenderer code={'flowchart LR\nA[x (y)]'} />);
    });
    const text = container.textContent!;
    expect(text).toMatch(/^conversation\.visual\.failed/);
    expect(text).toContain('A[x (y)]');
    expect(text).toContain("Expecting 'SQE', got 'PS'");
    expect(button('sidePanel.expand')).toBeUndefined();
  });

  it('keeps showing the code of a broken diagram when the theme changes', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderMermaidDiagramMock.mockRejectedValue(new Error('Broken'));
    const code = 'flowchart LR\nA[x (y)] --> Theme';
    await act(async () => {
      root.render(<MermaidRenderer code={code} />);
    });
    await act(async () => isDark.set(true));
    expect(container.textContent).toContain('conversation.visual.failed');
    expect(renderMermaidDiagramMock).toHaveBeenCalledTimes(1);
  });

  it('draws the next source after a broken one, from the cache too', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const code = 'flowchart LR\nAfter --> Broken';
    await draw(code, '<svg data-next="true"></svg>');
    renderMermaidDiagramMock.mockRejectedValue(new Error('Broken'));
    await act(async () => {
      root.render(<MermaidRenderer code={'flowchart LR\nA[x (z)]'} />);
    });
    expect(container.textContent).toContain('conversation.visual.failed');
    await act(async () => {
      root.render(<MermaidRenderer code={code} />);
    });
    expect(container.querySelector('svg[data-next="true"]')).not.toBeNull();
    expect(container.textContent).not.toContain('conversation.visual.failed');
  });

  it('stops shrinking a wide drawing while its text can still be read', async () => {
    await draw('flowchart LR\nWide', '<svg viewBox="0 0 1000 200"></svg>');
    // 14px text at 0.86 is 12px. From 740px on, it fits the width instead.
    expect(
      container
        .querySelector<SVGElement>('pre svg')!
        .style.getPropertyValue('--smallest-width'),
    ).toBe('min(860px, max(100%, (740px - 100%) * 9999))');
  });

  it('shrinks a tall drawing in the large view while its text can still be read', async () => {
    await draw('flowchart TD\nTall', '<svg viewBox="0 0 400 800"></svg>');
    const room = '(var(--card-height) - 104px) * 0.5';
    expect(
      container
        .querySelector<SVGElement>('pre svg')!
        .style.getPropertyValue('--large-width'),
    ).toBe(
      `clamp(min(344px, max(${room}, (296px - ${room}) * 9999)), ${room}, 800px)`,
    );

    // The bottom edge shows that there is more, in the large view only.
    const fade = () =>
      container.querySelector('dialog > .sticky[class*="-bottom"]');
    expect(fade()).toBeNull();
    await click('sidePanel.expand');
    expect(fade()).not.toBeNull();
    await click('sidePanel.collapse');
    expect(fade()).toBeNull();
  });

  it('cuts the empty sides Mermaid leaves, and nothing that is drawn', async () => {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    const proto = Object.getPrototypeOf(svg) as SVGSVGElement;
    const drawn = { x: 0, y: 0, width: 350, height: 200 };
    Object.defineProperties(proto, {
      viewBox: {
        value: { baseVal: { x: -50, y: -10, width: 450, height: 220 } },
        configurable: true,
      },
      getBBox: { value: () => drawn, configurable: true },
    });
    vi.spyOn(HTMLPreElement.prototype, 'clientWidth', 'get').mockReturnValue(
      330,
    );
    onTestFinished(() => {
      Reflect.deleteProperty(proto, 'viewBox');
      Reflect.deleteProperty(proto, 'getBBox');
    });
    const viewBox = () =>
      container.querySelector('pre svg')!.getAttribute('viewBox');
    await draw(
      'sequenceDiagram\nSides',
      '<svg viewBox="-50 -10 450 220"></svg>',
    );
    expect(viewBox()).toBe('-8 -10 366 220');
    drawn.x = -45;
    drawn.width = 900;
    await draw(
      'sequenceDiagram\nFull',
      '<svg viewBox="-50 -10 450 220"></svg>',
    );
    expect(viewBox()).toBe('-50 -10 450 220');
  });

  it('fades the side of a wide drawing that has more', async () => {
    let resize = () => {};
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(look: () => void) {
          resize = look;
        }
        observe() {}
        disconnect() {}
      },
    );
    onTestFinished(() => {
      vi.unstubAllGlobals();
    });
    await draw('flowchart LR\nFades');
    const box = container.querySelector('pre')!.parentElement!;
    const look = async (full: number, scrollLeft: number) => {
      Object.defineProperties(box, {
        clientWidth: { value: 300, configurable: true },
        scrollWidth: { value: full, configurable: true },
        scrollLeft: { value: scrollLeft, configurable: true },
      });
      await act(async () => resize());
      return /mask-(\w)-from/.exec(box.className)?.[1];
    };
    const stop = () =>
      ['tabindex', 'role', 'aria-label'].map((name) => box.getAttribute(name));
    expect(await look(300, 0)).toBeUndefined();
    expect(stop()).toEqual([null, null, null]);
    expect(await look(800, 0)).toBe('r');
    // Safari's Tab passes a box that only scrolls: the arrow keys need a stop.
    expect(stop()).toEqual(['0', 'group', 'mermaid.title']);
    expect(await look(800, 200)).toBe('x');
    expect(await look(800, 500)).toBe('l');

    // Scrolled by hand, and in the large view too.
    await click('sidePanel.expand');
    Object.defineProperty(box, 'scrollLeft', { value: 0 });
    await act(async () => box.dispatchEvent(new Event('scroll')));
    expect(box.className).toContain('mask-r-from');
  });

  describe('files', () => {
    beforeEach(() => {
      const letters = new TextEncoder().encode('letters').buffer;
      const font = { ok: true, arrayBuffer: async () => letters };
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(font));
    });

    async function download(format: string, code: string) {
      isDark.value = true;
      renderMermaidDiagramMock.mockResolvedValue({
        svg: '<svg viewBox="0 0 300 200"></svg>',
      });
      await act(async () => {
        root.render(<MermaidRenderer code={code} />);
      });
      renderMermaidDiagramMock.mockClear();
      await openMenu();
      await choose(`mermaid.downloadAs ${format}`);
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
      await vi.waitFor(() => expect(downloadBlobMock).toHaveBeenCalled());
      expect(painted).toEqual(['#fff', [0, 0, 600, 400], 'drawing']);
      expect(downloadBlobMock).toHaveBeenCalledWith(
        expect.any(Blob),
        'diagram.png',
      );
    });

    it('puts our font into the PNG, and not into the SVG', async () => {
      const pictures: string[] = [];
      vi.spyOn(HTMLImageElement.prototype, 'decode').mockImplementation(
        async function (this: HTMLImageElement) {
          pictures.push(decodeURIComponent(this.src));
        },
      );
      vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue({
        fillRect: () => {},
        drawImage: () => {},
      } as unknown as null);
      vi.spyOn(HTMLCanvasElement.prototype, 'toBlob').mockImplementation(
        (done) => done(new Blob(['png'])),
      );
      await download('PNG', 'flowchart LR\nFont');
      await vi.waitFor(() => expect(downloadBlobMock).toHaveBeenCalled());
      expect(pictures).toEqual([
        expect.stringMatching(
          /<svg[^>]*><style[^>]*>@font-face\{font-family:Inter;[^}]*url\(data:[^)]*;base64,bGV0dGVycw==\)\}<\/style>/,
        ),
      ]);

      downloadBlobMock.mockReset();
      await download('SVG', 'flowchart LR\nFont');
      const [svg] = downloadBlobMock.mock.calls[0];
      expect(await (svg as Blob).text()).not.toContain('@font-face');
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
});
