import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

type Deferred = {
  resolve: (models: unknown[], defaultId?: string | null) => void;
};
const calls = vi.hoisted(() => [] as Deferred[]);
vi.mock('./api/services/modelService', () => ({
  default: {
    getModels: vi.fn(
      () =>
        new Promise((resolve) => {
          calls.push({
            resolve: (models, defaultId = 'gpt') =>
              resolve({
                ok: true,
                json: async () => ({ models, default_model_id: defaultId }),
              }),
          });
        }),
    ),
    transformModels: (models: unknown[]) => models,
  },
}));

import { HeroModelSelect } from './Hero';
import type { Model } from './models/types';
import preferenceReducer, {
  prefListenerMiddleware,
  setAvailableModels,
  setSelectedModel,
} from './preferences/preferenceSlice';
import { setRequestWorkspace } from './workspace/requestWorkspace';
import workspaceReducer, { switchWorkspace } from './workspace/workspaceSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const builtin = { id: 'gpt', display_name: 'GPT', source: 'builtin' };
const byom = { id: 'mine', display_name: 'My model', source: 'user' };

describe('HeroModelSelect across a switch', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    calls.length = 0;
    localStorage.clear();
    setRequestWorkspace('personal', 0);
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    setRequestWorkspace('personal', 0);
  });

  it.each([null, 'removed', 'docsgpt-local'])(
    'asks for a choice when the server default is %s even with a listed alternative',
    async (defaultId) => {
      const store = configureStore({
        reducer: { preference: preferenceReducer, workspace: workspaceReducer },
        middleware: (getDefault) =>
          getDefault().prepend(prefListenerMiddleware.middleware),
      });
      await act(async () => {
        root.render(
          <Provider store={store}>
            <HeroModelSelect />
          </Provider>,
        );
      });
      await act(async () => calls[0].resolve([builtin, byom], defaultId));
      expect(store.getState().preference.selectedModel).toBeNull();
      expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
      expect(container.textContent).toContain('conversation.models.choose');
      await act(async () => {
        store.dispatch(setSelectedModel(byom as Model));
      });
      expect(store.getState().preference.selectedModel?.id).toBe('mine');
      expect(container.textContent).not.toContain('conversation.models.choose');
    },
  );

  it('refuses a stale saved hosted model and keeps the alternative available', async () => {
    localStorage.setItem(
      'DocsGPTSelectedModel',
      JSON.stringify({ id: 'docsgpt-local' }),
    );
    const store = configureStore({
      reducer: { preference: preferenceReducer, workspace: workspaceReducer },
      middleware: (getDefault) =>
        getDefault().prepend(prefListenerMiddleware.middleware),
    });
    await act(async () => {
      root.render(
        <Provider store={store}>
          <HeroModelSelect />
        </Provider>,
      );
    });
    await act(async () => calls[0].resolve([builtin], null));
    expect(store.getState().preference.selectedModel).toBeNull();
    expect(store.getState().preference.availableModels).toEqual([builtin]);
    expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
  });

  it('waits for an explicit replacement after a refusal even when the default changes', async () => {
    const store = configureStore({
      reducer: { preference: preferenceReducer, workspace: workspaceReducer },
    });
    store.dispatch(setAvailableModels([builtin as Model], null));
    await act(async () => {
      root.render(
        <Provider store={store}>
          <HeroModelSelect requireChoice />
        </Provider>,
      );
    });
    const picker = container.querySelector<HTMLButtonElement>(
      '[data-slot="select-trigger"]',
    )!;
    expect(picker.disabled).toBe(true);
    await act(async () => calls[0].resolve([byom], byom.id));
    expect(picker.disabled).toBe(false);
    expect(store.getState().preference.selectedModel).toBeNull();
    expect(container.textContent).toContain('conversation.models.choose');
  });

  it('shows the administrator remedy on an empty catalogue without reloading in a loop', async () => {
    const store = configureStore({
      reducer: { preference: preferenceReducer, workspace: workspaceReducer },
    });
    await act(async () => {
      root.render(
        <Provider store={store}>
          <HeroModelSelect />
        </Provider>,
      );
    });
    await act(async () => calls[0].resolve([], null));
    expect(container.textContent).toContain('conversation.models.none');
    expect(calls).toHaveLength(1);
  });

  it("asks again on a switch and drops the old workspace's late answer", async () => {
    const store = configureStore({
      reducer: { preference: preferenceReducer, workspace: workspaceReducer },
    });
    await act(async () => {
      root.render(
        <Provider store={store}>
          <HeroModelSelect />
        </Provider>,
      );
    });
    expect(calls).toHaveLength(1);

    // The switch lands before Personal's list does.
    await act(async () => {
      store.dispatch(switchWorkspace('t1'));
      setRequestWorkspace('t1', 1);
    });
    expect(calls).toHaveLength(2);
    await act(async () => calls[1].resolve([builtin]));
    await act(async () => calls[0].resolve([builtin, byom]));

    expect(
      store.getState().preference.availableModels.map((m) => m.id),
    ).toEqual(['gpt']);
  });
});
