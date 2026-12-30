import { configureStore } from '@reduxjs/toolkit';
import { beforeEach, describe, expect, it } from 'vitest';

import foldersReducer, {
  loadFolders,
} from '../components/folders/foldersSlice';
import type { Doc } from '../models/misc';
import type { Model } from '../models/types';
import { getStoredRecentFolders } from './preferenceApi';
import type { RootState } from '../store';
import reducer, {
  appendConversations,
  clearRoles,
  CONVERSATIONS_PAGE_SIZE,
  removeConversation,
  renameConversation,
  setConversationsHead,
  setConversationsLoading,
  modelsLoadFailed,
  prefListenerMiddleware,
  receiveConversations,
  selectAnalyticsEnabled,
  selectAnalyticsMaxOverlapping,
  selectAnalyticsMaxTopics,
  selectAvailableModels,
  selectIsAdmin,
  selectRoles,
  selectRolesResolved,
  selectSelectedFolders,
  selectSelectedModel,
  selectTtsAvailable,
  selectVectorStore,
  setAnalyticsAvailability,
  setAuthRequired,
  setAvailableModels,
  setRoles,
  setSelectedFolders,
  setSelectedModel,
  setSourceDocs,
  setSpeechAvailability,
  setToken,
  setVectorStore,
  vectorStoreInfo,
} from './preferenceSlice';
import { switchWorkspace } from '../workspace/workspaceSlice';

const baseState = () => reducer(undefined, { type: '@@INIT' });

describe('preference roles reducer', () => {
  it('starts unresolved with no roles', () => {
    const state = baseState();
    expect(state.roles).toEqual([]);
    expect(state.rolesResolved).toBe(false);
  });

  it('setRoles stores roles and marks resolved', () => {
    const state = reducer(baseState(), setRoles(['user', 'admin']));
    expect(state.roles).toEqual(['user', 'admin']);
    expect(state.rolesResolved).toBe(true);
  });

  it('clearRoles resets roles and resolution', () => {
    const granted = reducer(baseState(), setRoles(['admin']));
    const state = reducer(granted, clearRoles());
    expect(state.roles).toEqual([]);
    expect(state.rolesResolved).toBe(false);
  });
});

const stateWith = (roles: string[], rolesResolved = true) =>
  ({ preference: { roles, rolesResolved } }) as unknown as RootState;

describe('roles selectors', () => {
  it('selectIsAdmin is true only when admin is present', () => {
    expect(selectIsAdmin(stateWith(['admin', 'user']))).toBe(true);
    expect(selectIsAdmin(stateWith(['user']))).toBe(false);
    expect(selectIsAdmin(stateWith([]))).toBe(false);
  });

  it('selectRoles and selectRolesResolved read state', () => {
    expect(selectRoles(stateWith(['user']))).toEqual(['user']);
    expect(selectRolesResolved(stateWith(['user'], false))).toBe(false);
  });
});

const sourceDoc = (overrides: Partial<Doc>): Doc => ({
  name: 'doc',
  date: '2026-01-01',
  model: 'm',
  ...overrides,
});

const storeWithListener = () =>
  configureStore({
    reducer: { preference: reducer },
    middleware: (getDefault) =>
      getDefault().prepend(prefListenerMiddleware.middleware),
  });

describe('setSourceDocs reconciler', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  it('prunes a stored selection when the source list comes back empty', () => {
    const stored = [sourceDoc({ id: 'gone', name: 'Deleted' })];
    localStorage.setItem('DocsGPTRecentDocs', JSON.stringify(stored));
    const store = storeWithListener();

    store.dispatch(setSourceDocs([]));

    expect(store.getState().preference.selectedDocs).toEqual([]);
    expect(localStorage.getItem('DocsGPTRecentDocs')).toBeNull();
  });

  it('keeps a stored selection that is still in the list', () => {
    const kept = sourceDoc({ id: 'kept', name: 'Kept' });
    localStorage.setItem('DocsGPTRecentDocs', JSON.stringify([kept]));
    const store = storeWithListener();

    store.dispatch(setSourceDocs([kept, sourceDoc({ id: 'other' })]));

    expect(store.getState().preference.selectedDocs).toEqual([kept]);
  });

  it('leaves the selection alone while the list has not loaded', () => {
    const stored = [sourceDoc({ id: 'pending' })];
    localStorage.setItem('DocsGPTRecentDocs', JSON.stringify(stored));
    const store = storeWithListener();

    store.dispatch(setSourceDocs(null));

    expect(localStorage.getItem('DocsGPTRecentDocs')).not.toBeNull();
  });
});

