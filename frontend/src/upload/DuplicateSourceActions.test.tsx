import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, useLocation } from 'react-router-dom';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, values?: { name?: string }) =>
      values?.name ? `${key}(${values.name})` : key,
  }),
}));

const { syncConnector, syncSource } = vi.hoisted(() => ({
  syncConnector: vi.fn(),
  syncSource: vi.fn(),
}));
vi.mock('../api/services/userService', () => ({
  default: { syncConnector, syncSource },
}));

import actionToastReducer from '../notifications/actionToastSlice';
import DuplicateSourceActions from './DuplicateSourceActions';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const answer = (status: number, body: Record<string, unknown>) => ({
  ok: status < 400,
  status,
  json: async () => body,
});

function Where() {
  const location = useLocation();
  return <span data-where>{location.pathname + location.search}</span>;
}

describe('DuplicateSourceActions', () => {
  let container: HTMLDivElement;
  let root: Root;
  let store: ReturnType<typeof makeStore>;
  const onDone = vi.fn();

  const makeStore = () =>
    configureStore({
      reducer: {
        actionToast: actionToastReducer,
        preference: () => ({ token: 'tok' }),
      },
    });

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
    store = makeStore();
    vi.clearAllMocks();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
  });

  const render = async (type?: string) => {
    await act(async () => {
      root.render(
        <Provider store={store}>
          <MemoryRouter initialEntries={['/c/new']}>
            <DuplicateSourceActions
              source={{ id: 'src-9', name: 'Handbook', type }}
              onDone={onDone}
            />
            <Where />
          </MemoryRouter>
        </Provider>,
      );
    });
  };

  const click = async (label: string) => {
    const button = Array.from(container.querySelectorAll('button')).find(
      (b) => b.textContent === label,
    );
    expect(button, label).toBeDefined();
    await act(async () => button!.click());
  };

  const toast = () =>
    (store.getState() as { actionToast: { current: unknown } }).actionToast
      .current;

  it('opens the existing source in Knowledge', async () => {
    await render('connector:file');
    await click('settings.sources.duplicate.open');
    expect(container.querySelector('[data-where]')?.textContent).toBe(
      '/settings/knowledge?source=src-9',
    );
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it('syncs a connector source through its connection', async () => {
    syncConnector.mockResolvedValue(answer(200, { success: true }));
    await render('connector:file');
    await click('settings.sources.syncNow');
    expect(syncConnector).toHaveBeenCalledWith('src-9', 'tok');
    expect(syncSource).not.toHaveBeenCalled();
    expect(toast()).toMatchObject({
      variant: 'success',
      message: 'settings.sources.syncStarted(Handbook)',
    });
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it('syncs any other source by its id', async () => {
    syncSource.mockResolvedValue(answer(200, { success: true }));
    await render('github');
    await click('settings.sources.syncNow');
    expect(syncSource).toHaveBeenCalledWith({ source_id: 'src-9' }, 'tok');
  });

  it('says so when the sync is refused, and stays', async () => {
    syncSource.mockResolvedValue(
      answer(409, { success: false, code: 'something_new' }),
    );
    await render('website');
    await click('settings.sources.syncNow');
    expect(toast()).toMatchObject({ variant: 'destructive' });
    expect(onDone).not.toHaveBeenCalled();
  });
});
