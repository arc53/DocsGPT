import {
  createListenerMiddleware,
  createSlice,
  isAnyOf,
  PayloadAction,
} from '@reduxjs/toolkit';

import { MAX_OVERLAPPING, MAX_TOPICS } from '../agents/analyticsConfig';
import { loadFolders } from '../components/folders/foldersSlice';
import { Agent } from '../agents/types';
import type { TurnLimitDefaults } from '../agents/turnLimits';
import {
  DEFAULT_WORKFLOW_LIMITS,
  type WorkflowLimits,
} from '../agents/workflow/limits';
import { ActiveState, Doc, Prompt } from '../models/misc';
import { presetPrompts } from '../prompts/promptAccess';
import { RootState } from '../store';
import { switchWorkspace } from '../workspace/workspaceSlice';
import {
  getLocalRecentDocs,
  setLocalRecentDocs,
  setStoredRecentFolders,
  type SelectedFolder,
} from './preferenceApi';

import type { Model } from '../models/types';
import type { ConversationSummary } from './types';

/** Chats per request; a shorter page means the oldest chat is loaded. */
export const CONVERSATIONS_PAGE_SIZE = 30;

/** Whether `c` sorts after `last` in the list's (date, id) newest-first order. */
const isOlderThan = (
  c: ConversationSummary,
  last: ConversationSummary,
): boolean => {
  if (!c.date || !last.date) return false;
  if (c.date !== last.date) return c.date < last.date;
  return c.id < last.id;
};
/**
 * The vector store this instance runs (/api/config `vector_store`): its
 * name, tier (`full`, `standard` or `basic`) and capabilities, such as
 * `score_threshold`, `keyword_search` and `graphrag`. Controls a store can't
 * honour are hidden.
 */
export interface VectorStoreInfo {
  name: string;
  tier: string;
  capabilities: string[];
}

/** The `vector_store` of an /api/config answer; null when absent or malformed (an older backend). */
export function vectorStoreInfo(config: unknown): VectorStoreInfo | null {
  const store = (config as { vector_store?: unknown } | null)?.vector_store as
    Partial<VectorStoreInfo> | undefined;
  if (
    !store ||
    typeof store.name !== 'string' ||
    typeof store.tier !== 'string' ||
    !Array.isArray(store.capabilities) ||
    !store.capabilities.every((c) => typeof c === 'string')
  )
    return null;
  return {
    name: store.name,
    tier: store.tier,
    capabilities: store.capabilities,
  };
}

export interface Preference {
  prompt: { name: string; id: string; type: string };
  prompts: Prompt[];
  selectedDocs: Doc[];
  /**
   * Whole knowledge folders picked in the composer, sent as
   * `active_folders`; kept with their names so the pill reads before the
   * folder list loads.
   */
  selectedFolders: SelectedFolder[];
  sourceDocs: Doc[] | null;
  /** The last source list fetch failed; `sourceDocs` is then null. */
  sourceDocsFailed: boolean;
  conversations: {
    data: ConversationSummary[] | null;
    loading: boolean;
    /** The last newest-page fetch failed; `data` is then null. */
    failed?: boolean;
    /** Older chats exist past the last one loaded. */
    hasMore?: boolean;
  };
  token: string | null;
  modalState: ActiveState;
  paginatedDocuments: Doc[] | null;
  agents: Agent[] | null;
  sharedAgents: Agent[] | null;
  selectedAgent: Agent | null;
  selectedModel: Model | null;
  availableModels: Model[];
  /**
   * What a chat may send to while the model list can't be loaded: the saved
   * choice, or the instance default (`modelId` null) for a user who never
   * chose. The server checks it. Null while the list is known, or when the
   * user has to pick a model.
   */
  modelFallback: { modelId: string | null; name: string | null } | null;
  // RBAC roles for the current principal, fetched fresh from /api/user/me each
  // session (DB-authoritative — deliberately NOT persisted to localStorage, so
  // a demotion can't survive a reload). ``rolesResolved`` gates UI that must
  // not act before the first /me response (avoids a first-paint admin bounce).
  roles: string[];
  rolesResolved: boolean;
  // Speech features the server has switched on (/api/config). True until the
  // config loads, so a backend without these flags keeps showing the controls.
  ttsAvailable: boolean;
  sttAvailable: boolean;
  // The server rejects unauthenticated calls (/api/config ``requires_auth``).
  authRequired: boolean;
  // Share of the model's window a turn's attached files may take
  // (/api/config ``attachment_budget_share``); null until the config loads.
  attachmentBudgetShare: number | null;
  // The decision model may label conversations (/api/config
  // ``decision_analytics_enabled``); off until the config loads.
  analyticsEnabled: boolean;
  // The app may say that it draws visuals in answers (/api/config
  // ``visuals``: `on` or `no_scripts`); off until the config loads.
  visualsEnabled: boolean;
  // The agent editor's limits for the two kinds of topic (/api/config
  // ``analytics_max_topics`` / ``analytics_max_overlapping_topics``); the server's
  // defaults until the config loads.
  analyticsMaxTopics: number;
  analyticsMaxOverlapping: number;
  // The instance's per-turn limits, which the agent form's Tool rounds, Tool
  // time limit and Knowledge searches rows switch on at (/api/config
  // ``max_tool_iterations`` and the rest); null until the config loads.
  turnLimitDefaults: TurnLimitDefaults | null;
  /** Execution and file limits from /api/config, once loaded. */
  workflowLimits?: WorkflowLimits;
  // The vector store and what it can do (/api/config ``vector_store``); null
  // until the config loads, or from a backend that doesn't say.
  vectorStore: VectorStoreInfo | null;
}

