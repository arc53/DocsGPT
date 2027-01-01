import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params: Record<string, unknown> = {}) =>
      [key, params.name].filter(Boolean).join(' '),
  }),
}));

const downloadArtifact = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    downloadArtifact: (...args: unknown[]) => downloadArtifact(...args),
  },
}));

const screenNow = vi.hoisted(() => ({ isDark: false, isMobile: false }));
vi.mock('../hooks', () => ({
  useDarkTheme: () => [screenNow.isDark],
  useMediaQuery: () => ({ isMobile: screenNow.isMobile }),
}));

// The frame is fileHost.test's.
type FakeHost = {
  box: HTMLElement;
  options: FileHostOptions;
  setTheme: ReturnType<typeof vi.fn>;
  zoom: ReturnType<typeof vi.fn>;
  openSheet: ReturnType<typeof vi.fn>;
  destroy: ReturnType<typeof vi.fn>;
};
const hosts: FakeHost[] = [];
vi.mock('./fileHost', () => ({
  FileHost: class {
    setTheme = vi.fn();
    zoom = vi.fn();
    openSheet = vi.fn();
    destroy = vi.fn();
    constructor(
      public box: HTMLElement,
      public options: FileHostOptions,
    ) {
      hosts.push(this as FakeHost);
    }
  },
}));
vi.mock('./fileTheme', () => ({ fileTheme: (scheme: string) => scheme }));

import { TooltipProvider } from '@/components/ui/tooltip';

import type { FileEvent, FileHostOptions, FileState } from './fileHost';
import FilePreview from './FilePreview';
import { buffer, container as oldOffice, officeParts, zip } from './testFiles';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const WORD = zip(officeParts('docx'));
const state: FileState = {
  place: { at: 1, count: 2 },
  sheets: null,
  zoom: { percent: 100, fit: 'page', canFitText: true },
};
const answer = (body: ArrayBuffer, headers = {}) =>
  new Response(body, { headers });

let container: HTMLDivElement;
let root: Root;
const onKind = vi.fn();

const render = async (size: number | null = 2048) => {
  await act(async () =>
    root.render(
      <TooltipProvider>
        <FilePreview
          artifactId="a1"
          version={3}
          size={size}
          name="Plan.docx"
          token="tok"
          onKind={onKind}
          renderCard={(reason, onRetry) => (
            <div data-card={reason ?? ''}>
              {onRetry && <button onClick={onRetry}>again</button>}
            </div>
          )}
        />
      </TooltipProvider>,
    ),
  );
  // The file is read and unpacked meanwhile.
  for (let turn = 0; turn < 50 && !hosts.length && !card(); turn++)
    await act(() => new Promise((done) => setTimeout(done)));
};
const say = (event: FileEvent, host = hosts.at(-1)!) =>
  act(async () => host.options.onEvent(event));
const draw = async () => {
  await say({ type: 'state', state });
  await say({ type: 'drawn' });
};
/** The reader presses in the file: the frame, here a button, has the keyboard. */
const enterFile = () => {
  const frame = document.createElement('button');
  hosts.at(-1)!.box.append(frame);
  frame.focus();
  return frame;
};
const card = () => container.querySelector<HTMLElement>('[data-card]');
const ring = () => container.querySelector('[data-slot="loading-state"]');
const bar = () => container.querySelector('[data-slot="file-bar"]');
const dialog = () => document.querySelector('[data-slot="modal-content"]');
const dialogButton = (text: string) =>
  [...dialog()!.querySelectorAll('button')].find(
    (one) => one.textContent === text,
  )!;

beforeEach(() => {
  hosts.length = 0;
  onKind.mockReset();
  downloadArtifact.mockReset();
  downloadArtifact.mockImplementation(async () => answer(WORD));
  Object.assign(screenNow, { isDark: false, isMobile: false });
  container = document.createElement('div');
  document.body.append(container);
  root = createRoot(container);
});
afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
});

