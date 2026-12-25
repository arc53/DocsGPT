import { configureStore } from '@reduxjs/toolkit';

import activityReducer, {
  activityListenerMiddleware,
} from './activity/activitySlice';
import agentPreviewReducer from './agents/agentPreviewSlice';
import { MAX_OVERLAPPING, MAX_TOPICS } from './agents/analyticsConfig';
import { backgroundListenerMiddleware } from './backgroundJobs/backgroundListener';
import backgroundReducer from './backgroundJobs/backgroundSlice';
import chatToolsReducer from './conversation/chatToolsSlice';
import connectorsReducer from './connectors/connectorsSlice';
import foldersReducer from './components/folders/foldersSlice';
import schedulesReducer from './agents/schedules/schedulesSlice';
import workflowPreviewReducer from './agents/workflow/workflowPreviewSlice';
import {
  conversationListenerMiddleware,
  conversationSlice,
} from './conversation/conversationSlice';
import { sharedConversationSlice } from './conversation/sharedConversationSlice';
import actionToastReducer from './notifications/actionToastSlice';
import notificationsReducer from './notifications/notificationsSlice';
import waitingReducer, {
  waitingListenerMiddleware,
} from './notifications/waitingSlice';
import {
  getStoredRecentDocs,
  getStoredRecentFolders,
} from './preferences/preferenceApi';
import { presetPrompts } from './prompts/promptAccess';
import {
  Preference,
  prefListenerMiddleware,
  prefSlice,
} from './preferences/preferenceSlice';
import monitorsReducer from './monitors/monitorsSlice';
import usageReducer, {
  connectUsage,
  usageListenerMiddleware,
} from './payer/usageSlice';
import deviceSavesReducer from './settings/deviceSavesSlice';
import graphBuildReducer from './settings/graphBuildSlice';
import teamsReducer from './teams/teamsSlice';
import uploadReducer from './upload/uploadSlice';
import {
  connectWorkspaceClient,
  workspaceListenerMiddleware,
} from './workspace/workspaceListener';
import workspaceReducer from './workspace/workspaceSlice';

const preloadedState: { preference: Preference } = {
  preference: {
    token: localStorage.getItem('authToken') ?? null,
    // The server's choice replaces it once loaded (useDataInitializer).
    prompt: { name: 'default', id: 'default', type: 'public' },
    prompts: presetPrompts(),
    selectedDocs: getStoredRecentDocs(),
    selectedFolders: getStoredRecentFolders(),
    conversations: {
      data: null,
      loading: false,
    },
    sourceDocs: null,
    sourceDocsFailed: false,
    modalState: 'INACTIVE',
    paginatedDocuments: null,
    agents: null,
    sharedAgents: null,
    selectedAgent: null,
    // Restore a saved id only after this workspace's catalogue confirms it.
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
  },
};
const store = configureStore({
  preloadedState: preloadedState,
  reducer: {
    preference: prefSlice.reducer,
    conversation: conversationSlice.reducer,
    sharedConversation: sharedConversationSlice.reducer,
    upload: uploadReducer,
    agentPreview: agentPreviewReducer,
    workflowPreview: workflowPreviewReducer,
    notifications: notificationsReducer,
    actionToast: actionToastReducer,
    schedules: schedulesReducer,
    teams: teamsReducer,
    deviceSaves: deviceSavesReducer,
    graphBuild: graphBuildReducer,
    connectors: connectorsReducer,
    folders: foldersReducer,
    chatTools: chatToolsReducer,
    monitors: monitorsReducer,
    background: backgroundReducer,
    activity: activityReducer,
    waiting: waitingReducer,
    workspace: workspaceReducer,
    usage: usageReducer,
  },
  middleware: (getDefaultMiddleware) =>
    getDefaultMiddleware().concat(
      // First, so requests follow a switch before any other listener fetches.
      workspaceListenerMiddleware.middleware,
      prefListenerMiddleware.middleware,
      conversationListenerMiddleware.middleware,
      backgroundListenerMiddleware.middleware,
      activityListenerMiddleware.middleware,
      waitingListenerMiddleware.middleware,
      usageListenerMiddleware.middleware,
    ),
});

connectWorkspaceClient(store);
// The chat stream handlers tell the usage slice when a turn ends.
connectUsage(store);

export type RootState = ReturnType<typeof store.getState>;
export type AppDispatch = typeof store.dispatch;
export default store;

// TODO : use https://redux-toolkit.js.org/tutorials/typescript#define-typed-hooks everywere instead of direct useDispatch

// TODO : streamline async state management
