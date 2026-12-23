import { configureStore } from '@reduxjs/toolkit';
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Provider } from 'react-redux';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { Query } from './conversationModels';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));
vi.mock('../api/services/conversationService', () => ({
  default: {
    getSharedConversation: async () =>
      new Response(
        JSON.stringify({
          success: true,
          title: 'Carrier onboarding',
          timestamp: '2026-12-22T08:41:00Z',
          queries: [{ prompt: 'the shared question', response: 'hi' }],
          api_key: 'key',
        }),
      ),
  },
}));
vi.mock('../components/MessageInput', () => ({ default: () => null }));
vi.mock('./ConversationMessages', () => ({
  default: ({ queries }: { queries: Query[] }) => (
    <ul>
      {queries.map((query, index) => (
        <li key={index}>{query.prompt}</li>
      ))}
    </ul>
  ),
}));

import { SharedConversation } from './SharedConversation';
import sharedConversation from './sharedConversationSlice';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

describe('a visit to a shared chat', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });
  afterEach(() => {
    act(() => root.unmount());
    container.remove();
    localStorage.clear();
  });

  it('starts with the shared chat only, not follow-ups saved by an earlier version', async () => {
    localStorage.setItem(
      'link-1',
      JSON.stringify([{ prompt: 'an old follow-up', response: 'x' }]),
    );
    const store = configureStore({
      reducer: {
        sharedConversation,
        preference: (state = { token: null }) => state,
        upload: (state = { attachments: [] }) => state,
        workspace: (state = { current: 'personal' }) => state,
      },
    });
    await act(async () =>
      root.render(
        <Provider store={store}>
          <MemoryRouter initialEntries={['/share/link-1']}>
            <Routes>
              <Route
                path="/share/:identifier"
                element={<SharedConversation />}
              />
            </Routes>
          </MemoryRouter>
        </Provider>,
      ),
    );
    await vi.waitFor(() =>
      expect(
        Array.from(container.querySelectorAll('li')).map(
          (item) => item.textContent,
        ),
      ).toEqual(['the shared question']),
    );
    expect(store.getState().sharedConversation.conversationId).toBeNull();
  });
});
