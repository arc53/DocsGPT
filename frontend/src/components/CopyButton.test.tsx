import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const copyMock = vi.fn<(text: string) => boolean>(() => true);
vi.mock('copy-to-clipboard', () => ({
  default: (text: string) => copyMock(text),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import CopyButton from './CopyButton';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('CopyButton', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.useFakeTimers();
    copyMock.mockClear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    vi.useRealTimers();
  });

  function button(): HTMLButtonElement {
    const el = container.querySelector('button');
    if (!el) throw new Error('no button');
    return el;
  }

  async function click() {
    await act(async () => {
      button().click();
    });
  }

  it('renders an idle ghost-muted icon button', () => {
    act(() => root.render(<CopyButton textToCopy="hello" />));
    expect(button().getAttribute('aria-label')).toBe('conversation.copy');
    expect(button().dataset.variant).toBe('ghost-muted');
    expect(button().dataset.size).toBe('icon-sm');
    expect(button().dataset.shape).toBe('pill');
    // IconButton: a tooltip trigger, never a native title.
    expect(button().hasAttribute('title')).toBe(false);
    expect(button().dataset.state).toBe('closed');
  });

  it('keeps a 32px target with or without text', () => {
    act(() => root.render(<CopyButton textToCopy="hello" size="sm" />));
    expect(button().dataset.size).toBe('icon-sm');
    act(() => root.render(<CopyButton textToCopy="hello" showText />));
    expect(button().dataset.size).toBe('sm');
    expect(button().textContent).toContain('conversation.copy');
    expect(button().hasAttribute('title')).toBe(false);
  });

  it('copies the text and shows the copied state without disabling', async () => {
    act(() => root.render(<CopyButton textToCopy="hello" showText />));
    await click();

    expect(copyMock).toHaveBeenCalledWith('hello');
    expect(button().getAttribute('aria-label')).toBe('conversation.copied');
    expect(button().dataset.variant).toBe('ghost');
    expect(button().dataset.copied).toBe('true');
    expect(button().hasAttribute('disabled')).toBe(false);
    expect(button().textContent).toContain('conversation.copied');
  });

  describe('with a text that is still to be read', () => {
    afterEach(() => vi.unstubAllGlobals());

    it('starts to write at once', async () => {
      const write = vi.fn(async () => {});
      vi.stubGlobal('navigator', { clipboard: { write } });
      vi.stubGlobal(
        'ClipboardItem',
        class {
          constructor(public data: Record<string, Promise<Blob>>) {}
        },
      );
      let finish: (text: string) => void = () => {};
      const read = () => new Promise<string>((resolve) => (finish = resolve));
      act(() => root.render(<CopyButton textToCopy={read} />));
      await click();
      expect(write).toHaveBeenCalledOnce();
      finish('late');
      const [[[item]]] = write.mock.calls as unknown as [
        [[{ data: Record<string, Promise<Blob>> }]],
      ];
      expect(await (await item.data['text/plain']).text()).toBe('late');
      expect(button().dataset.copied).toBe('true');
    });

    it('waits for it where the browser can only write a text', async () => {
      vi.stubGlobal('ClipboardItem', undefined);
      act(() => root.render(<CopyButton textToCopy={async () => 'late'} />));
      await click();
      expect(copyMock).toHaveBeenCalledWith('late');
      expect(button().dataset.copied).toBe('true');
    });
  });

  it('ignores clicks while copied and resets after the timeout', async () => {
    act(() =>
      root.render(<CopyButton textToCopy="hello" copiedDuration={1000} />),
    );
    await click();
    await click();
    expect(copyMock).toHaveBeenCalledTimes(1);

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(button().getAttribute('aria-label')).toBe('conversation.copy');
    expect(button().dataset.variant).toBe('ghost-muted');
  });

  it('renders a text-only lg pill with custom labels that resets', async () => {
    act(() =>
      root.render(
        <CopyButton
          textToCopy="https://x/share/1"
          size="lg"
          copyLabel="Copy link"
          copiedLabel="Link copied"
          copiedDuration={1000}
        />,
      ),
    );
    expect(button().dataset.size).toBe('lg');
    expect(button().dataset.shape).toBe('pill');
    expect(button().dataset.variant).toBe('default');
    expect(button().querySelector('svg')).toBeNull();
    expect(button().textContent).toBe('Copy link');

    await click();
    expect(copyMock).toHaveBeenCalledWith('https://x/share/1');
    expect(button().textContent).toContain('Link copied');

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(button().textContent).toBe('Copy link');
  });
});