describe('a file in the panel', () => {
  it('shows the ring until the file is drawn, then the bar', async () => {
    await render();
    expect(downloadArtifact).toHaveBeenCalledExactlyOnceWith(
      'a1',
      'tok',
      3,
      'url',
    );
    expect(hosts).toHaveLength(1);
    expect(hosts[0].options).toMatchObject({
      kind: 'docx',
      name: 'Plan.docx',
      title: 'components.artifact.file.frameTitle Plan.docx',
      theme: 'light',
      fit: 'page',
    });
    expect(hosts[0].options.bytes.byteLength).toBe(WORD.byteLength);
    expect(onKind).toHaveBeenLastCalledWith('docx');
    expect(ring()).not.toBeNull();
    expect(bar()).toBeNull();

    await draw();
    expect(ring()).toBeNull();
    expect(bar()).not.toBeNull();
    expect(card()).toBeNull();
  });

  it('leaves the frame when it goes', async () => {
    await render();
    await act(async () => root.render(null));
    expect(hosts[0].destroy).toHaveBeenCalledOnce();
  });

  it('ignores a download that comes after it is gone', async () => {
    let arrive: (response: Response) => void = () => undefined;
    downloadArtifact.mockReturnValue(
      new Promise<Response>((done) => (arrive = done)),
    );
    await render();
    await act(async () => root.render(null));
    await act(async () => {
      arrive(answer(WORD));
      await new Promise((done) => setTimeout(done, 30));
    });
    expect(hosts).toHaveLength(0);
    expect(onKind).not.toHaveBeenCalled();
  });

  it('gives a running file the new colours and does not start it again', async () => {
    await render();
    await draw();
    screenNow.isDark = true;
    await render();
    expect(hosts).toHaveLength(1);
    expect(hosts[0].setTheme).toHaveBeenLastCalledWith('dark');
    expect(downloadArtifact).toHaveBeenCalledOnce();
  });

  it('sends what the bar asks for to the file', async () => {
    await render();
    await draw();
    await act(async () =>
      container
        .querySelector<HTMLElement>('[aria-label="agents.workflow.zoomIn"]')!
        .click(),
    );
    expect(hosts[0].zoom).toHaveBeenLastCalledWith('in');
  });
});

describe('on a phone', () => {
  it('starts Word and PDF with the text fitted', async () => {
    screenNow.isMobile = true;
    await render();
    expect(hosts[0].options.fit).toBe('text');
  });

  it('starts slides with the whole page', async () => {
    screenNow.isMobile = true;
    downloadArtifact.mockResolvedValue(answer(zip(officeParts('pptx'))));
    await render();
    expect(hosts[0].options.fit).toBe('page');
    await draw();
    screenNow.isMobile = false;
    await render();
    expect(hosts[0].zoom).not.toHaveBeenCalled();
  });

  it('follows the screen that turns into a phone, and back', async () => {
    await render();
    await draw();
    expect(hosts[0].zoom).not.toHaveBeenCalled();
    screenNow.isMobile = true;
    await render();
    expect(hosts[0].zoom.mock.calls).toEqual([['text']]);
    screenNow.isMobile = false;
    await render();
    expect(hosts[0].zoom.mock.calls).toEqual([['text'], ['page']]);
  });

  it('waits with it until the file is drawn', async () => {
    await render();
    screenNow.isMobile = true;
    await render();
    expect(hosts[0].zoom).not.toHaveBeenCalled();
    await draw();
    expect(hosts[0].zoom.mock.calls).toEqual([['text']]);
  });
});

