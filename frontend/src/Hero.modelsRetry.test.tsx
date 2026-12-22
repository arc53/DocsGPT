import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: { model?: string }) =>
      opts?.model ? `${key}:${opts.model}` : key,
  }),
}));
const getModels = vi.hoisted(() => vi.fn());
vi.mock('./api/services/modelService', () => ({
  default: { getModels, transformModels: (models: unknown[]) => models },
}));

import { HeroModelSelect } from './Hero';
import preferenceReducer, {
  prefListenerMiddleware,
} from './preferences/preferenceSlice';
import { setRequestWorkspace } from './workspace/requestWorkspace';
import workspaceReducer, { switchWorkspace } from './workspace/workspaceSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const builtin = { id: 'gpt', display_name: 'GPT', source: 'builtin' };
const answer = {
  ok: true,
  json: async () => ({ models: [builtin], default_model_id: 'gpt' }),
};

describe('HeroModelSelect when the model list fails to load', () => {
  let container: HTMLDivElement;
  let root: Root;
  let visibility: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    vi.useFakeTimers();
    localStorage.clear();
    setRequestWorkspace('personal', 0);
    getModels.mockReset();
    getModels.mockResolvedValue({ ok: false, status: 503 });
    visibility = vi
      .spyOn(document, 'visibilityState', 'get')
      .mockReturnValue('visible');
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    visibility.mockRestore();
    setRequestWorkspace('personal', 0);
    vi.useRealTimers();
  });

  const render = async (requireChoice = false) => {
    const store = configureStore({
      reducer: { preference: preferenceReducer, workspace: workspaceReducer },
      middleware: (getDefault) =>
        getDefault().prepend(prefListenerMiddleware.middleware),
    });
    await act(async () =>
      root.render(
        <Provider store={store}>
          <HeroModelSelect requireChoice={requireChoice} />
        </Provider>,
      ),
    );
    return store;
  };
  const wait = (ms: number) =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  const retryButton = () =>
    Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent === 'retry',
    );

  it('retries with growing waits, then once a minute', async () => {
    await render();
    expect(getModels).toHaveBeenCalledTimes(1);
    let calls = 1;
    for (const delay of [2_000, 5_000, 15_000, 30_000, 60_000, 60_000]) {
      await wait(delay - 1);
      expect(getModels).toHaveBeenCalledTimes(calls);
      await wait(1);
      calls += 1;
      expect(getModels).toHaveBeenCalledTimes(calls);
    }
  });

  it('selects the default and stops once a retry succeeds', async () => {
    getModels.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    getModels.mockResolvedValue(answer);
    const store = await render();
    expect(container.textContent).toContain(
      'conversation.models.loadFailedDefault',
    );
    await wait(2_000);
    expect(store.getState().preference.selectedModel?.id).toBe('gpt');
    expect(retryButton()).toBeUndefined();
    await wait(600_000);
    await act(async () => void window.dispatchEvent(new Event('focus')));
    expect(getModels).toHaveBeenCalledTimes(2);
  });

  it('names the saved model that messages go to', async () => {
    localStorage.setItem('DocsGPTSelectedModel', JSON.stringify(builtin));
    await render();
    expect(container.textContent).toContain(
      'conversation.models.loadFailedSaved:GPT',
    );
  });

  it('retries on request, once while a request is out', async () => {
    await render();
    let settle = (_response: unknown) => undefined as void;
    getModels.mockReturnValue(
      new Promise((resolve) => {
        settle = resolve;
      }),
    );
    await act(async () => retryButton()!.click());
    expect(getModels).toHaveBeenCalledTimes(2);
    expect(container.querySelector('[aria-busy="true"]')).not.toBeNull();
    await act(async () => void window.dispatchEvent(new Event('online')));
    expect(getModels).toHaveBeenCalledTimes(2);
    await act(async () => settle(answer));
    expect(container.querySelector('[role="status"]')).toBeNull();
  });

  it('leaves a hidden tab alone and retries when it comes back', async () => {
    await render();
    visibility.mockReturnValue('hidden');
    await wait(600_000);
    expect(getModels).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue('visible');
    await act(
      async () => void document.dispatchEvent(new Event('visibilitychange')),
    );
    expect(getModels).toHaveBeenCalledTimes(2);
  });

  it.each(['flagged', 'refused'])(
    'keeps asking for a choice when one is required (%s)',
    async (why) => {
      if (why === 'flagged')
        localStorage.setItem('DocsGPTModelSelectionRequired', 'true');
      const store = await render(why === 'refused');
      expect(store.getState().preference.modelFallback).toBeNull();
      expect(retryButton()).toBeDefined();
      getModels.mockResolvedValue(answer);
      await wait(2_000);
      expect(store.getState().preference.selectedModel).toBeNull();
      expect(container.textContent).toContain('conversation.models.choose');
    },
  );

  it('stops on unmount and starts over for another workspace', async () => {
    const store = await render();
    await act(async () => {
      store.dispatch(switchWorkspace('t1'));
      setRequestWorkspace('t1', 1);
    });
    expect(getModels).toHaveBeenCalledTimes(2);
    await wait(2_000);
    expect(getModels).toHaveBeenCalledTimes(3);
    act(() => root.unmount());
    await wait(600_000);
    expect(getModels).toHaveBeenCalledTimes(3);
    root = createRoot(container);
  });
});
