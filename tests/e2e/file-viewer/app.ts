import { expect, type Frame, type Page, test as base } from '@playwright/test';

import { APP_URL } from './ports';

export { expect };

type Kind = 'docx' | 'xlsx' | 'pptx' | 'pdf';
type Theme = { scheme: string; colors: Record<string, string> };
type OpenOptions = {
  fit?: 'page' | 'text';
  dark?: boolean;
  /** Scripts that take the place of the viewer and of its worker. */
  viewer?: { script: string; worker?: string };
};

/** What the page below keeps for the tests. */
declare global {
  interface Window {
    /** A FileHost of frontend/src/filePreview/fileHost.ts. */
    host?: {
      setTheme: (theme: Theme) => void;
      zoom: (to: string) => void;
      openSheet: (id: string) => void;
      destroy: () => void;
    };
    open_: (kind: Kind, file: string, options: OpenOptions) => void;
    /** Everything the file told the app, but for its states. */
    said: Record<string, unknown>[];
    state?: State;
    fileTheme: (scheme: 'light' | 'dark') => Theme;
    /** What viewerAssets.ts hands over instead of the real viewer. */
    viewer?: OpenOptions['viewer'];
  }
}
export type State = {
  place: { at: number; count: number } | null;
  sheets: { id: string; name: string; current: boolean }[] | null;
  originalCount?: number;
  zoom: { percent: number; fit: string | null; canFitText: boolean };
};

// A page of the app's origin with the app's own code and styles: a message box,
// and beside it the box a file is shown in.
const PAGE = `<!doctype html>
<html lang="en">
<body style="margin: 0">
  <textarea id="message" style="position: absolute; left: 0; top: 0; width: 180px"></textarea>
  <div id="box" style="position: absolute; left: 200px; top: 0; width: 600px; height: 760px"></div>
  <script type="module">
    import '/src/index.css';
    import { FileHost } from '/src/filePreview/fileHost.ts';
    import { fileTheme } from '/src/filePreview/fileTheme.ts';
    const box = document.getElementById('box');
    window.said = [];
    window.fileTheme = fileTheme;
    window.open_ = (kind, file, { fit = 'page', dark = false, viewer }) => {
      window.host?.destroy();
      window.said = [];
      window.state = undefined;
      window.viewer = viewer;
      window.host = new FileHost(box, {
        kind,
        name: 'file.' + kind,
        bytes: Uint8Array.from(atob(file), (letter) => letter.charCodeAt(0)).buffer,
        title: 'Preview',
        theme: fileTheme(dark ? 'dark' : 'light'),
        fit,
        onEvent: (event) => {
          if (event.type === 'state') window.state = event.state;
          else window.said.push(event);
        },
      });
    };
    window.isReady = true;
  </script>
</body>
</html>`;

export class App {
  constructor(readonly page: Page) {}

  async open() {
    // A viewer of a test comes in here, and nowhere else: all the rest is the
    // app's own code.
    await this.page.route('**/src/filePreview/viewerAssets.ts*', (route) =>
      route.request().url().includes('real')
        ? route.continue()
        : route.fulfill({
            contentType: 'text/javascript',
            body: `import * as assets from '/src/filePreview/viewerAssets.ts?real';
              const bytes = (text = '') => new TextEncoder().encode(text).buffer;
              export const loadViewer = async (kind) => window.viewer
                ? { script: bytes(window.viewer.script), worker: bytes(window.viewer.worker) }
                : assets.loadViewer(kind);
              export const loadResource = (name) => window.viewer ? Promise.resolve(null) : assets.loadResource(name);`,
          }),
    );
    // Any small file of the app's origin, for its address. A page answered by
    // the test itself would count as one from the internet, and Chrome keeps
    // such a page away from servers on this machine.
    await this.page.goto(`${APP_URL}/sw.js`);
    await this.page.setContent(PAGE);
    await this.page.waitForFunction(() => 'isReady' in window);
  }

  /** Opens a file and doesn't wait. */
  async start(kind: Kind, file: Buffer, options: OpenOptions = {}) {
    await this.page.evaluate(
      ([type, bytes, more]) => window.open_(type, bytes, more),
      [kind, file.toString('base64'), options] as const,
    );
  }

  /** Opens a file and waits until it is drawn, or gone. Tells which. */
  async show(kind: Kind, file: Buffer, options: OpenOptions = {}) {
    await this.start(kind, file, options);
    return this.answer();
  }

  /** The first thing the app hears about the file: "drawn", or why not. */
  async answer(): Promise<string> {
    const said = await this.page.waitForFunction(
      () =>
        window.said.find(({ type }) => type === 'drawn' || type === 'failed'),
      undefined,
      { timeout: 40_000 },
    );
    const { type, reason } = (await said.jsonValue()) ?? {};
    return String(reason ?? type);
  }

  said() {
    return this.page.evaluate(() => window.said);
  }

  state(): Promise<State | undefined> {
    return this.page.evaluate(() => window.state);
  }

  /**
   * Puts the pointer on an element of the file. A frame that was just shown
   * gets no press before it is painted: the page below gets it. So this waits
   * until the pointer reaches the element.
   */
  async pointAt(selector: string) {
    const element = this.frame.locator(selector).first();
    await expect(async () => {
      await element.hover();
      expect(await element.evaluate((node) => node.matches(':hover'))).toBe(
        true,
      );
    }).toPass();
  }

  /** Whether what the reader types still goes into the message box. */
  hasMessageFocus(): Promise<boolean> {
    return this.page.evaluate(() => document.activeElement?.id === 'message');
  }

  /** The frame that holds the viewer and the file. */
  get frame(): Frame {
    const frames = this.page.frames();
    const inner = frames.find((frame) => frame.parentFrame()?.parentFrame());
    if (!inner) throw new Error('There is no file');
    return inner;
  }
}

export const test = base.extend<{ app: App }>({
  app: async ({ page }, use) => {
    const app = new App(page);
    await app.open();
    await use(app);
  },
});