const initialState: Preference = {
  prompt: { name: 'default', id: 'default', type: 'public' },
  prompts: presetPrompts(),
  selectedDocs: [],
  selectedFolders: [],
  sourceDocs: null,
  sourceDocsFailed: false,
  conversations: {
    data: null,
    loading: false,
  },
  token: localStorage.getItem('authToken') || null,
  modalState: 'INACTIVE',
  paginatedDocuments: null,
  agents: null,
  sharedAgents: null,
  selectedAgent: null,
  selectedModel: null,
  availableModels: [],
  modelFallback: null,
  roles: [],
  rolesResolved: false,
  ttsAvailable: true,
  sttAvailable: true,
  authRequired: false,
  attachmentBudgetShare: null,
  analyticsEnabled: false,
  visualsEnabled: false,
  analyticsMaxTopics: MAX_TOPICS,
  analyticsMaxOverlapping: MAX_OVERLAPPING,
  turnLimitDefaults: null,
  vectorStore: null,
};

const SELECTED_MODEL_KEY = 'DocsGPTSelectedModel';
const MODEL_SELECTION_REQUIRED_KEY = 'DocsGPTModelSelectionRequired';

// A missing choice on a clean profile follows the server default. A choice
// that disappeared must stay empty, even after the stale model is forgotten.
type StoredModelChoice =
  { id: string; source?: Model['source']; name?: string } | 'reselect' | null;

function storedModelChoice(): StoredModelChoice {
  try {
    if (localStorage.getItem(MODEL_SELECTION_REQUIRED_KEY) === 'true')
      return 'reselect';
    const saved = JSON.parse(
      localStorage.getItem(SELECTED_MODEL_KEY) ?? 'null',
    );
    return typeof saved?.id === 'string' && saved.id.trim()
      ? { id: saved.id, source: saved.source, name: saved.display_name }
      : null;
  } catch {
    return null;
  }
}

function requireModelSelection() {
  localStorage.setItem(MODEL_SELECTION_REQUIRED_KEY, 'true');
  localStorage.removeItem(SELECTED_MODEL_KEY);
}