// The empty chat's suggestions wait for these lists; a failed fetch has to
// read differently from one not answered yet.
describe('failed list loads', () => {
  it('marks the source list failed when its fetch returned nothing', () => {
    expect(baseState().sourceDocsFailed).toBe(false);
    const failed = reducer(baseState(), setSourceDocs(null));
    expect(failed.sourceDocsFailed).toBe(true);
    expect(reducer(failed, setSourceDocs([])).sourceDocsFailed).toBe(false);
  });

  it('marks the chat list failed until a fetch answers', () => {
    expect(baseState().conversations.failed).toBeFalsy();
    const failed = reducer(
      baseState(),
      receiveConversations({ data: null, loading: false }),
    );
    expect(failed.conversations).toEqual({
      data: null,
      loading: false,
      failed: true,
    });
    const listed = reducer(
      failed,
      receiveConversations({ data: [], loading: false }),
    );
    expect(listed.conversations.failed).toBeFalsy();
  });
});

describe('conversation list paging', () => {
  const conv = (i: number) => ({
    id: `c${i}`,
    name: `chat ${i}`,
    agent_id: null,
    // Newest first: a higher index is older.
    date: new Date(Date.UTC(2026, 8, 30) - i * 60_000).toISOString(),
  });
  const range = (from: number, n: number) =>
    Array.from({ length: n }, (_, i) => conv(from + i));
  const ids = (state: ReturnType<typeof baseState>) =>
    (state.conversations.data ?? []).map((c) => c.id);
  const full = CONVERSATIONS_PAGE_SIZE;

  it('a full newest page may have older chats; a short one is the whole list', () => {
    let state = reducer(baseState(), setConversationsHead(range(0, full)));
    expect(state.conversations.hasMore).toBe(true);
    state = reducer(state, setConversationsHead(range(0, 3)));
    expect(ids(state)).toEqual(['c0', 'c1', 'c2']);
    expect(state.conversations.hasMore).toBe(false);
  });

  it('appends an older page without repeats, and a short one ends the list', () => {
    let state = reducer(baseState(), setConversationsHead(range(0, full)));
    state = reducer(state, appendConversations(range(full - 1, 10)));
    expect(ids(state)).toHaveLength(full + 9);
    expect(new Set(ids(state)).size).toBe(full + 9);
    expect(state.conversations.hasMore).toBe(false);
  });

  // A new chat or a rename re-fetches the newest page; the older chats
  // already scrolled to stay, so the list doesn't snap back to 30.
  it('a refreshed newest page keeps the older chats already loaded', () => {
    let state = reducer(baseState(), setConversationsHead(range(0, full)));
    state = reducer(state, appendConversations(range(full, full)));
    const fresh = [{ ...conv(-1), id: 'new' }, ...range(0, full - 1)];
    state = reducer(state, setConversationsHead(fresh));
    expect(ids(state)[0]).toBe('new');
    expect(ids(state)).toHaveLength(2 * full + 1);
    expect(state.conversations.hasMore).toBe(true);
  });

  it('removes a deleted chat wherever it is in the list', () => {
    let state = reducer(baseState(), setConversationsHead(range(0, full)));
    state = reducer(state, appendConversations(range(full, 5)));
    state = reducer(state, removeConversation(`c${full + 2}`));
    expect(ids(state)).not.toContain(`c${full + 2}`);
    expect(ids(state)).toHaveLength(full + 4);
  });

  // Deleting refreshes the newest page; flagging the list as loading must not
  // put back a chat removed past the first page, or the merge keeps it.
  it('a deleted older chat stays gone through the refresh that follows', () => {
    let state = reducer(baseState(), setConversationsHead(range(0, full)));
    state = reducer(state, appendConversations(range(full, full)));
    const gone = `c${full + 15}`;
    state = reducer(state, removeConversation(gone));
    state = reducer(state, setConversationsLoading(true));
    expect(state.conversations.loading).toBe(true);
    state = reducer(state, setConversationsHead(range(0, full)));
    expect(ids(state)).not.toContain(gone);
    expect(ids(state)).toHaveLength(2 * full - 1);
    expect(state.conversations.loading).toBe(false);
  });

  // A rename keeps the chat's date, so a chat past the first page is never
  // in the refreshed newest page; the new name has to be written here.
  it('renames a chat wherever it is in the list', () => {
    let state = reducer(baseState(), setConversationsHead(range(0, full)));
    state = reducer(state, appendConversations(range(full, 5)));
    const id = `c${full + 3}`;
    state = reducer(state, renameConversation({ id, name: 'Renamed' }));
    state = reducer(state, setConversationsHead(range(0, full)));
    const chat = state.conversations.data?.find((c) => c.id === id);
    expect(chat?.name).toBe('Renamed');
    expect(ids(state)).toHaveLength(full + 5);
  });
});

