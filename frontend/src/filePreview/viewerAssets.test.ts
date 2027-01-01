// @vitest-environment node
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import packedCmaps from './viewers/pdf/cmaps.gz?url&inline';

type Assets = typeof import('./viewerAssets');

const SCRIPTS = import.meta.glob<string>('./viewers/*.js.gz', {
  query: '?url&inline',
  import: 'default',
});

/** The bytes of a data: address, which is how a test gets a real file. */
const bytesOf = (url: string) =>
  Uint8Array.from(atob(url.slice(url.indexOf(',') + 1)), (c) =>
    c.charCodeAt(0),
  );

const through = async (data: BlobPart, stream: GenericTransformStream) =>
  new Uint8Array(
    await new Response(
      new Blob([data]).stream().pipeThrough(stream),
    ).arrayBuffer(),
  );
const gzip = (data: string) => through(data, new CompressionStream('gzip'));

const text = (data: ArrayBuffer | null) =>
  data && new TextDecoder('latin1').decode(data);

describe('viewerAssets', () => {
  const fetched =
    vi.fn<(url: string, init?: RequestInit) => Promise<Response>>();
  let assets: Assets;

  beforeEach(async () => {
    vi.resetModules();
    vi.stubGlobal('fetch', fetched);
    // What a server has: the address holds the name of the file.
    fetched.mockImplementation(
      async (url) => new Response(await gzip(`content of ${url}`)),
    );
    assets = await import('./viewerAssets');
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
    fetched.mockReset();
  });

  it('fetches nothing before a file is asked for', () => {
    expect(fetched).not.toHaveBeenCalled();
  });

  describe('loadViewer', () => {
    it.each(['docx', 'xlsx', 'pptx'] as const)(
      'gives office-engine for %s',
      async (kind) => {
        const { script, worker } = await assets.loadViewer(kind);
        expect(text(script)).toMatch(/^content of .*\/office-engine\.js/);
        expect(text(worker)).toMatch(/^content of .*\/office-engine\.worker/);
      },
    );

    it('gives PDF.js for pdf', async () => {
      const { script, worker } = await assets.loadViewer('pdf');
      expect(text(script)).toMatch(/^content of .*\/pdf\.js/);
      expect(text(worker)).toMatch(/^content of .*\/pdf\.worker/);
    });

    it('fetches a script once, also when two previews open together', async () => {
      await Promise.all([assets.loadViewer('docx'), assets.loadViewer('xlsx')]);
      await assets.loadViewer('pptx');
      expect(fetched).toHaveBeenCalledTimes(2);
    });

    it('hands out copies: a message takes the first one away', async () => {
      const first = await assets.loadViewer('pdf');
      const before = text(first.script);
      structuredClone(first, { transfer: [first.script, first.worker] });
      expect(first.script.byteLength).toBe(0);
      const second = await assets.loadViewer('pdf');
      expect(text(second.script)).toBe(before);
      expect(second.worker.byteLength).toBeGreaterThan(0);
    });

    it('rejects when a script can’t be fetched, and tries again next time', async () => {
      fetched.mockRejectedValueOnce(new TypeError('Failed to fetch'));
      await expect(assets.loadViewer('pdf')).rejects.toThrow('Failed to fetch');
      const { script } = await assets.loadViewer('pdf');
      expect(text(script)).toMatch(/^content of/);
      // Only the script that failed is fetched again.
      expect(fetched).toHaveBeenCalledTimes(3);
    });

    it('times out a shared script read and retries only that script', async () => {
      vi.useFakeTimers();
      fetched
        .mockReturnValueOnce(new Promise(() => undefined))
        .mockResolvedValueOnce(new Response('worker'))
        .mockResolvedValueOnce(new Response('script'));
      const first = assets.loadViewer('docx');
      const second = assets.loadViewer('xlsx');
      const results = Promise.allSettled([first, second]);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetched.mock.calls[0][1]?.signal?.aborted).toBe(true);
      expect((await results).map((result) => result.status)).toEqual([
        'rejected',
        'rejected',
      ]);
      const retry = await assets.loadViewer('pptx');
      expect(text(retry.script)).toBe('script');
      expect(text(retry.worker)).toBe('worker');
      expect(fetched).toHaveBeenCalledTimes(3);
      expect(vi.getTimerCount()).toBe(0);
    });

    it('stops pending assets only when the last preview closes and can reopen immediately', async () => {
      vi.useFakeTimers();
      const closeFirst = assets.retainViewerAssets();
      const closeSecond = assets.retainViewerAssets();
      fetched
        .mockReturnValueOnce(new Promise(() => undefined))
        .mockReturnValueOnce(new Promise(() => undefined))
        .mockResolvedValueOnce(new Response('script'))
        .mockResolvedValueOnce(new Response('worker'));
      const closed = expect(assets.loadViewer('pdf')).rejects.toThrow();
      closeFirst();
      const signals = fetched.mock.calls.map(([, init]) => init?.signal);
      expect(signals.map((signal) => signal?.aborted)).toEqual([false, false]);
      closeSecond();
      expect(signals.map((signal) => signal?.aborted)).toEqual([true, true]);
      const closeThird = assets.retainViewerAssets();
      const reopened = assets.loadViewer('pdf');
      await closed;
      expect(text((await reopened).script)).toBe('script');
      closeThird();
      expect(text((await assets.loadViewer('pdf')).worker)).toBe('worker');
      expect(fetched).toHaveBeenCalledTimes(4);
      expect(vi.getTimerCount()).toBe(0);
    });

    it('rejects a server error', async () => {
      fetched.mockResolvedValueOnce(
        new Response(await gzip('not found'), { status: 404 }),
      );
      await expect(assets.loadViewer('pdf')).rejects.toThrow('404');
    });

    it('rejects the app’s own page, which some servers send for a missing file', async () => {
      fetched.mockResolvedValueOnce(
        new Response('<!doctype html>', {
          headers: { 'Content-Type': 'text/html; charset=utf-8' },
        }),
      );
      await expect(assets.loadViewer('pdf')).rejects.toThrow();
    });

    it('rejects a file that was cut off on the way', async () => {
      const whole = await gzip('a script that is long enough');
      fetched.mockResolvedValueOnce(new Response(whole.slice(0, 20)));
      await expect(assets.loadViewer('pdf')).rejects.toThrow();
    });

    it('takes a file that the server has unpacked already', async () => {
      fetched.mockImplementation(async () => new Response('let a = 1;'));
      const { script } = await assets.loadViewer('docx');
      expect(text(script)).toBe('let a = 1;');
    });
  });

  describe('loadResource', () => {
    it('recovers when the headers arrive but the body stalls', async () => {
      vi.useFakeTimers();
      const first = new Response('stalled');
      vi.spyOn(first, 'arrayBuffer').mockReturnValue(
        new Promise(() => undefined),
      );
      fetched
        .mockResolvedValueOnce(first)
        .mockResolvedValueOnce(new Response('font'));
      const stalled = assets.loadResource('font/Carlito-Bold');
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetched.mock.calls[0][1]?.signal?.aborted).toBe(true);
      expect(await stalled).toBeNull();
      expect(text(await assets.loadResource('font/Carlito-Bold'))).toBe('font');
      expect(vi.getTimerCount()).toBe(0);
    });

    it.each([
      ['font/Carlito-Regular', 'fonts/Carlito-Regular.ttf'],
      ['font/Caladea-BoldItalic', 'fonts/Caladea-BoldItalic.ttf'],
      ['font/LiberationSans-Bold', 'fonts/LiberationSans-Bold.ttf'],
      ['font/LiberationSerif-Italic', 'fonts/LiberationSerif-Italic.ttf'],
      ['font/LiberationMono-Regular', 'fonts/LiberationMono-Regular.ttf'],
      ['pdf/standard_fonts/FoxitSymbol.pfb', 'standard_fonts/FoxitSymbol.pfb'],
      ['pdf/wasm/jbig2_nowasm_fallback.js', 'wasm/jbig2_nowasm_fallback'],
      ['pdf/wasm/openjpeg_nowasm_fallback.js', 'wasm/openjpeg_nowasm_fallback'],
    ])('gives %s', async (name, file) => {
      expect(text(await assets.loadResource(name))).toContain(file);
    });

    it.each(['Regular', 'Bold', 'Italic', 'BoldItalic'])(
      'gives our Liberation Sans %s where PDF.js asks for its own',
      async (cut) => {
        const name = `LiberationSans-${cut}`;
        expect(
          text(await assets.loadResource(`pdf/standard_fonts/${name}.ttf`)),
        ).toContain(`fonts/${name}.ttf`);
        await assets.loadResource(`font/${name}`);
        expect(fetched).toHaveBeenCalledTimes(1);
      },
    );

    it('takes a cmap out of the pack', async () => {
      fetched.mockImplementation(
        async () => new Response(bytesOf(packedCmaps)),
      );
      const japanese = await assets.loadResource(
        'pdf/cmaps/UniJIS-UTF16-H.bcmap',
      );
      const chinese = await assets.loadResource('pdf/cmaps/GBK-EUC-H.bcmap');
      // Every cmap of PDF.js starts with its kind and this notice.
      expect(text(japanese)).toContain('Copyright 1990-2009 Adobe');
      expect(text(chinese)).toContain('Copyright 1990-2009 Adobe');
      expect(text(chinese)).not.toBe(text(japanese));
      expect(fetched).toHaveBeenCalledTimes(1);
    });

    it.each([
      '__proto__',
      'constructor',
      'toString',
      '../x',
      '',
      'font/__proto__',
      'font/../office-engine.js',
      'font/Carlito-Regular.ttf',
      'font/Comic-Regular',
      'pdf/wasm/jbig2.wasm',
      'pdf/standard_fonts/../../fonts/Carlito-Regular.ttf',
      'office-engine.js',
      'https://example.com/x',
    ])('has nothing for %j and asks no server', async (name) => {
      expect(await assets.loadResource(name)).toBeNull();
      expect(fetched).not.toHaveBeenCalled();
    });

    it.each([
      '__proto__',
      'constructor',
      '../UniJIS-UTF16-H.bcmap',
      'none',
      '',
    ])('has no cmap %j', async (name) => {
      fetched.mockImplementation(
        async () => new Response(bytesOf(packedCmaps)),
      );
      expect(await assets.loadResource(`pdf/cmaps/${name}`)).toBeNull();
    });

    it('doesn’t trust the name to be text', async () => {
      const name = { toString: () => 'font/Carlito-Regular' };
      expect(await assets.loadResource(name as unknown as string)).toBeNull();
    });

    it('gives null when a file can’t be loaded, and tries again next time', async () => {
      fetched.mockRejectedValueOnce(new TypeError('Failed to fetch'));
      expect(await assets.loadResource('font/Carlito-Bold')).toBeNull();
      expect(text(await assets.loadResource('font/Carlito-Bold'))).toContain(
        'Carlito-Bold',
      );
    });

    it('hands out copies', async () => {
      const first = await assets.loadResource('font/Carlito-Bold');
      structuredClone(first, { transfer: [first!] });
      const second = await assets.loadResource('font/Carlito-Bold');
      expect(second!.byteLength).toBeGreaterThan(0);
      expect(fetched).toHaveBeenCalledTimes(1);
    });
  });
});

describe('the scripts', () => {
  // A frame without an origin starts no module worker in Chromium.
  it.each(Object.entries(SCRIPTS))(
    '%s is a plain script, not a module',
    async (_, read) => {
      const script = await through(
        bytesOf(await read()),
        new DecompressionStream('gzip'),
      );
      // Function takes no import, no export and no import.meta.
      const source = new TextDecoder().decode(script);
      expect(() => new Function(source)).not.toThrow();
    },
  );

  it('are all there', () => {
    expect(Object.keys(SCRIPTS)).toHaveLength(4);
  });
});