export const prefSlice = createSlice({
  name: 'preference',
  initialState,
  reducers: {
    setSelectedDocs: (state, action) => {
      state.selectedDocs = action.payload;
    },
    setSelectedFolders: (state, action: PayloadAction<SelectedFolder[]>) => {
      state.selectedFolders = action.payload;
    },
    /** A source list fetch's answer; null when it failed. */
    setSourceDocs: (state, action) => {
      state.sourceDocs = action.payload;
      state.sourceDocsFailed = action.payload === null;
    },
    setPaginatedDocuments: (state, action) => {
      state.paginatedDocuments = action.payload;
    },
    setConversations: (state, action) => {
      state.conversations = action.payload;
    },
    /** Flags a fetch in flight without touching the chats already listed. */
    setConversationsLoading: (state, action: PayloadAction<boolean>) => {
      state.conversations.loading = action.payload;
    },
    /**
     * The newest page, fetched again after a new chat, a rename or a
     * delete. It replaces the top of the list and keeps the older chats
     * already scrolled to; a short page is the whole list.
     */
    setConversationsHead: (
      state,
      action: PayloadAction<ConversationSummary[]>,
    ) => {
      const head = action.payload;
      const existing = state.conversations.data ?? [];
      if (head.length < CONVERSATIONS_PAGE_SIZE) {
        state.conversations = { data: head, loading: false, hasMore: false };
        return;
      }
      const last = head[head.length - 1];
      const inHead = new Set(head.map((c) => c.id));
      const older = existing.filter(
        (c) => !inHead.has(c.id) && isOlderThan(c, last),
      );
      state.conversations = {
        data: [...head, ...older],
        loading: false,
        hasMore: older.length ? (state.conversations.hasMore ?? true) : true,
      };
    },
    /** A newest-page fetch: merged in as above, or cleared when it failed. */
    receiveConversations: (
      state,
      action: PayloadAction<{
        data: ConversationSummary[] | null;
        loading: boolean;
        requestedAt?: number;
      }>,
    ) => {
      if (!action.payload.data) {
        state.conversations = { data: null, loading: false, failed: true };
        return;
      }
      prefSlice.caseReducers.setConversationsHead(state, {
        type: 'preference/setConversationsHead',
        payload: action.payload.data,
      });
    },
    /**
     * An older page, loaded as the sidebar's end scrolls into view.
     * `requestedAt`, when its request went out, orders its unread marks.
     */
    appendConversations: {
      reducer: (
        state,
        action: PayloadAction<
          ConversationSummary[],
          string,
          { requestedAt?: number }
        >,
      ) => {
        const existing = state.conversations.data ?? [];
        const seen = new Set(existing.map((c) => c.id));
        state.conversations.data = [
          ...existing,
          ...action.payload.filter((c) => !seen.has(c.id)),
        ];
        state.conversations.hasMore =
          action.payload.length >= CONVERSATIONS_PAGE_SIZE;
      },
      prepare: (list: ConversationSummary[], requestedAt?: number) => ({
        payload: list,
        meta: { requestedAt },
      }),
    },
    removeConversation: (state, action: PayloadAction<string>) => {
      if (!state.conversations.data) return;
      state.conversations.data = state.conversations.data.filter(
        (c) => c.id !== action.payload,
      );
    },
    /** Every conversation was deleted: the list is empty, with no more pages. */
    removeAllConversations: (state) => {
      state.conversations = { data: [], loading: false, hasMore: false };
    },
    /** A rename keeps the chat's place, so it is applied here, not refetched. */
    renameConversation: (
      state,
      action: PayloadAction<{ id: string; name: string }>,
    ) => {
      const chat = state.conversations.data?.find(
        (c) => c.id === action.payload.id,
      );
      if (chat) chat.name = action.payload.name;
    },
    setToken: (state, action) => {
      state.token = action.payload;
    },
    setPrompt: (state, action) => {
      state.prompt = action.payload;
    },
    setPrompts: (state, action: PayloadAction<Prompt[]>) => {
      state.prompts = action.payload;
    },
    setModalStateDeleteConv: (state, action: PayloadAction<ActiveState>) => {
      state.modalState = action.payload;
    },
    setAgents: (state, action) => {
      state.agents = action.payload;
    },
    setSharedAgents: (state, action) => {
      state.sharedAgents = action.payload;
    },
    setSelectedAgent: (state, action) => {
      state.selectedAgent = action.payload;
    },
    setSelectedModel: (state, action: PayloadAction<Model | null>) => {
      state.selectedModel = action.payload;
      state.modelFallback = null;
    },
    setAvailableModels: {
      prepare(models: Model[], defaultModelId?: string | null) {
        return {
          payload: models,
          meta: { choice: storedModelChoice(), defaultModelId },
        };
      },
      reducer(
        state,
        action: PayloadAction<
          Model[],
          string,
          { choice: StoredModelChoice; defaultModelId?: string | null }
        >,
      ) {
        const { choice, defaultModelId } = action.meta;
        state.availableModels = action.payload;
        state.modelFallback = null;
        if (choice === 'reselect') {
          state.selectedModel = null;
          return;
        }
        // A list-only refresh can keep the current choice.
        const id =
          choice?.id ??
          (defaultModelId === undefined
            ? state.selectedModel?.id
            : defaultModelId);
        // Storage can constrain the match, but only the current catalogue
        // can supply a model and its capabilities.
        state.selectedModel =
          action.payload.find(
            (model) =>
              model.id === id &&
              (!choice?.source ||
                (model.source ?? 'builtin') === choice.source),
          ) ?? null;
      },
    },
    /**
     * The model list couldn't be loaded. Only a destination the user already
     * had is kept. `requireChoice` (a refused model) and a list that is known
     * but has nothing selected both still wait for a pick.
     */
    modelsLoadFailed: {
      prepare({ requireChoice = false }: { requireChoice?: boolean } = {}) {
        return {
          payload: undefined,
          meta: { choice: storedModelChoice(), requireChoice },
        };
      },
      reducer(
        state,
        action: PayloadAction<
          undefined,
          string,
          { choice: StoredModelChoice; requireChoice: boolean }
        >,
      ) {
        const { choice, requireChoice } = action.meta;
        state.modelFallback =
          requireChoice ||
          choice === 'reselect' ||
          state.selectedModel ||
          state.availableModels.length > 0
            ? null
            : { modelId: choice?.id ?? null, name: choice?.name ?? null };
      },
    },
    setRoles: (state, action: PayloadAction<string[]>) => {
      state.roles = action.payload;
      state.rolesResolved = true;
    },
    clearRoles: (state) => {
      state.roles = [];
      state.rolesResolved = false;
    },
    setSpeechAvailability: (
      state,
      action: PayloadAction<{ tts: boolean; stt: boolean }>,
    ) => {
      state.ttsAvailable = action.payload.tts;
      state.sttAvailable = action.payload.stt;
    },
    setAuthRequired: (state, action: PayloadAction<boolean>) => {
      state.authRequired = action.payload;
    },
    setVisualsEnabled: (state, action: PayloadAction<boolean>) => {
      state.visualsEnabled = action.payload;
    },
    setAttachmentBudgetShare: (state, action: PayloadAction<number | null>) => {
      state.attachmentBudgetShare = action.payload;
    },
    setVectorStore: (state, action: PayloadAction<VectorStoreInfo | null>) => {
      state.vectorStore = action.payload;
    },
    setAnalyticsAvailability: (
      state,
      action: PayloadAction<{
        enabled: boolean;
        maxTopics: number;
        maxOverlapping: number;
      }>,
    ) => {
      state.analyticsEnabled = action.payload.enabled;
      state.analyticsMaxTopics = action.payload.maxTopics;
      state.analyticsMaxOverlapping = action.payload.maxOverlapping;
    },
    setTurnLimitDefaults: (state, action: PayloadAction<TurnLimitDefaults>) => {
      state.turnLimitDefaults = action.payload;
    },
    setWorkflowLimits: (state, action: PayloadAction<WorkflowLimits>) => {
      state.workflowLimits = action.payload;
    },
  },
  extraReducers: (builder) => {
    // Lists and picks from the old workspace go; the next loads fill them
    // from the new one. Built-in models and the session are the same in
    // every workspace.
    builder.addCase(switchWorkspace, (state) => {
      // Only a confirmed built-in can stay selected while the new
      // workspace's model list loads.
      state.availableModels = [];
      state.modelFallback = null;
      if (state.selectedModel && state.selectedModel.source !== 'builtin')
        state.selectedModel = null;
      state.agents = null;
      state.sharedAgents = null;
      state.selectedAgent = null;
      state.sourceDocs = null;
      state.sourceDocsFailed = false;
      state.paginatedDocuments = null;
      state.selectedDocs = [];
      state.selectedFolders = [];
      state.prompts = presetPrompts();
      state.conversations = { data: null, loading: false };
    });
  },
});