describe('text-to-speech availability', () => {
  const ttsFor = (actions: Parameters<typeof reducer>[1][]) =>
    selectTtsAvailable({
      preference: actions.reduce(reducer, baseState()),
    } as RootState);

  it('is offered on an instance without auth', () => {
    expect(ttsFor([setAuthRequired(false)])).toBe(true);
  });

  it('is hidden from a signed-out viewer when the server requires auth', () => {
    expect(ttsFor([setAuthRequired(true)])).toBe(false);
  });

  it('is offered to a signed-in user when the server requires auth', () => {
    expect(ttsFor([setAuthRequired(true), setToken('tok')])).toBe(true);
  });

  it('stays hidden when the server has it switched off', () => {
    expect(
      ttsFor([
        setToken('tok'),
        setSpeechAvailability({ tts: false, stt: true }),
      ]),
    ).toBe(false);
  });
});

// FX-9: /api/config is read once, at start (useDataInitializer); the flag
// and the editor's limits come from here.
describe('insights availability', () => {
  const root = (preference: ReturnType<typeof baseState>) =>
    ({ preference }) as unknown as RootState;

  it('is off, with the default limits, until /api/config loads', () => {
    const state = root(baseState());
    expect(selectAnalyticsEnabled(state)).toBe(false);
    expect(selectAnalyticsMaxTopics(state)).toBe(15);
    expect(selectAnalyticsMaxOverlapping(state)).toBe(20);
  });

  it("keeps the server's switch and limits", () => {
    const state = root(
      reducer(
        baseState(),
        setAnalyticsAvailability({
          enabled: true,
          maxTopics: 8,
          maxOverlapping: 0,
        }),
      ),
    );
    expect(selectAnalyticsEnabled(state)).toBe(true);
    expect(selectAnalyticsMaxTopics(state)).toBe(8);
    expect(selectAnalyticsMaxOverlapping(state)).toBe(0);
  });
});

describe('composer folder pick', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  const loaded = (folders: { id: string; name: string }[], type = 'source') =>
    loadFolders.fulfilled(
      folders.map((folder) => ({ ...folder, parent_id: null })),
      'req',
      { type: type as 'source', token: null },
    );

  it('keeps the picked folders across visits', () => {
    const store = storeWithListener();
    store.dispatch(setSelectedFolders([{ id: 'c', name: 'Carriers' }]));
    expect(getStoredRecentFolders()).toEqual([{ id: 'c', name: 'Carriers' }]);
    store.dispatch(setSelectedFolders([]));
    expect(localStorage.getItem('DocsGPTRecentFolders')).toBeNull();
  });

  it('follows a rename and drops a deleted folder when the folders load', () => {
    const store = storeWithListener();
    store.dispatch(
      setSelectedFolders([
        { id: 'c', name: 'Carriers' },
        { id: 'gone', name: 'Old' },
      ]),
    );
    store.dispatch(loaded([{ id: 'c', name: 'Carrier docs' }]));
    expect(selectSelectedFolders(store.getState() as RootState)).toEqual([
      { id: 'c', name: 'Carrier docs' },
    ]);
  });

  it('follows the one tree whichever page loaded it', () => {
    const store = storeWithListener();
    store.dispatch(setSelectedFolders([{ id: 'c', name: 'Carriers' }]));
    store.dispatch(loaded([{ id: 'c', name: 'Carrier docs' }], 'agent'));
    expect(selectSelectedFolders(store.getState() as RootState)).toEqual([
      { id: 'c', name: 'Carrier docs' },
    ]);
  });

  it('follows the newer of two overlapping loads, whichever answers last', () => {
    const store = configureStore({
      reducer: { preference: reducer, folders: foldersReducer },
      middleware: (getDefault) =>
        getDefault().prepend(prefListenerMiddleware.middleware),
    });
    store.dispatch(setSelectedFolders([{ id: 'c', name: 'Carriers' }]));
    const arg = { token: null };
    store.dispatch(loadFolders.pending('older', arg));
    store.dispatch(loadFolders.pending('newer', arg));
    store.dispatch(
      loadFolders.fulfilled(
        [{ id: 'c', name: 'Carrier docs', parent_id: null }],
        'newer',
        arg,
      ),
    );
    // The older load, from before the folder existed, answers last.
    store.dispatch(loadFolders.fulfilled([], 'older', arg));
    expect(selectSelectedFolders(store.getState() as RootState)).toEqual([
      { id: 'c', name: 'Carrier docs' },
    ]);
    expect(getStoredRecentFolders()).toEqual([
      { id: 'c', name: 'Carrier docs' },
    ]);
  });

  it('reads malformed storage as no folders', () => {
    localStorage.setItem('DocsGPTRecentFolders', '{"id":1}');
    expect(getStoredRecentFolders()).toEqual([]);
    localStorage.setItem('DocsGPTRecentFolders', 'nope');
    expect(getStoredRecentFolders()).toEqual([]);
  });
});

