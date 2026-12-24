import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

import uploadReducer, {
  addUploadTask,
  type UploadTask,
} from '../upload/uploadSlice';
import UploadToast from './UploadToast';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const makeStore = () =>
  configureStore({
    reducer: {
      upload: uploadReducer,
      // Read by the actions a duplicate offers (their sync is the reader's).
      preference: () => ({ token: null }),
    },
  });

const task = (over: Partial<UploadTask>): UploadTask => ({
  id: 't1',
  fileName: 'a.pdf',
  progress: 40,
  status: 'training',
  ...over,
});

describe('UploadToast', () => {
  let container: HTMLDivElement;
  let root: Root;
  let store: ReturnType<typeof makeStore>;

  beforeEach(() => {
    localStorage.clear();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    store = makeStore();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async () => {
    await act(async () => {
      root.render(
        <Provider store={store}>
          <UploadToast />
        </Provider>,
      );
    });
  };

  it('offers the source a refused add already is', async () => {
    store.dispatch(
      addUploadTask(
        task({
          status: 'failed',
          fileName: 'docs.example.com',
          errorMessage: 'settings.sources.duplicate.message',
          duplicateOf: { id: 'src-9', name: 'Docs', type: 'website' },
        }),
      ),
    );
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter>
            <UploadToast />
          </MemoryRouter>
        </Provider>,
      );
    });
    const actions = container.querySelector('[data-duplicate-source="src-9"]');
    expect(
      Array.from(actions?.querySelectorAll('button') ?? []).map(
        (b) => b.textContent,
      ),
    ).toEqual(['settings.sources.duplicate.open', 'settings.sources.syncNow']);
  });

  it('a failure of any other kind offers nothing', async () => {
    store.dispatch(
      addUploadTask(task({ status: 'failed', errorMessage: 'Too large' })),
    );
    await render();
    expect(container.querySelector('[data-duplicate-source]')).toBeNull();
    expect(container.textContent).toContain('Too large');
  });

  it('renders nothing without tasks', async () => {
    await render();
    expect(container.innerHTML).toBe('');
  });

  it('renders one card of rows with no rail of its own', async () => {
    store.dispatch(
      addUploadTask(task({ id: 't1', fileName: 'a.pdf', stage: 'embedding' })),
    );
    store.dispatch(
      addUploadTask(task({ id: 't2', fileName: 'b.md', status: 'completed' })),
    );
    await render();
    expect(container.querySelectorAll('[data-slot="toast"]')).toHaveLength(1);
    expect(container.querySelector('[data-slot="toast-viewport"]')).toBeNull();
    expect(container.querySelector('[role="status"]')).toBeNull();
    expect(container.querySelector('.fixed')).toBeNull();
    const rows = container.querySelectorAll('[data-slot="toast-item"]');
    expect(rows).toHaveLength(2);
    expect(rows[0].textContent).toContain('b.md');
    expect(rows[0].querySelector('[data-status="success"]')).not.toBeNull();
    expect(rows[1].textContent).toContain(
      'modals.uploadDoc.progress.embedding',
    );
    expect(rows[1].querySelector('[role="progressbar"]')).not.toBeNull();
    expect(
      container.querySelector('[data-slot="toast-title"]')?.textContent,
    ).toBe('modals.uploadDoc.progress.upload');
  });

  it('tints the header and explains a failure', async () => {
    store.dispatch(
      addUploadTask(task({ status: 'failed', errorMessage: 'Too big' })),
    );
    await render();
    expect(
      container
        .querySelector('[data-slot="toast-header"]')
        ?.getAttribute('data-variant'),
    ).toBe('destructive');
    const row = container.querySelector('[data-slot="toast-item"]');
    expect(row?.querySelector('[data-status="destructive"]')).not.toBeNull();
    const message = container.querySelector('[data-slot="toast-message"]');
    expect(message?.textContent).toBe('Too big');
    expect(message?.className).toContain('text-destructive');
  });

  it('marks partial OCR as a warning while keeping the upload complete', async () => {
    store.dispatch(
      addUploadTask(
        task({
          status: 'completed',
          ocrLanguageWarning: { files: ['a.pdf'], unavailable: ['chi_sim'] },
        }),
      ),
    );
    await render();
    expect(container.querySelector('[data-status="warning"]')).toBeTruthy();
    expect(
      container.querySelector('[data-slot="toast-message"]')?.textContent,
    ).toContain('ocrLanguageWarning.retrySource');
  });

  it('says how many items a finished ingest could not download', async () => {
    store.dispatch(
      addUploadTask(task({ status: 'completed', itemsNotDownloaded: 3 })),
    );
    await render();
    const row = container.querySelector('[data-slot="toast-item"]');
    expect(row?.querySelector('[data-status="warning"]')).not.toBeNull();
    const message = container.querySelector('[data-slot="toast-message"]');
    expect(message?.textContent).toBe(
      'modals.uploadDoc.progress.partialDownload',
    );
  });

  it('shows a cap warning for a successful Linear upload', async () => {
    const warningKeys = ['settings.connectors.linear.limited'];
    store.dispatch(addUploadTask(task({ status: 'completed', warningKeys })));
    await render();
    const row = container.querySelector('[data-slot="toast-item"]');
    expect(row?.querySelector('[data-status="warning"]')).not.toBeNull();
    const message = container.querySelector('[data-slot="toast-message"]');
    expect(message?.textContent).toBe(warningKeys[0]);
  });

  it('collapses the rows and dismisses every task', async () => {
    store.dispatch(addUploadTask(task({})));
    await render();
    const collapse = container.querySelector(
      'button[aria-label="modals.uploadDoc.progress.collapseDetails"]',
    ) as HTMLButtonElement;
    const body = container.querySelector<HTMLElement>(
      '[data-slot="collapsible"]',
    )!;
    expect(collapse.getAttribute('aria-expanded')).toBe('true');
    expect(collapse.getAttribute('aria-controls')).toBe(body.id);
    expect(body.dataset.state).toBe('open');
    await act(async () => collapse.click());
    const expand = container.querySelector(
      'button[aria-label="modals.uploadDoc.progress.expandDetails"]',
    );
    expect(expand).not.toBeNull();
    expect(expand!.getAttribute('aria-expanded')).toBe('false');
    expect(body.dataset.state).toBe('closed');
    const close = container.querySelector(
      'button[aria-label="modals.uploadDoc.progress.dismiss"]',
    ) as HTMLButtonElement;
    await act(async () => close.click());
    expect(container.innerHTML).toBe('');
  });
});