export const {
  setSelectedDocs,
  setSelectedFolders,
  setSourceDocs,
  setConversations,
  setConversationsHead,
  receiveConversations,
  appendConversations,
  removeConversation,
  removeAllConversations,
  renameConversation,
  setConversationsLoading,
  setToken,
  setPrompt,
  setPrompts,
  setModalStateDeleteConv,
  setPaginatedDocuments,
  setAgents,
  setSharedAgents,
  setSelectedAgent,
  setSelectedModel,
  setAvailableModels,
  modelsLoadFailed,
  setRoles,
  clearRoles,
  setSpeechAvailability,
  setAuthRequired,
  setAttachmentBudgetShare,
  setAnalyticsAvailability,
  setTurnLimitDefaults,
  setVisualsEnabled,
  setWorkflowLimits,
  setVectorStore,
} = prefSlice.actions;
export default prefSlice.reducer;

export const prefListenerMiddleware = createListenerMiddleware();
prefListenerMiddleware.startListening({
  matcher: isAnyOf(setSelectedDocs),
  effect: (action, listenerApi) => {
    const state = listenerApi.getState() as RootState;
    setLocalRecentDocs(
      state.preference.selectedDocs.length > 0
        ? state.preference.selectedDocs
        : null,
    );
  },
});

prefListenerMiddleware.startListening({
  matcher: isAnyOf(setSelectedFolders),
  effect: (_action, listenerApi) => {
    setStoredRecentFolders(
      (listenerApi.getState() as RootState).preference.selectedFolders,
    );
  },
});

