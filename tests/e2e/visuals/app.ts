import { expect, type Frame, type Page, test as base } from '@playwright/test';

export { expect };

/** What the page below keeps for the tests. */
declare global {
  interface Window {
    /** A Visual of frontend/src/conversation/visualHost.ts. */
    visual?: {
      setTheme: (theme: unknown) => void;
      showAsTable: (asTable: boolean) => void;
      exportChart: (
        format: 'csv' | 'png',
        chart?: number,
      ) => Promise<string | null>;
      reload: () => Promise<void>;
      destroy: () => void;
    };
    show: (html: string, options?: ShowOptions) => void;
    /** Events of the visual: its type, then what else it says. */
    events: unknown[][];
    theme: (scheme: 'light' | 'dark') => unknown;
  }
}
type ShowOptions = { id?: string; scripts?: boolean; dark?: boolean };

// A page of the app's origin with the app's own code and styles: a scrolling
// chat with a visual between two paragraphs, and a message box.
const PAGE = `<!doctype html>
<html lang="en">
<body>
  <div id="chat" style="height: 600px; overflow: auto">
    <div style="width: 660px; margin: 0 auto; padding-bottom: 1200px">
      <p id="before">before</p>
      <div id="box" style="margin-inline: -8px"></div>
      <p id="after">after</p>
    </div>
  </div>
  <textarea id="message"></textarea>
  <script type="module">
    import '/src/index.css';
    import { Visual } from '/src/conversation/visualHost.ts';
    import { visualTheme } from '/src/conversation/visualTheme.ts';
    const box = document.getElementById('box');
    window.events = [];
    window.theme = visualTheme;
    window.show = (html, { id = 'visual', scripts = true, dark = false } = {}) => {
      window.visual?.destroy();
      window.events = [];
      document.body.classList.toggle('dark', dark);
      window.visual = new Visual(box, {
        id,
        html,
        title: 'Late fees',
        scripts,
        theme: visualTheme(dark ? 'dark' : 'light'),
        onEvent: ({ type, ...rest }) =>
          window.events.push([type, ...Object.values(rest)]),
      });
    };
  </script>
</body>
</html>`;

export class App {
  constructor(readonly page: Page) {}

  async open() {
    // Any small file of the app's origin, for its address. A page answered by
    // the test itself would count as one from the internet, and Chrome keeps
    // such a page away from servers on this machine.
    await this.page.goto('/sw.js');
    await this.page.setContent(PAGE);
    await this.page.waitForFunction(() => !!window.show);
  }

  /** Shows a visual and waits until it is drawn, or gone. */
  async show(html: string, options: ShowOptions = {}) {
    await this.start(html, options);
    await this.page.waitForFunction(
      () =>
        window.events.some(([type]) =>
          /ready|failed|stopped/.test(String(type)),
        ),
      undefined,
      { timeout: 20_000 },
    );
  }

  /** Shows a visual and doesn't wait. */
  async start(html: string, options: ShowOptions = {}) {
    await this.page.evaluate(([code, more]) => window.show(code, more), [
      html,
      options,
    ] as const);
  }

  /** The frame that holds the visual's own page. */
  get frame(): Frame {
    const frames = this.page.frames();
    const inner = frames.find((frame) => frame.parentFrame()?.parentFrame());
    if (!inner) throw new Error('The visual has no frame');
    return inner;
  }

  /**
   * Where an element of the visual is, for a press at a place. A frame that has
   * just grown gets no press before it is painted: the page below gets it. So
   * this waits until the pointer reaches the element.
   */
  async place(selector: string) {
    const element = this.frame.locator(selector);
    await expect(async () => {
      await element.hover();
      expect(await element.evaluate((node) => node.matches(':hover'))).toBe(
        true,
      );
    }).toPass();
    const box = await element.boundingBox();
    if (!box) throw new Error(`${selector} is not shown`);
    return box;
  }

  /** What the visual told the app, without its normal course. */
  events(): Promise<unknown[][]> {
    return this.page.evaluate(() =>
      window.events.filter(
        ([type]) => !['loading', 'ready'].includes(String(type)),
      ),
    );
  }

  /** Where the frame of the visual is on the screen. */
  async height(): Promise<number> {
    const box = await this.page.locator('#box iframe').boundingBox();
    return Math.round(box?.height ?? 0);
  }
}

export const test = base.extend<{ app: App }>({
  app: async ({ page }, use) => {
    const app = new App(page);
    await app.open();
    await use(app);
  },
});

export const script = (code: string) => `<script>${code}</script>`;
