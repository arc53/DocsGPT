import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { Provider } from 'react-redux';
import { BrowserRouter } from 'react-router-dom';

import userService from './api/services/userService';
import App from './App';
import { EventStreamProvider } from './events/EventStreamProvider';
import useDataInitializer from './hooks/useDataInitializer';
import en from './locale/en.json';
import { prefSlice } from './preferences/preferenceSlice';

// The auth guard runs before any of these pages or the app shell can mount.
const skipPage = vi.hoisted(() => () => ({ default: () => null }));
vi.mock('./admin', skipPage);
vi.mock('./agents', skipPage);
vi.mock('./agents/SharedAgentGate', skipPage);
vi.mock('./activity', skipPage);
vi.mock('./Navigation', skipPage);
vi.mock('./components/ActionButtons', skipPage);
vi.mock('./conversation/Conversation', skipPage);
vi.mock('./conversation/SharedConversation', () => ({
  SharedConversation: () => null,
}));
vi.mock('./settings', skipPage);
vi.mock('./settings/Teams', skipPage);
vi.mock('./hooks/useDataInitializer', () => ({ default: vi.fn() }));
vi.mock('./events/EventStreamProvider', () => ({
  EventStreamProvider: vi.fn(() => null),
}));

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

it('offers a page retry instead of opening a deep link before the auth mode is known', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => undefined);
  vi.spyOn(userService, 'getConfig').mockResolvedValue({
    ok: false,
    status: 503,
  });
  const getMe = vi.spyOn(userService, 'getMe').mockResolvedValue({ ok: false });
  const reload = vi
    .spyOn(window.location, 'reload')
    .mockImplementation(() => undefined);
  const page = '/settings/access?tab=users#help';
  window.history.replaceState(null, '', page);
  const store = configureStore({ reducer: { preference: prefSlice.reducer } });
  const container = document.createElement('div');
  const root = createRoot(container);
  try {
    await act(async () =>
      root.render(
        <Provider store={store}>
          <BrowserRouter>
            <App />
          </BrowserRouter>
        </Provider>,
      ),
    );
    const alert = container.querySelector('[role="alert"]');
    expect(alert?.querySelector('h1')?.textContent).toBe(
      en.auth.configLoadError,
    );
    expect(getMe).not.toHaveBeenCalled();
    expect(useDataInitializer).toHaveBeenCalledWith(true, null);
    expect(
      vi.mocked(useDataInitializer).mock.calls.every(([blocked]) => blocked),
    ).toBe(true);
    expect(EventStreamProvider).not.toHaveBeenCalled();
    expect(reload).not.toHaveBeenCalled();
    const retry = alert?.querySelector('button');
    expect(retry?.textContent).toBe(en.retry);
    act(() => retry?.click());
    expect(reload).toHaveBeenCalledTimes(1);
    expect(window.location.href).toBe(window.location.origin + page);
  } finally {
    act(() => root.unmount());
    window.history.replaceState(null, '', '/');
    localStorage.clear();
    vi.restoreAllMocks();
  }
});