// The picked folders follow the workspace's folder tree (whichever page
// loaded it): a rename shows, and a deleted folder drops out of the pick.
// Only a load the tree took counts: an older one answering after a newer
// one lists folders as they were.
prefListenerMiddleware.startListening({
  actionCreator: loadFolders.fulfilled,
  effect: (action, listenerApi) => {
    const tree = (listenerApi.getOriginalState() as RootState).folders?.tree;
    if (tree && tree.latestRequestId !== action.meta.requestId) return;
    const { selectedFolders } = (listenerApi.getState() as RootState)
      .preference;
    if (selectedFolders.length === 0) return;
    const byId = new Map(action.payload.map((folder) => [folder.id, folder]));
    const next = selectedFolders
      .filter((folder) => byId.has(folder.id))
      .map((folder) => ({ id: folder.id, name: byId.get(folder.id)!.name }));
    const same =
      next.length === selectedFolders.length &&
      next.every((folder, i) => folder.name === selectedFolders[i].name);
    if (!same) listenerApi.dispatch(setSelectedFolders(next));
  },
});

// The composer's documents and folders belong to the previous workspace.
// A null model in Redux can also mean the first catalogue hasn't loaded.
prefListenerMiddleware.startListening({
  actionCreator: switchWorkspace,
  effect: () => {
    setLocalRecentDocs(null);
    setStoredRecentFolders([]);
    const choice = storedModelChoice();
    if (!choice || choice === 'reselect') return;
    if (choice.source && choice.source !== 'builtin') {
      requireModelSelection();
    } else if (!choice.source) {
      // Older entries only stored an id. Require a built-in match in
      // the destination catalogue, even after another reload.
      localStorage.setItem(
        SELECTED_MODEL_KEY,
        JSON.stringify({ id: choice.id, source: 'builtin' }),
      );
    }
  },
});

prefListenerMiddleware.startListening({
  matcher: isAnyOf(setSourceDocs),
  effect: (_action, listenerApi) => {
    const state = listenerApi.getState() as RootState;
    const sourceDocs = state.preference.sourceDocs;
    // ``null`` means the list hasn't loaded; an empty array is a real answer
    // and still has to prune a stored selection, or a deleted last source
    // stays checked forever.
    if (!sourceDocs) return;
    const validatedDocs = getLocalRecentDocs(sourceDocs);
    listenerApi.dispatch(setSelectedDocs(validatedDocs ?? []));
  },
});

// The chat prompt follows the list: a rename shows, and a prompt deleted or
// no longer shared falls back to default, as the server reads it back.
prefListenerMiddleware.startListening({
  matcher: isAnyOf(setPrompts),
  effect: (_action, listenerApi) => {
    const { prompt, prompts } = (listenerApi.getState() as RootState)
      .preference;
    if (!prompts || prompts.length === 0) return;
    const listed = prompts.find((p) => p.id === prompt.id);
    if (listed) {
      if (listed.name !== prompt.name)
        listenerApi.dispatch(setPrompt({ ...prompt, name: listed.name }));
      return;
    }
    const fallback = prompts.find((p) => p.id === 'default') ?? prompts[0];
    listenerApi.dispatch(
      setPrompt({ id: fallback.id, name: fallback.name, type: fallback.type }),
    );
  },
});

