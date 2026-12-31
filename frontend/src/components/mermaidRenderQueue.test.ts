const mermaidMock = vi.hoisted(() => ({
  initialize: vi.fn(),
  render: vi.fn(),
  detectType: () => 'flowchart-v2',
  mermaidAPI: { defaultConfig: {} },
}));

vi.mock('mermaid', () => ({ default: mermaidMock }));

import { renderMermaidDiagram } from './mermaidSecurity';

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

describe('renderMermaidDiagram', () => {
  beforeEach(() => {
    mermaidMock.initialize.mockReset();
    mermaidMock.render.mockReset();
  });

  it('serializes initialization with rendering across security levels', async () => {
    const firstRender = deferred<{ svg: string }>();
    mermaidMock.render
      .mockImplementationOnce(() => firstRender.promise)
      .mockResolvedValueOnce({ svg: '<iframe sandbox=""></iframe>' });

    const conversation = renderMermaidDiagram({
      id: 'conversation-diagram',
      code: 'flowchart LR\nA --> B',
      isDarkTheme: false,
      securityLevel: 'strict',
    });
    const artifact = renderMermaidDiagram({
      id: 'artifact-diagram',
      code: 'flowchart LR\nB --> C',
      isDarkTheme: true,
      securityLevel: 'sandbox',
    });

    await vi.waitFor(() => expect(mermaidMock.render).toHaveBeenCalledTimes(1));
    expect(mermaidMock.initialize).toHaveBeenLastCalledWith(
      expect.objectContaining({ securityLevel: 'strict' }),
    );

    firstRender.resolve({ svg: '<svg></svg>' });
    await conversation;
    await artifact;

    expect(mermaidMock.initialize.mock.calls.map(([config]) => config)).toEqual(
      [
        expect.objectContaining({ securityLevel: 'strict' }),
        expect.objectContaining({ securityLevel: 'sandbox' }),
      ],
    );
    expect(mermaidMock.render.mock.calls).toEqual([
      ['conversation-diagram', 'flowchart LR\nA --> B', expect.anything()],
      ['artifact-diagram', 'flowchart LR\nB --> C', expect.anything()],
    ]);
  });

  it('renders from the code argument again when only the theme changes', async () => {
    mermaidMock.render.mockResolvedValue({ svg: '<svg></svg>' });
    const code = 'flowchart LR\nA --> B';

    await renderMermaidDiagram({
      id: 'theme-diagram',
      code,
      isDarkTheme: false,
      securityLevel: 'strict',
    });
    await renderMermaidDiagram({
      id: 'theme-diagram',
      code,
      isDarkTheme: true,
      securityLevel: 'strict',
    });

    expect(mermaidMock.render).toHaveBeenNthCalledWith(
      1,
      'theme-diagram',
      code,
      expect.anything(),
    );
    expect(mermaidMock.render).toHaveBeenNthCalledWith(
      2,
      'theme-diagram',
      code,
      expect.anything(),
    );
    expect(
      mermaidMock.initialize.mock.calls.map(
        ([config]) => config.themeVariables.darkMode,
      ),
    ).toEqual([false, true]);
  });

  it.each(['draws', 'fails'])(
    'gives Mermaid a place that adds nothing to the page, and takes it away when it %s',
    async (how) => {
      let place: HTMLElement | undefined;
      let whileDrawing: unknown;
      mermaidMock.render.mockImplementation(async (_id, _code, element) => {
        place = element;
        whileDrawing = [place!.isConnected, place!.className];
        if (how === 'fails') throw new Error('Parse error');
        return { svg: '<svg></svg>' };
      });

      const drawing = renderMermaidDiagram({
        id: 'diagram',
        code: 'flowchart LR',
        isDarkTheme: false,
        securityLevel: 'strict',
      });
      if (how === 'fails') await expect(drawing).rejects.toThrow('Parse error');
      else await expect(drawing).resolves.toEqual({ svg: '<svg></svg>' });

      expect(whileDrawing).toEqual([true, 'invisible fixed inset-0']);
      expect(place!.isConnected).toBe(false);
    },
  );
});
