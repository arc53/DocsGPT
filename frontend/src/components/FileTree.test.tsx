import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';

const mockDispatch = vi.fn();
vi.mock('react-redux', () => ({
  useSelector: () => 'token',
  useDispatch: () => mockDispatch,
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) =>
      opts && 'name' in opts ? `${key}(${opts.name})` : key,
  }),
}));

// The browser itself is out of scope: render the row menu of one file and
// one folder, and the confirm FileTree hands it.
const refreshDirectory = vi.fn();
vi.mock('./tree/TreeBrowser', () => ({
  default: ({
    controllerRef,
    getRowMenuOptions,
    extraContent,
    topRightAction,
  }: {
    controllerRef: { current: unknown };
    topRightAction: React.ReactNode;
    getRowMenuOptions: (ctx: {
      name: string;
      isFile: boolean;
      defaultViewOption: { label: string };
    }) => Array<{ label: string; onClick: () => void }>;
    extraContent: React.ReactNode;
  }) => {
    controllerRef.current = { refreshDirectory };
    return (
      <div>
        <div data-testid="top-right">{topRightAction}</div>
        {[
          { name: 'rates.pdf', isFile: true },
          { name: 'contracts', isFile: false },
        ].map((row) => (
          <div key={row.name} data-testid={`row-${row.name}`}>
            {getRowMenuOptions({
              ...row,
              defaultViewOption: { label: 'view' },
            })
              .filter((o) => o.label !== 'view')
              .map((o) => (
                <button key={o.label} type="button" onClick={o.onClick}>
                  {o.label}
                </button>
              ))}
          </div>
        ))}
        {extraContent}
      </div>
    );
  },
}));

// Closes at once on a submit, like the real one for a sync-ish handler.
vi.mock('../modals/ConfirmationModal', () => ({
  default: (props: {
    modalState: string;
    handleSubmit: () => unknown;
    submitLabel: string;
  }) =>
    props.modalState === 'ACTIVE' ? (
      <button
        type="button"
        data-testid="confirm-submit"
        onClick={() => props.handleSubmit()}
      >
        {props.submitLabel}
      </button>
    ) : null,
}));

const waitForChange = vi.fn();
vi.mock('./tree/useReingestWait', () => ({
  useReingestSseWaiter: () => ({
    waitForChange: (...a: unknown[]) => waitForChange(...a),
    mountedRef: { current: true },
  }),
}));

const manageSourceFiles = vi.fn();
vi.mock('../api/services/userService', () => ({
  default: {
    manageSourceFiles: (...a: unknown[]) => manageSourceFiles(...a),
  },
}));

import FileTree from './FileTree';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const respond = (body: unknown, status = 200) =>
  Promise.resolve({ status, json: () => Promise.resolve(body) });

const flush = async () => {
  for (let i = 0; i < 6; i += 1) {
    await act(async () => {
      await Promise.resolve();
    });
  }
};

describe('FileTree delete', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    mockDispatch.mockReset();
    manageSourceFiles.mockReset();
    waitForChange.mockReset();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
  });

  const deleteRow = async (
    name: string,
    props: { canEdit?: boolean; canRemove?: boolean } = {},
  ) => {
    act(() => {
      root.render(
        <FileTree
          docId="s1"
          sourceName="Rates"
          onBackToDocuments={() => {}}
          {...props}
        />,
      );
    });
    const del = container.querySelector<HTMLButtonElement>(
      `[data-testid="row-${name}"] button`,
    )!;
    act(() => del.click());
    act(() =>
      container
        .querySelector<HTMLButtonElement>('[data-testid="confirm-submit"]')!
        .click(),
    );
    await flush();
  };

  const toasts = () =>
    mockDispatch.mock.calls
      .map(([action]) => action as { payload?: Record<string, unknown> })
      .filter((a) => a?.payload?.variant === 'destructive')
      .map((a) => a.payload!.message);

  it('closes the confirm at once and queues the delete', async () => {
    manageSourceFiles.mockReturnValue(respond({ success: false }));
    await deleteRow('rates.pdf');
    expect(
      container.querySelector('[data-testid="confirm-submit"]'),
    ).toBeNull();
    expect(manageSourceFiles).toHaveBeenCalledTimes(1);
  });

  it('a refused file delete shows a destructive toast naming the file', async () => {
    manageSourceFiles.mockReturnValue(respond({ success: false }));
    await deleteRow('rates.pdf');
    expect(toasts()).toEqual(['settings.sources.deleteItemFailed(rates.pdf)']);
  });

  it('a failed folder delete request shows the toast naming the folder', async () => {
    manageSourceFiles.mockReturnValue(Promise.reject(new Error('down')));
    await deleteRow('contracts');
    expect(toasts()).toEqual(['settings.sources.deleteItemFailed(contracts)']);
  });

  it.each([
    ['file', 'rates.pdf'],
    ['folder', 'contracts'],
  ])(
    'a %s delete that would leave nothing to rebuild says to keep a file',
    async (_, name) => {
      manageSourceFiles.mockReturnValue(
        respond(
          { success: false, code: 'last_files', message: 'From the server' },
          409,
        ),
      );
      await deleteRow(name);
      expect(toasts()).toEqual(['settings.sources.deleteLastFiles']);
    },
  );

  it.each([
    [
      'a 409 with another code',
      () => respond({ code: 'source_busy', message: 'From the server' }, 409),
    ],
    [
      'the code on another status',
      () => respond({ code: 'last_files', message: 'From the server' }, 500),
    ],
    ['a 409 with an empty JSON body', () => respond(null, 409)],
    [
      'a 409 that is not JSON',
      () =>
        Promise.resolve({
          status: 409,
          json: () => Promise.reject(new SyntaxError('Unexpected token <')),
        }),
    ],
  ])('%s keeps the generic toast', async (_, answer) => {
    for (const name of ['rates.pdf', 'contracts']) {
      mockDispatch.mockReset();
      manageSourceFiles.mockReturnValue(answer());
      await deleteRow(name);
      expect(toasts()).toEqual([`settings.sources.deleteItemFailed(${name})`]);
    }
  });

  it('a delete whose re-index fails shows the toast too', async () => {
    manageSourceFiles.mockReturnValue(
      respond({ success: true, reingest_task_id: 'r1', source_id: 's1' }),
    );
    waitForChange.mockResolvedValue({ terminal: 'failed' });
    await deleteRow('rates.pdf');
    expect(toasts()).toEqual(['settings.sources.deleteItemFailed(rates.pdf)']);
  });

  it('a source paused by a store change deletes without waiting for a re-index', async () => {
    refreshDirectory.mockReset();
    manageSourceFiles.mockReturnValue(
      respond({
        success: true,
        source_id: 's1',
        vector_store_mismatch: { indexed: 'qdrant', configured: 'faiss' },
      }),
    );
    await deleteRow('rates.pdf', { canEdit: false, canRemove: true });
    expect(
      container.querySelector('[data-testid="top-right"]')!.textContent,
    ).toBe('');
    expect(waitForChange).not.toHaveBeenCalled();
    expect(refreshDirectory).toHaveBeenCalledTimes(1);
    expect(toasts()).toEqual([]);
  });

  it('shows no toast when the delete and re-index complete', async () => {
    manageSourceFiles.mockReturnValue(
      respond({ success: true, reingest_task_id: 'r1', source_id: 's1' }),
    );
    waitForChange.mockResolvedValue({ terminal: 'completed' });
    await deleteRow('rates.pdf');
    expect(toasts()).toEqual([]);
  });
});