prefListenerMiddleware.startListening({
  matcher: isAnyOf(setSelectedModel),
  effect: (action, listenerApi) => {
    const model = (listenerApi.getState() as RootState).preference
      .selectedModel;
    if (model) {
      localStorage.setItem(SELECTED_MODEL_KEY, JSON.stringify(model));
      localStorage.removeItem(MODEL_SELECTION_REQUIRED_KEY);
    } else {
      // The server refused the model: the next list must not replace it
      // with the instance default.
      requireModelSelection();
    }
  },
});

// Refresh only explicit choices. Forget a stale model's data but remember
// that the user needs to pick again, even if the same model later returns.
prefListenerMiddleware.startListening({
  actionCreator: setAvailableModels,
  effect: (action, listenerApi) => {
    const { choice } = action.meta;
    if (choice === 'reselect') return;
    const { selectedModel } = (listenerApi.getState() as RootState).preference;
    if (choice && selectedModel) {
      localStorage.setItem(SELECTED_MODEL_KEY, JSON.stringify(selectedModel));
    } else if (choice) {
      requireModelSelection();
    } else {
      localStorage.removeItem(SELECTED_MODEL_KEY);
    }
  },
});

export const selectSourceDocs = (state: RootState) =>
  state.preference.sourceDocs;
export const selectSourceDocsFailed = (state: RootState) =>
  state.preference.sourceDocsFailed;
export const selectModalStateDeleteConv = (state: RootState) =>
  state.preference.modalState;
export const selectSelectedDocs = (state: RootState) =>
  state.preference.selectedDocs;
export const selectSelectedFolders = (state: RootState) =>
  state.preference.selectedFolders ?? [];
export const selectConversations = (state: RootState) =>
  state.preference.conversations;
export const selectConversationId = (state: RootState) =>
  state.conversation.conversationId;
export const selectToken = (state: RootState) => state.preference.token;
export const selectPrompt = (state: RootState) => state.preference.prompt;
export const selectPrompts = (state: RootState) => state.preference.prompts;
export const selectPaginatedDocuments = (state: RootState) =>
  state.preference.paginatedDocuments;
export const selectAgents = (state: RootState) => state.preference.agents;
export const selectSharedAgents = (state: RootState) =>
  state.preference.sharedAgents;
export const selectSelectedAgent = (state: RootState) =>
  state.preference.selectedAgent;
export const selectSelectedModel = (state: RootState) =>
  state.preference.selectedModel;
export const selectAvailableModels = (state: RootState) =>
  state.preference.availableModels;
export const selectModelFallback = (state: RootState) =>
  state.preference.modelFallback ?? null;
/** The model id a chat without an agent sends, if there is one to name. */
export const selectChatModelId = (state: RootState): string | undefined =>
  state.preference.selectedModel?.id ??
  state.preference.modelFallback?.modelId ??
  undefined;
export const selectRoles = (state: RootState) => state.preference.roles;
export const selectRolesResolved = (state: RootState) =>
  state.preference.rolesResolved;
export const selectIsAdmin = (state: RootState) =>
  state.preference.roles.includes('admin');
// Speech needs a signed-in user wherever the server requires auth, so a
// signed-out viewer of a shared conversation gets no Speak button.
export const selectTtsAvailable = (state: RootState) =>
  state.preference.ttsAvailable &&
  (!state.preference.authRequired || !!state.preference.token);
export const selectSttAvailable = (state: RootState) =>
  state.preference.sttAvailable;
export const selectAttachmentBudgetShare = (state: RootState) =>
  state.preference.attachmentBudgetShare;
export const selectVectorStore = (state: RootState) =>
  state.preference?.vectorStore ?? null;
export const selectAnalyticsEnabled = (state: RootState) =>
  state.preference.analyticsEnabled;
export const selectAnalyticsMaxTopics = (state: RootState) =>
  state.preference.analyticsMaxTopics;
export const selectAnalyticsMaxOverlapping = (state: RootState) =>
  state.preference.analyticsMaxOverlapping;
export const selectTurnLimitDefaults = (state: RootState) =>
  state.preference?.turnLimitDefaults ?? null;
export const selectWorkflowLimits = (state: RootState) =>
  state.preference?.workflowLimits ?? DEFAULT_WORKFLOW_LIMITS;
