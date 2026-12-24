import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

import { useQueuedSave } from './useQueuedSave';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const deferred = () => {
  let resolve!: () => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<void>((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
};

describe('useQueuedSave', () => {
  let container: HTMLDivElement;
  let root: Root;
  let run: () => Promise<void>;

  // Each save sends the draft the form held when it ran.
  const send = vi.fn<(draft: string) => Promise<void>>();
  function Form({ draft }: { draft: string }) {
    run = useQueuedSave(() => send(draft));
    return null;
  }
  const render = (draft: string) =>
    act(async () => root.render(<Form draft={draft} />));

  beforeEach(() => {
    send.mockReset();
    container = document.createElement('div');
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
  });

  it('runs a save at once when none is running', async () => {
    send.mockResolvedValue(undefined);
    await render('A');
    await act(async () => run());
    expect(send).toHaveBeenCalledWith('A');
  });

  it('starts a second save only once the first settles, with the newest draft', async () => {
    const first = deferred();
    send.mockReturnValueOnce(first.promise).mockResolvedValue(undefined);
    await render('A');
    let second!: Promise<void>;
    await act(async () => {
      void run();
    });
    await render('B');
    await act(async () => {
      second = run();
    });
    // Typed while the second waits: that is what it saves.
    await render('C');
    expect(send).toHaveBeenCalledTimes(1);
    await act(async () => first.resolve());
    await act(async () => second);
    expect(send).toHaveBeenCalledTimes(2);
    expect(send).toHaveBeenNthCalledWith(2, 'C');
  });

  it('runs the next save after a failed one, and only its caller hears of the failure', async () => {
    const first = deferred();
    send.mockReturnValueOnce(first.promise).mockResolvedValue(undefined);
    await render('A');
    let firstRun!: Promise<void>;
    let second!: Promise<void>;
    await act(async () => {
      firstRun = run();
      second = run();
    });
    await act(async () => first.reject(new Error('down')));
    await expect(firstRun).rejects.toThrow('down');
    await expect(second).resolves.toBeUndefined();
    expect(send).toHaveBeenCalledTimes(2);
  });

  it('rejects with the failure of its own save', async () => {
    send
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error('taken'));
    await render('A');
    let firstRun!: Promise<void>;
    let second!: Promise<void>;
    await act(async () => {
      firstRun = run();
      second = run();
      await Promise.allSettled([firstRun, second]);
    });
    await expect(firstRun).resolves.toBeUndefined();
    await expect(second).rejects.toThrow('taken');
  });

  it('tells a save whether another now waits behind it', async () => {
    const first = deferred();
    const seen: boolean[] = [];
    const queuedSends = vi.fn();
    function Queued() {
      run = useQueuedSave(async (queued) => {
        await queuedSends();
        seen.push(queued());
      });
      return null;
    }
    queuedSends.mockReturnValueOnce(first.promise).mockResolvedValue(undefined);
    await act(async () => root.render(<Queued />));
    let second!: Promise<void>;
    await act(async () => {
      void run();
      second = run();
    });
    await act(async () => first.resolve());
    await act(async () => second);
    expect(seen).toEqual([true, false]);
  });

  it('keeps the same function across renders', async () => {
    await render('A');
    const before = run;
    await render('B');
    expect(run).toBe(before);
  });
});