describe('no preview', () => {
  const MB = 1024 * 1024;

  it('does not even download a file that is too large', async () => {
    await render(25 * MB + 1);
    expect(downloadArtifact).not.toHaveBeenCalled();
    expect(card()?.dataset.card).toBe('components.artifact.file.tooLarge');
    expect(onKind).toHaveBeenLastCalledWith(null);
  });

  it('stops at the answer when that says how large the file is', async () => {
    const response = answer(WORD, { 'Content-Length': `${25 * MB + 1}` });
    const readAll = vi.spyOn(response, 'arrayBuffer');
    downloadArtifact.mockResolvedValue(response);
    await render(null);
    expect(readAll).not.toHaveBeenCalled();
    expect(card()?.dataset.card).toBe('components.artifact.file.tooLarge');
  });

  it.each([
    ['locked', oldOffice(['EncryptedPackage']), 'password'],
    ['damaged', buffer('no zip'), 'failed'],
  ])('says why a %s file has none, with no Retry', async (_, file, reason) => {
    downloadArtifact.mockResolvedValue(answer(file));
    await render();
    expect(hosts).toHaveLength(0);
    expect(card()?.dataset.card).toBe(`components.artifact.file.${reason}`);
    expect(card()?.querySelector('button')).toBeNull();
  });

  it('keeps the plain card for a file of the old Office', async () => {
    downloadArtifact.mockResolvedValue(answer(oldOffice(['WordDocument'])));
    await render();
    expect(card()?.dataset.card).toBe('');
    expect(onKind).toHaveBeenLastCalledWith(null);
  });

  it.each([
    ['is refused', async () => new Response('', { status: 500 })],
    ['never comes', async () => Promise.reject(new Error('offline'))],
    [
      'breaks off',
      async () =>
        new Response(
          new ReadableStream({ start: (body) => body.error(new Error('cut')) }),
        ),
    ],
  ])(
    'offers Retry when the download %s, and asks again',
    async (_, download) => {
      const retry = async () => {
        await act(async () => card()!.querySelector('button')!.click());
        await render();
      };
      downloadArtifact.mockImplementation(download);
      await render();
      expect(card()?.dataset.card).toBe('components.artifact.file.failed');
      expect(onKind).toHaveBeenLastCalledWith(null);

      await retry();
      expect(downloadArtifact).toHaveBeenCalledTimes(2);
      expect(card()?.dataset.card).toBe('components.artifact.file.failed');

      downloadArtifact.mockImplementation(async () => answer(WORD));
      await retry();
      expect(downloadArtifact).toHaveBeenCalledTimes(3);
      expect(card()).toBeNull();
      expect(hosts).toHaveLength(1);
      expect(onKind).toHaveBeenLastCalledWith('docx');
    },
  );

  it('shows the ring while it downloads again', async () => {
    downloadArtifact.mockRejectedValueOnce(new Error('offline'));
    await render();
    downloadArtifact.mockReturnValue(new Promise(() => undefined));
    await act(async () => card()!.querySelector('button')!.click());
    expect(card()).toBeNull();
    expect(ring()).not.toBeNull();
  });

  it.each(['crashed', 'slow'] as const)(
    'offers Retry after it %s, with the file it already has',
    async (reason) => {
      await render();
      await draw();
      await say({ type: 'failed', reason });
      expect(card()?.dataset.card).toBe('components.artifact.file.failed');
      expect(onKind).toHaveBeenLastCalledWith(null);
      expect(hosts[0].destroy).toHaveBeenCalledOnce();

      await act(async () => card()!.querySelector('button')!.click());
      expect(card()).toBeNull();
      expect(ring()).not.toBeNull();
      expect(hosts).toHaveLength(2);
      expect(hosts[1].options.bytes.byteLength).toBe(WORD.byteLength);
      expect(downloadArtifact).toHaveBeenCalledOnce();
      expect(onKind).toHaveBeenLastCalledWith('docx');
    },
  );

  it.each([
    ['password', 'password'],
    ['damaged', 'failed'],
  ] as const)('offers no Retry when the file is %s', async (reason, text) => {
    await render();
    await say({ type: 'failed', reason });
    expect(card()?.dataset.card).toBe(`components.artifact.file.${text}`);
    expect(card()?.querySelector('button')).toBeNull();
  });
});

