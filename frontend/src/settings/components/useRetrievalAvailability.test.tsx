import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

const config = vi.hoisted(() => ({ body: {} as Record<string, unknown> }));
vi.mock('../../api/services/userService', () => ({
  default: { getConfig: async () => ({ json: async () => config.body }) },
}));
vi.mock('../../api/services/modelService', () => ({
  default: {
    getModels: async () => ({ ok: false }),
    transformModels: () => [],
  },
}));

import { prefSlice, setVectorStore } from '../../preferences/preferenceSlice';
import useRetrievalAvailability from './useRetrievalAvailability';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

let container: HTMLDivElement;
let root: Root;
let seen: ReturnType<typeof useRetrievalAvailability> | null;

const makeStore = () =>
  configureStore({
    reducer: { preference: prefSlice.reducer },
    middleware: (getDefault) => getDefault({ serializableCheck: false }),
  });

function Probe() {
  seen = useRetrievalAvailability(null);
  return null;
}

const flush = () => act(async () => await new Promise((r) => setTimeout(r)));

beforeEach(() => {
  container = document.createElement('div');
  document.body.appendChild(container);
  root = createRoot(container);
  seen = null;
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

describe('useRetrievalAvailability', () => {
  it('stores the vector store its config answer names', async () => {
    // The boot request failed: the store is unknown until this one answers.
    config.body = {
      vector_store: {
        name: 'faiss',
        tier: 'standard',
        capabilities: ['keyed_lookup'],
      },
    };
    const store = makeStore();
    act(() =>
      root.render(
        <Provider store={store}>
          <Probe />
        </Provider>,
      ),
    );
    await flush();
    expect(store.getState().preference.vectorStore?.name).toBe('faiss');
    expect(seen!.storeCapabilities).toEqual(['keyed_lookup']);
  });

  it('leaves the store unknown for a backend that sends none', async () => {
    config.body = {};
    const store = makeStore();
    store.dispatch(setVectorStore(null));
    act(() =>
      root.render(
        <Provider store={store}>
          <Probe />
        </Provider>,
      ),
    );
    await flush();
    expect(store.getState().preference.vectorStore).toBeNull();
    expect(seen!.storeCapabilities).toBeNull();
  });
});
