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
    useMediaQuery: () => ({ isMobile: false }),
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
    document.head.innerHTML =
      '<style>.light { --background: #ffffff } .dark { --background: #222327 }</style>';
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
    document.head.innerHTML = '';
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

  it('sits in the text without a frame or a title, and large on a card', async () => {
    await draw('flowchart LR\nNo box');
    expect(container.textContent).toBe('');
    const { classList } = container.querySelector('dialog')!;
    expect(classList.contains('bg-transparent')).toBe(true);
    await click('sidePanel.expand');
    expect(classList.contains('bg-card')).toBe(true);
  });

  it.each([
    ['light', '#ffffff'],
    ['dark', '#222327'],
  ])('fills its labels with the ground it lies on (%s)', async (theme, own) => {
    isDark.value = theme === 'dark';
    await draw(
      `flowchart LR\nA -- ${own} --> ${theme}`,
      `<svg><rect fill="${own}"></rect><text>${own}</text></svg>`,
    );
    expect(container.querySelector('pre rect')!.getAttribute('fill')).toBe(
      `var(--diagram-ground, ${own})`,
    );
    expect(container.querySelector('pre text')!.textContent).toBe(own);

    const host = container.querySelector('pre')!.classList;
    expect(host.contains('[--diagram-ground:var(--card)]')).toBe(false);
    await click('sidePanel.expand');
    expect(host.contains('[--diagram-ground:var(--card)]')).toBe(true);
  });

  it.each([
    ['<text class="titleText">Relaunch</text>', false],
    ['<g class="chart-title"><text>Fees</text></g>', false],
    ['<g class="main"><g class="title"><text>Fees</text></g></g>', false],
    ['<text x="50">A sequence</text>', false],
    ['<text class="titleText"></text>', true],
    ['<text class="sectionTitle">Part one</text>', true],
    ['<g class="node title"><text>A box</text></g>', true],
  ])(
    'has a title above the large view only when none is drawn: %s',
    async (drawn, shown) => {
      await draw(`gantt\n  title ${drawn}`, `<svg>${drawn}</svg>`);
      await click('sidePanel.expand');
      expect(!!container.querySelector('dialog h2')).toBe(shown);
    },
  );

  it('is back in the answer after a source that could not be drawn', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {});
    await draw('flowchart LR\nWas --> Large');
    await click('sidePanel.expand');
    renderMermaidDiagramMock.mockRejectedValue(new Error('Broken'));
    await act(async () => {
      root.render(<MermaidRenderer code={'flowchart LR\nBroken[x (y)]'} />);
    });
    expect(container.querySelector('dialog')).toBeNull();
    await draw('flowchart LR\nGood --> Again');
    expect(container.querySelector('dialog')!.dataset.state).toBeUndefined();
    expect(button('sidePanel.expand')).toBeDefined();
  });

  it('opens the same drawing large and gives the focus back', async () => {
    await draw('flowchart LR\nLarge');
    const drawing = container.querySelector('pre svg');
    const dialog = container.querySelector('dialog')!;
    button('sidePanel.expand')!.focus();
    await click('sidePanel.expand');
    expect(dialog.open).toBe(true);
    expect(dialog.getAttribute('aria-label')).toBe('mermaid.title');
    expect(dialog.querySelector('pre svg')).toBe(drawing);
    await click('close');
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
    // In a sheet a mouse selects it, and doesn't pull the sheet.
    expect(container.querySelector('[data-sheet-text]')!.textContent).toContain(
      'Menu --> Code',
    );
    expect(
      container.querySelector('pre[id^="mermaid-"]')!.closest('.hidden'),
    ).not.toBeNull();

    // The large view has the same switch beside the X.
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
    const room = '(var(--card-height) - var(--around) - 32px) * 0.5';
    expect(
      container
        .querySelector<SVGElement>('pre svg')!
        .style.getPropertyValue('--large-width'),
    ).toBe(
      `clamp(min(344px, max(${room}, (296px - ${room}) * 9999)), ${room}, 800px)`,
    );
  });

  it('fades the bottom edge of the large view while there is more below', async () => {
    let tell = (_: boolean) => {};
    vi.stubGlobal(
      'IntersectionObserver',
      class {
        constructor(look: (entries: object[]) => void) {
          tell = (isIntersecting) => look([{ isIntersecting }]);
        }
        observe() {}
        disconnect() {
          tell = () => {};
        }
      },
    );
    await draw('flowchart TD\nLong');
    const fade = () => container.querySelector('dialog .sticky');
    const inSight = (isEnd: boolean) => act(async () => tell(isEnd));
    await click('sidePanel.expand');
    expect(fade()).toBeNull();
    await inSight(false);
    expect(fade()).not.toBeNull();
    await inSight(true);
    expect(fade()).toBeNull();
    // The arrow keys need a stop to scroll it, at its end too.
    const box = container.querySelector('pre')!.parentElement!;
    expect(box.getAttribute('tabindex')).toBe('0');
    await inSight(false);
    await click('mermaid.showCode');
    expect(fade()).toBeNull();
    await inSight(false);
    expect(fade()).toBeNull();
    await click('mermaid.showDrawing');
    await inSight(false);
    await click('close');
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

  describe('a wide drawing', () => {
    let resize = () => {};
    let box: HTMLElement;
    /** Give its place a width, as the browser does: a scroll past the end is cut. */
    const setWidth = (width: number, full = 1000) =>
      act(async () => {
        Object.defineProperties(box, {
          clientWidth: { value: width, configurable: true },
          scrollWidth: { value: full, configurable: true },
        });
        resize();
      });
    const scrollTo = (left: number) =>
      act(async () => {
        box.scrollLeft = left;
        box.dispatchEvent(new Event('scroll'));
      });

    beforeEach(async () => {
      const looks: (() => void)[] = [];
      vi.stubGlobal(
        'ResizeObserver',
        class {
          constructor(look: () => void) {
            looks.push(look);
          }
          observe() {}
          disconnect() {}
        },
      );
      await draw('flowchart LR\nWide place');
      resize = looks[0];
      box = container.querySelector('pre')!.parentElement!;
      let left = 0;
      Object.defineProperty(box, 'scrollLeft', {
        configurable: true,
        get: () => left,
        set: (to: number) => {
          left = Math.max(0, Math.min(to, box.scrollWidth - box.clientWidth));
        },
      });
    });

    it('fades the side that has more', async () => {
      const side = () => /mask-(\w)-from/.exec(box.className)?.[1];
      const stop = () =>
        ['tabindex', 'role', 'aria-label'].map((name) =>
          box.getAttribute(name),
        );
      await setWidth(1000);
      expect(side()).toBeUndefined();
      expect(stop()).toEqual([null, null, null]);
      await setWidth(300);
      expect(side()).toBe('r');
      // Safari's Tab passes a box that only scrolls: the arrow keys need a stop.
      expect(stop()).toEqual(['0', 'group', 'mermaid.title']);
      await scrollTo(200);
      expect(side()).toBe('x');
      await scrollTo(700);
      expect(side()).toBe('l');
      // In the large view too.
      await click('sidePanel.expand');
      await scrollTo(0);
      expect(side()).toBe('r');
    });

    it('keeps the part in its middle when its place gets another width', async () => {
      await setWidth(400);
      await scrollTo(300);
      await setWidth(800);
      expect(box.scrollLeft).toBe(100);
      // As far as it goes, and back: the browser tells of its own moves too.
      await setWidth(1000);
      await scrollTo(box.scrollLeft);
      await setWidth(400);
      await scrollTo(box.scrollLeft);
      expect(box.scrollLeft).toBe(300);
      // The browser cut it before the new width was known here.
      Object.defineProperty(box, 'clientWidth', { value: 600 });
      await scrollTo(0);
      expect(box.scrollLeft).toBe(200);
    });

    it('stays at its start when its place gets narrower', async () => {
      await setWidth(400);
      await scrollTo(0);
      await setWidth(200);
      expect(box.scrollLeft).toBe(0);
    });

    it('opens with its first box in the middle, and stays put in the other theme', async () => {
      await setWidth(400);
      vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(
        function (this: Element) {
          return this.matches('.node')
            ? new DOMRect(700 - box.scrollLeft, 0, 100)
            : new DOMRect();
        },
      );
      await draw('flowchart TD\nRoot', '<svg><g class="node"></g></svg>');
      expect(box.scrollLeft).toBe(550);
      await scrollTo(300);
      await act(async () => isDark.set(true));
      expect(renderMermaidDiagramMock).toHaveBeenLastCalledWith(
        expect.objectContaining({ isDarkTheme: true }),
      );
      expect(box.scrollLeft).toBe(300);
      await draw('flowchart TD\nNext', '<svg><g class="node"></g></svg>');
      expect(box.scrollLeft).toBe(550);
    });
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
        svg: '<svg viewBox="0 0 300 200"><rect fill="#ffffff"></rect></svg>',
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
      expect(text).toContain('fill="#ffffff"'); // no var(), which few programs read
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