describe('a link in the file', () => {
  const opened: { href: string; target: string; rel: string }[] = [];
  beforeEach(() => {
    opened.length = 0;
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (
      this: HTMLAnchorElement,
    ) {
      opened.push({ href: this.href, target: this.target, rel: this.rel });
    });
  });
  afterEach(() => vi.restoreAllMocks());

  it('opens in a new tab once the reader has said yes', async () => {
    await render();
    await draw();
    await say({ type: 'link', url: 'https://example.com/a?b=c' });
    expect(opened).toEqual([]);
    expect(dialog()?.textContent).toContain('https://example.com/a?b=c');
    expect(document.activeElement).toBe(dialogButton('actions.cancel'));

    await act(async () =>
      dialogButton('components.artifact.file.openLink').click(),
    );
    expect(opened).toEqual([
      {
        href: 'https://example.com/a?b=c',
        target: '_blank',
        rel: 'noopener noreferrer',
      },
    ]);
    expect(dialog()).toBeNull();
  });

  it('stays closed after Cancel', async () => {
    await render();
    await draw();
    await say({ type: 'link', url: 'mailto:ana@example.com' });
    await act(async () => dialogButton('actions.cancel').click());
    expect(dialog()).toBeNull();
    expect(opened).toEqual([]);
  });

  it('asks about one link at a time', async () => {
    await render();
    await draw();
    await say({ type: 'link', url: 'https://first.example/' });
    await say({ type: 'link', url: 'https://second.example/' });
    expect(dialog()?.textContent).toContain('https://first.example/');
    expect(dialog()?.textContent).not.toContain('second');
    expect(document.activeElement).toBe(dialogButton('actions.cancel'));
  });

  it.each([
    ['Cancel', () => dialogButton('actions.cancel').click()],
    [
      'Escape',
      () =>
        document.activeElement!.dispatchEvent(
          new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }),
        ),
    ],
  ])('does not give the keyboard back to the file on %s', async (_, close) => {
    await render();
    await draw();
    enterFile();
    await say({ type: 'link', url: 'https://example.com/' });
    await act(async () => close());
    expect(dialog()).toBeNull();
    // The window gives the keyboard back a moment later.
    await act(() => new Promise((done) => setTimeout(done)));
    // One Tab from the file, and a screen reader says where that is.
    const place = document.activeElement!;
    expect(place).toBe(hosts[0].box);
    expect(place.getAttribute('role')).toBe('group');
    expect(place.getAttribute('aria-label')).toBe(
      'components.artifact.file.frameTitle Plan.docx',
    );
  });
});

describe('keys and presses inside the file', () => {
  it.each([
    ['Escape', { key: 'Escape', metaKey: false }],
    ['Search', { key: 'k', metaKey: true }],
  ] as const)('hands %s to the app', async (key, expected) => {
    const keys: { key: string; metaKey: boolean }[] = [];
    const listen = (event: KeyboardEvent) =>
      keys.push({ key: event.key, metaKey: event.metaKey });
    document.addEventListener('keydown', listen);
    await render();
    await say({ type: 'key', key });
    document.removeEventListener('keydown', listen);
    expect(keys).toEqual([expected]);
  });

  // The search gives the keyboard back to where it was, as every window does.
  it('takes the keyboard out of the file before the search opens', async () => {
    let place: Element | null = null;
    const listen = () => (place = document.activeElement);
    document.addEventListener('keydown', listen);
    await render();
    await draw();
    enterFile();
    await say({ type: 'key', key: 'Search' });
    document.removeEventListener('keydown', listen);
    expect(place).toBe(hosts[0].box);
  });

  it('leaves the keyboard in the file on Escape', async () => {
    await render();
    await draw();
    const frame = enterFile();
    await say({ type: 'key', key: 'Escape' });
    expect(document.activeElement).toBe(frame);
  });

  it('closes what is open when the file is pressed', async () => {
    const seen: string[] = [];
    const listen = (event: Event) => seen.push(event.type);
    const types = ['pointerdown', 'mousedown', 'click'];
    for (const type of types) document.addEventListener(type, listen);
    await render();
    await say({ type: 'pressed' });
    for (const type of types) document.removeEventListener(type, listen);
    expect(seen).toEqual(types);
  });
});