describe('model pick across a workspace switch', () => {
  beforeEach(() => {
    localStorage.clear();
  });

  const model = (id: string, source: Model['source']): Model => ({
    id,
    value: id,
    provider: 'openai',
    display_name: id,
    context_window: 128000,
    supported_attachment_types: [],
    supports_tools: true,
    supports_structured_output: true,
    supports_streaming: true,
    source,
  });

  it('leaves a clean profile unselected without a usable default', () => {
    const store = storeWithListener();
    store.dispatch(setAvailableModels([model('alternative', 'builtin')], null));
    expect(store.getState().preference.selectedModel).toBeNull();
    store.dispatch(
      setAvailableModels([model('alternative', 'builtin')], 'gone'),
    );
    expect(store.getState().preference.selectedModel).toBeNull();
    expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
  });

  it('uses the specified default without persisting it as a choice', () => {
    const store = storeWithListener();
    const models = [
      model('alternative', 'builtin'),
      model('default', 'builtin'),
    ];
    store.dispatch(setAvailableModels(models, 'default'));
    expect(store.getState().preference.selectedModel?.id).toBe('default');
    expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
    store.dispatch(setAvailableModels(models, null));
    expect(store.getState().preference.selectedModel).toBeNull();
    store.dispatch(setAvailableModels(models, 'alternative'));
    expect(store.getState().preference.selectedModel?.id).toBe('alternative');
    expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
  });

  it('refreshes a saved model’s label and capabilities from the catalogue', () => {
    const store = storeWithListener();
    const current = model('alternative', 'builtin');
    localStorage.setItem(
      'DocsGPTSelectedModel',
      JSON.stringify({
        ...current,
        display_name: 'stale',
        supports_tools: false,
      }),
    );
    store.dispatch(
      setAvailableModels([model('default', 'builtin'), current], 'default'),
    );
    expect(store.getState().preference.selectedModel).toEqual(current);
    expect(JSON.parse(localStorage.getItem('DocsGPTSelectedModel')!)).toEqual(
      current,
    );
  });

  it.each([{ listed: [] }, { listed: [model('different', 'builtin')] }])(
    'clears a disabled or removed choice from memory and storage, even after an empty response (%#)',
    ({ listed }) => {
      const store = storeWithListener();
      store.dispatch(setSelectedModel(model('docsgpt-local', 'builtin')));
      store.dispatch(setAvailableModels(listed));
      expect(store.getState().preference.selectedModel).toBeNull();
      expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
    },
  );

  it('drops a stale stored id without substituting an unrelated default', () => {
    const store = storeWithListener();
    localStorage.setItem(
      'DocsGPTSelectedModel',
      JSON.stringify({ id: 'docsgpt-local' }),
    );
    store.dispatch(
      setAvailableModels([model('default', 'builtin')], 'default'),
    );
    expect(store.getState().preference.selectedModel).toBeNull();
    expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
  });

  it.each(['user', 'team', 'builtin'] as const)(
    'requires a deliberate choice after a selected %s model disappears, across refreshes and reloads',
    (source) => {
      const hosted = model('docsgpt-local', 'builtin');
      const chosen = model('chosen', source);
      const store = storeWithListener();
      store.dispatch(setAvailableModels([hosted, chosen], hosted.id));
      store.dispatch(setSelectedModel(chosen));

      // Disabling a model refreshes Settings, then opening chat loads the
      // catalogue again. Neither response authorizes a different model.
      store.dispatch(setAvailableModels([hosted], hosted.id));
      expect(store.getState().preference.selectedModel).toBeNull();
      expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
      store.dispatch(setAvailableModels([hosted], hosted.id));
      expect(store.getState().preference.selectedModel).toBeNull();

      const reloaded = storeWithListener();
      reloaded.dispatch(setSelectedModel(null));
      reloaded.dispatch(setAvailableModels([hosted, chosen], hosted.id));
      expect(reloaded.getState().preference.selectedModel).toBeNull();
      expect(reloaded.getState().preference.availableModels).toEqual([
        hosted,
        chosen,
      ]);
      reloaded.dispatch(setSelectedModel(chosen));
      const reopened = storeWithListener();
      reopened.dispatch(setAvailableModels([hosted, chosen], hosted.id));
      expect(reopened.getState().preference.selectedModel).toEqual(chosen);
    },
  );

  describe('while the model list cannot be loaded', () => {
    const save = (id: string) =>
      localStorage.setItem(
        'DocsGPTSelectedModel',
        JSON.stringify({ id, display_name: 'Saved model' }),
      );
    const fallback = (store: ReturnType<typeof storeWithListener>) =>
      store.getState().preference.modelFallback;

    it('names the saved choice, and leaves the default to the server without one', () => {
      const store = storeWithListener();
      store.dispatch(modelsLoadFailed());
      expect(fallback(store)).toEqual({ modelId: null, name: null });
      save('chosen');
      store.dispatch(modelsLoadFailed());
      expect(fallback(store)).toEqual({
        modelId: 'chosen',
        name: 'Saved model',
      });
      // The list settles it.
      const chosen = model('chosen', 'builtin');
      store.dispatch(setAvailableModels([chosen], null));
      expect(fallback(store)).toBeNull();
      expect(store.getState().preference.selectedModel).toEqual(chosen);
    });

    it('names nothing while the user has to pick a model', () => {
      const store = storeWithListener();
      store.dispatch(modelsLoadFailed({ requireChoice: true }));
      expect(fallback(store)).toBeNull();
      // A known list with nothing selected is a pick still to make.
      store.dispatch(setAvailableModels([model('other', 'builtin')], null));
      store.dispatch(modelsLoadFailed());
      expect(fallback(store)).toBeNull();
      localStorage.setItem('DocsGPTModelSelectionRequired', 'true');
      const reloaded = storeWithListener();
      reloaded.dispatch(modelsLoadFailed());
      expect(fallback(reloaded)).toBeNull();
    });

    it('drops the destination on a workspace switch', () => {
      const store = storeWithListener();
      store.dispatch(modelsLoadFailed());
      store.dispatch(switchWorkspace('t1'));
      expect(fallback(store)).toBeNull();
    });
  });

  it('keeps a stale saved id from inheriting the default after an empty catalogue and a reload', () => {
    localStorage.setItem(
      'DocsGPTSelectedModel',
      JSON.stringify({ id: 'removed' }),
    );
    storeWithListener().dispatch(setAvailableModels([], null));
    const reloaded = storeWithListener();
    const hosted = model('docsgpt-local', 'builtin');
    reloaded.dispatch(setAvailableModels([hosted], hosted.id));
    expect(reloaded.getState().preference.selectedModel).toBeNull();
    reloaded.dispatch(setSelectedModel(hosted));
    expect(JSON.parse(localStorage.getItem('DocsGPTSelectedModel')!)).toEqual(
      hosted,
    );
  });

  it.each(['not json', 'null', '{}', '{"id":42}'])(
    'discards malformed model storage %s',
    (value) => {
      localStorage.setItem('DocsGPTSelectedModel', value);
      const store = storeWithListener();
      store.dispatch(
        setAvailableModels([model('alternative', 'builtin')], null),
      );
      expect(store.getState().preference.selectedModel).toBeNull();
      expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
    },
  );

  it('restores a saved built-in only when the destination catalogue arrives after a switch at startup', async () => {
    const alternative = model('alternative', 'builtin');
    localStorage.setItem(
      'DocsGPTSelectedModel',
      JSON.stringify({ ...alternative, display_name: 'Outdated name' }),
    );
    // A reload on Agents creates the app store without loading chat models.
    const { default: store } = await import('../store');
    expect(selectSelectedModel(store.getState())).toBeNull();
    store.dispatch(switchWorkspace('team-b'));
    expect(selectSelectedModel(store.getState())).toBeNull();
    expect(selectAvailableModels(store.getState())).toEqual([]);

    const hosted = model('docsgpt-local', 'builtin');
    store.dispatch(setAvailableModels([hosted, alternative], hosted.id));
    expect(selectSelectedModel(store.getState())).toEqual(alternative);
    expect(JSON.parse(localStorage.getItem('DocsGPTSelectedModel')!)).toEqual(
      alternative,
    );
  });

  it('can validate a legacy saved id as a built-in after multiple switches before loading', () => {
    localStorage.setItem(
      'DocsGPTSelectedModel',
      JSON.stringify({ id: 'alternative' }),
    );
    const store = storeWithListener();
    store.dispatch(switchWorkspace('team-a'));
    store.dispatch(switchWorkspace('team-b'));
    const alternative = model('alternative', 'builtin');
    store.dispatch(setAvailableModels([alternative], null));
    expect(store.getState().preference.selectedModel).toEqual(alternative);
  });

  it.each(['user', 'team', 'builtin', 'legacy'] as const)(
    'never restores a pending %s choice as a custom model in another workspace',
    (source) => {
      localStorage.setItem(
        'DocsGPTSelectedModel',
        JSON.stringify(
          model('custom', source === 'legacy' ? undefined : source),
        ),
      );
      const store = storeWithListener();
      store.dispatch(switchWorkspace('team-b'));
      const hosted = model('docsgpt-local', 'builtin');
      store.dispatch(
        setAvailableModels([hosted, model('custom', 'team')], hosted.id),
      );
      expect(store.getState().preference.selectedModel).toBeNull();
      expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
    },
  );

  it('still follows the destination default after a switch on a clean profile', () => {
    const store = storeWithListener();
    store.dispatch(switchWorkspace('team-b'));
    const hosted = model('docsgpt-local', 'builtin');
    store.dispatch(setAvailableModels([hosted], hosted.id));
    expect(store.getState().preference.selectedModel).toEqual(hosted);
    expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
  });

  it("drops a custom model the new workspace can't use, here and in storage", () => {
    for (const source of ['user', 'team'] as const) {
      const store = storeWithListener();
      store.dispatch(setAvailableModels([model('m1', source)]));
      store.dispatch(setSelectedModel(model('m1', source)));
      store.dispatch(switchWorkspace('team-b'));
      const state = store.getState() as RootState;
      expect(selectSelectedModel(state)).toBeNull();
      expect(selectAvailableModels(state)).toEqual([]);
      expect(localStorage.getItem('DocsGPTSelectedModel')).toBeNull();
      const hosted = model('docsgpt-local', 'builtin');
      store.dispatch(setAvailableModels([hosted], hosted.id));
      expect(store.getState().preference.selectedModel).toBeNull();
    }
  });

  it('keeps a built-in model, which every workspace offers', () => {
    const store = storeWithListener();
    store.dispatch(setSelectedModel(model('gpt', 'builtin')));
    store.dispatch(switchWorkspace('team-b'));
    expect(selectSelectedModel(store.getState() as RootState)?.id).toBe('gpt');
    expect(
      JSON.parse(localStorage.getItem('DocsGPTSelectedModel') ?? 'null')?.id,
    ).toBe('gpt');
  });
});

describe('vector store (/api/config vector_store)', () => {
  const pgvector = {
    name: 'pgvector',
    tier: 'full',
    capabilities: ['graphrag', 'keyword_search', 'score_threshold'],
  };

  it('reads the store, its tier and capabilities', () => {
    expect(vectorStoreInfo({ vector_store: pgvector })).toEqual(pgvector);
  });

  it('is unknown for a backend that does not send it, or sends it malformed', () => {
    expect(vectorStoreInfo({})).toBeNull();
    expect(vectorStoreInfo(null)).toBeNull();
    expect(vectorStoreInfo({ vector_store: { name: 'faiss' } })).toBeNull();
    expect(
      vectorStoreInfo({
        vector_store: { name: 'faiss', tier: 'standard', capabilities: [1] },
      }),
    ).toBeNull();
  });

  it('is kept in the preference state, unknown until the config loads', () => {
    const store = configureStore({ reducer: { preference: reducer } });
    expect(selectVectorStore(store.getState() as RootState)).toBeNull();
    store.dispatch(setVectorStore(pgvector));
    expect(selectVectorStore(store.getState() as RootState)).toEqual(pgvector);
  });
});
