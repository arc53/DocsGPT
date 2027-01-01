import { workspaceHeader } from '../../workspace/requestWorkspace';
import apiClient, { throttledApiClient } from '../client';
import endpoints from '../endpoints';

type ToolCreateOptions = { idempotencyKey: string; signal: AbortSignal };

const userService = {
  getConfig: (): Promise<any> =>
    throttledApiClient.get(endpoints.USER.CONFIG, null),
  getMe: (token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.ME, token),
  /**
   * `{success, chat_prompt_id, chat_prompt_set, task_model_id,
   * task_model_unavailable, instance_task_model_id}`: the prompt chats
   * without an agent use, whether one was ever stored, the model DocsGPT's
   * own jobs run on for the caller (null: none picked, or the pick can't
   * run, which `task_model_unavailable` tells apart) and the one that runs
   * without a usable pick.
   */
  getPreferences: (token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.PREFERENCES, token),
  /**
   * 400 `invalid_prompt`; 403/404 for a prompt the caller can't read.
   * `only_if_unset`: write only when no chat prompt was ever stored; the
   * answer's `applied` is false and `chat_prompt_id` the stored one if not.
   * `task_model_id`: null goes back to the instance's; 400 `invalid_model`
   * for a model the caller can't use.
   */
  updatePreferences: (
    data:
      | { chat_prompt_id: string; only_if_unset?: boolean }
      | { task_model_id: string | null },
    token: string | null,
  ): Promise<any> => apiClient.put(endpoints.USER.PREFERENCES, data, token),
  getNewToken: (): Promise<any> =>
    throttledApiClient.get(endpoints.USER.NEW_TOKEN, null),
  // Token deliberately null: a stale Authorization header must not be able
  // to interfere with redeeming the one-time OIDC handoff code.
  exchangeOidcCode: (code: string): Promise<any> =>
    apiClient.post(endpoints.USER.OIDC_TOKEN, { code }, null),
  refreshOidcSession: (
    token: string,
    signal?: AbortSignal,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.OIDC_REFRESH, {}, token, {}, signal),
  getDocs: (token: string | null): Promise<any> =>
    apiClient.get(`${endpoints.USER.DOCS}`, token),
  /**
   * One page of the workspace's knowledge. `origin` narrows it: `own` the
   * workspace's own sources, `shared` those shared with the caller (Personal
   * only); left out, both. The answer carries `origin_counts {own, shared}`.
   */
  getDocsWithPagination: (
    query: string,
    token: string | null,
    origin?: 'own' | 'shared',
  ): Promise<any> =>
    apiClient.get(
      `${endpoints.USER.DOCS_PAGINATED}?${query}${
        origin ? `${query ? '&' : ''}origin=${origin}` : ''
      }`,
      token,
    ),
  getAgent: (
    id: string,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<any> =>
    throttledApiClient.get(endpoints.USER.AGENT(id), token, {}, signal),
  getAgents: (token: string | null): Promise<any> =>
    throttledApiClient.get(endpoints.USER.AGENTS, token),
  getGuardrailCatalog: (token: string | null): Promise<any> =>
    throttledApiClient.get(endpoints.USER.GUARDRAIL_CATALOG, token),
  /** The guardrails a new agent starts with (Admin › Defaults). */
  getAgentDefaults: (token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.AGENT_DEFAULTS, token),
  getGuardrailEvents: (
    agentId: string,
    token: string | null,
    limit = 100,
    offset = 0,
    filters: { days?: number; check?: string; outcome?: string } = {},
  ): Promise<any> =>
    throttledApiClient.get(
      endpoints.USER.GUARDRAIL_EVENTS(agentId, limit, offset, filters),
      token,
    ),
  getGuardrailSummary: (
    token: string | null,
    agentId?: string,
    days = 30,
  ): Promise<any> =>
    throttledApiClient.get(
      endpoints.USER.GUARDRAIL_SUMMARY(agentId, days),
      token,
    ),
  createAgent: (data: any, token: string | null): Promise<any> =>
    apiClient.postFormData(endpoints.USER.CREATE_AGENT, data, token),
  updateAgent: (
    agent_id: string,
    data: any,
    token: string | null,
  ): Promise<any> =>
    apiClient.putFormData(endpoints.USER.UPDATE_AGENT(agent_id), data, token),
  deleteAgent: (id: string, token: string | null): Promise<any> =>
    apiClient.delete(endpoints.USER.DELETE_AGENT(id), token),
  exportAgent: (id: string, token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.EXPORT_AGENT(id), token),
  planImportAgent: (
    yaml: string,
    token: string | null,
    resolution?: {
      sources: Record<string, string>;
      folders: Record<string, string>;
    },
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.IMPORT_AGENT_PLAN,
      { yaml, resolution },
      token,
    ),
  importAgent: (
    payload: { yaml: string; resolution?: unknown },
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.IMPORT_AGENT, payload, token),
  getPinnedAgents: (token: string | null): Promise<any> =>
    throttledApiClient.get(endpoints.USER.PINNED_AGENTS, token),
  togglePinAgent: (id: string, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.TOGGLE_PIN_AGENT(id), {}, token),
  getSharedAgent: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.SHARED_AGENT(id), token),
  getSharedAgents: (token: string | null): Promise<any> =>
    throttledApiClient.get(endpoints.USER.SHARED_AGENTS, token),
  shareAgent: (data: any, token: string | null): Promise<any> =>
    apiClient.put(endpoints.USER.SHARE_AGENT, data, token),
  removeSharedAgent: (id: string, token: string | null): Promise<any> =>
    apiClient.delete(endpoints.USER.REMOVE_SHARED_AGENT(id), token),
  getAgentWebhook: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.AGENT_WEBHOOK(id), token),
  readAgentWebhook: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.READ_AGENT_WEBHOOK(id), token),
  regenerateAgentWebhook: (id: string, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.REGENERATE_AGENT_WEBHOOK(id), {}, token),
  turnOffAgentWebhook: (id: string, token: string | null): Promise<any> =>
    apiClient.delete(endpoints.USER.AGENT_WEBHOOK(id), token),
  regenerateAgentKey: (id: string, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.REGENERATE_AGENT_KEY(id), {}, token),
  getPrompts: (token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.PROMPTS, token),
  createPrompt: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.CREATE_PROMPT, data, token),
  deletePrompt: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.DELETE_PROMPT, data, token),
  updatePrompt: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.UPDATE_PROMPT, data, token),
  getSinglePrompt: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.SINGLE_PROMPT(id), token),
  deletePath: (docPath: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.DELETE_PATH(docPath), token),
  getMessageAnalytics: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.MESSAGE_ANALYTICS, data, token),
  getTokenAnalytics: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.TOKEN_ANALYTICS, data, token),
  getFeedbackAnalytics: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.FEEDBACK_ANALYTICS, data, token),
  getToolAnalytics: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.TOOL_ANALYTICS, data, token),
  getScheduleAnalytics: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.SCHEDULE_ANALYTICS, data, token),
  getConversationInsights: (
    data: { api_key_id?: string; filter_option: string },
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.CONVERSATION_INSIGHTS, data, token),
  getDocsGaps: (
    data: {
      api_key_id?: string;
      filter_option: string;
      group_by: 'page' | 'source' | 'topic';
      limit: number;
    },
    token: string | null,
  ): Promise<Response> => apiClient.post(endpoints.USER.DOCS_GAPS, data, token),
  /** The `auto` topic rule's topics for an agent (needs edit access). */
  getTopicFolders: (agentId: string, token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.TOPIC_FOLDERS(agentId), token),
  getAgentTopics: (agentId: string, token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.AGENT_TOPICS(agentId), token),
  /** An agent's discovered topics and the trend of its own topics (needs its logs). */
  getDiscoveredTopics: (
    agentId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.DISCOVERED_TOPICS(agentId), token),
  /** Adds a discovered topic to the agent's own topics (needs edit access). */
  promoteDiscoveredTopic: (
    topicId: string,
    data: {
      agent_id: string;
      name?: string;
      description?: string;
      expected_displaced_folder?: string | null;
    },
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.PROMOTE_DISCOVERED_TOPIC(topicId),
      data,
      token,
    ),
  getLogs: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.LOGS, data, token),
  getTraces: (
    params: Record<string, string>,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<any> =>
    apiClient.get(
      endpoints.USER.TRACES(new URLSearchParams(params).toString()),
      token,
      {},
      signal,
    ),
  manageSync: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.MANAGE_SYNC, data, token),
  syncSource: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.SYNC_SOURCE, data, token),
  // A Website source: its settings, and adding, refreshing and removing pages.
  getWebsite: (sourceId: string, token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.WEBSITE(sourceId), token),
  saveWebsite: (
    data: Record<string, unknown>,
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.WEBSITE_SAVE, data, token),
  addWebsitePages: (
    data: Record<string, unknown>,
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.WEBSITE_PAGES, data, token),
  refreshWebsitePage: (
    data: Record<string, unknown>,
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.WEBSITE_REFRESH, data, token),
  removeWebsitePages: (
    data: Record<string, unknown>,
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.WEBSITE_REMOVE, data, token),
  getS3Skipped: (
    sourceId: string,
    page: number,
    rows: number,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<Response> =>
    apiClient.get(
      `${endpoints.USER.S3_SKIPPED(sourceId)}?page=${page}&rows=${rows}`,
      token,
      {},
      signal,
    ),
  removeS3Copy: (
    sourceId: string,
    copy: { path: string; revision: string },
    token: string | null,
  ): Promise<Response> =>
    apiClient.delete(endpoints.USER.S3_SKIPPED(sourceId), token, copy),
  reingestSource: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.REINGEST_SOURCE, data, token),
  createSourceFromAttachments: (
    data: { attachment_ids: string[]; name?: string },
    token: string | null,
    idempotencyKey?: string,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.SOURCE_FROM_ATTACHMENTS,
      data,
      token,
      idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {},
    ),
  /** Renames a source or changes its description (owner or editor). */
  updateSource: (
    sourceId: string,
    data: { name?: string; description?: string },
    token: string | null,
  ): Promise<Response> =>
    apiClient.patch(endpoints.USER.SOURCE(sourceId), data, token),
  updateSourceConfig: (
    sourceId: string,
    config: any,
    token: string | null,
  ): Promise<Response> =>
    apiClient.patch(endpoints.USER.SOURCE_CONFIG(sourceId), config, token),
  getSourceDefaults: (token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.SOURCE_DEFAULTS, token),
  testSourceRetrieval: (
    sourceId: string,
    data: {
      query: string;
      retrieval?: any;
      compare?: boolean;
      filter?: {
        name_contains?: string;
        path_prefix?: string;
        date_from?: string;
        date_to?: string;
      };
    },
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.SOURCE_SEARCH(sourceId), data, token),
  createWiki: (
    data: { name: string; initial_content?: string; folder_id?: string },
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(endpoints.USER.CREATE_WIKI, data, token),
  convertToWiki: (
    sourceId: string,
    token: string | null,
    options: { moveAgents: boolean; idempotencyKey?: string } = {
      moveAgents: false,
    },
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.CONVERT_TO_WIKI(sourceId),
      { move_agents: options.moveAgents },
      token,
      options.idempotencyKey
        ? { 'Idempotency-Key': options.idempotencyKey }
        : {},
    ),
  enableGraphRAG: (sourceId: string, token: string | null): Promise<Response> =>
    apiClient.post(endpoints.USER.ENABLE_GRAPHRAG(sourceId), {}, token),
  getSourceGraph: (
    sourceId: string,
    token: string | null,
    limit?: number,
  ): Promise<Response> =>
    throttledApiClient.get(endpoints.USER.SOURCE_GRAPH(sourceId, limit), token),
  getSourceGraphNodes: (
    sourceId: string,
    params: { q?: string; type?: string; page?: number; perPage?: number },
    token: string | null,
  ): Promise<Response> =>
    throttledApiClient.get(
      endpoints.USER.SOURCE_GRAPH_NODES(sourceId, params),
      token,
    ),
  getSourceGraphNode: (
    sourceId: string,
    nodeId: string,
    token: string | null,
  ): Promise<Response> =>
    throttledApiClient.get(
      endpoints.USER.SOURCE_GRAPH_NODE(sourceId, nodeId),
      token,
    ),
  getSourceGraphChunk: (
    sourceId: string,
    chunkId: string,
    token: string | null,
  ): Promise<Response> =>
    throttledApiClient.get(
      endpoints.USER.SOURCE_GRAPH_CHUNK(sourceId, chunkId),
      token,
    ),
  getTaskStatus: (taskId: string, token: string | null): Promise<Response> =>
    apiClient.get(endpoints.USER.TASK_STATUS(taskId), token),
  getWikiPages: (sourceId: string, token: string | null): Promise<Response> =>
    throttledApiClient.get(endpoints.USER.WIKI_PAGES(sourceId), token),
  getWikiPage: (
    sourceId: string,
    path: string,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<Response> =>
    throttledApiClient.get(
      endpoints.USER.WIKI_PAGE(sourceId, path),
      token,
      {},
      signal,
    ),
  updateWikiPage: (
    sourceId: string,
    data: { path: string; content: string; expected_version?: number },
    token: string | null,
  ): Promise<Response> =>
    apiClient.put(endpoints.USER.WIKI_PAGE(sourceId, data.path), data, token),
  getWikiRevisions: (
    sourceId: string,
    query: { path?: string; pageId?: string },
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.WIKI_REVISIONS(sourceId, query), token),
  getWikiRevision: (
    sourceId: string,
    revisionId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.WIKI_REVISION(sourceId, revisionId), token),
  restoreWikiRevision: (
    sourceId: string,
    revisionId: string,
    data: { expected_version?: number },
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.WIKI_REVISION_RESTORE(sourceId, revisionId),
      data,
      token,
    ),
  /** One page of a wiki's deleted pages, newest first, after the id `after`; `has_more` says another follows. */
  getDeletedWikiPages: (
    sourceId: string,
    page: { limit: number; after?: string },
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.WIKI_DELETED_PAGES(sourceId, page), token),
  getWikiSettings: (
    sourceId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.WIKI_SETTINGS(sourceId), token),
  updateWikiSettings: (
    sourceId: string,
    data: { allow_outside_edits: boolean },
    token: string | null,
  ): Promise<Response> =>
    apiClient.put(endpoints.USER.WIKI_SETTINGS(sourceId), data, token),
  getAvailableTools: (
    token: string | null,
    signal?: AbortSignal,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.GET_AVAILABLE_TOOLS, token, {}, signal),
  getUserTools: (
    token: string | null,
    options?: ToolCreateOptions,
  ): Promise<Response> =>
    apiClient.get(
      endpoints.USER.GET_USER_TOOLS,
      token,
      options ? { 'Idempotency-Key': options.idempotencyKey } : {},
      options?.signal,
    ),
  createTool: (
    data: unknown,
    token: string | null,
    options?: ToolCreateOptions,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.CREATE_TOOL,
      data,
      token,
      options ? { 'Idempotency-Key': options.idempotencyKey } : {},
      options?.signal,
    ),
  updateToolStatus: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.UPDATE_TOOL_STATUS, data, token),
  updateTool: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.UPDATE_TOOL, data, token),
  deleteTool: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.DELETE_TOOL, data, token),
  parseSpec: (file: File, token: string | null): Promise<any> => {
    const formData = new FormData();
    formData.append('file', file);
    return apiClient.postFormData(endpoints.USER.PARSE_SPEC, formData, token);
  },
  transcribeAudio: (
    file: File,
    token: string | null,
    language?: string,
  ): Promise<Response> => {
    const formData = new FormData();
    formData.append('file', file);
    if (language) {
      formData.append('language', language);
    }
    return apiClient.postFormData(endpoints.USER.STT, formData, token);
  },
  startLiveTranscription: (
    token: string | null,
    language?: string,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.LIVE_STT_START,
      language ? { language } : {},
      token,
    ),
  transcribeLiveAudioChunk: (
    sessionId: string,
    chunkIndex: number,
    file: File,
    token: string | null,
    isSilence?: boolean,
  ): Promise<Response> => {
    const formData = new FormData();
    formData.append('session_id', sessionId);
    formData.append('chunk_index', String(chunkIndex));
    if (typeof isSilence === 'boolean') {
      formData.append('is_silence', String(isSilence));
    }
    formData.append('file', file);
    return apiClient.postFormData(
      endpoints.USER.LIVE_STT_CHUNK,
      formData,
      token,
    );
  },
  finishLiveTranscription: (
    sessionId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.LIVE_STT_FINISH,
      { session_id: sessionId },
      token,
    ),
  getDocumentChunks: (
    docId: string,
    page: number,
    perPage: number,
    token: string | null,
    path?: string,
    search?: string,
    injection?: 'flagged',
    /** `unattached`: only the chunks added by hand whose file is gone. */
    manual?: 'unattached',
    /** A chunk id: the page that holds it is returned, with its `position`. */
    locate?: string,
  ): Promise<any> =>
    throttledApiClient.get(
      endpoints.USER.GET_CHUNKS(
        docId,
        page,
        perPage,
        path,
        search,
        injection,
        manual,
        locate,
      ),
      token,
    ),
  /** Mark a chunk text safe from prompt-injection screening for its source (`allow`), or undo it (`clear`). */
  reviewChunkInjection: (
    sourceId: string,
    contentHash: string,
    decision: 'allow' | 'clear',
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.INJECTION_REVIEW(sourceId),
      { content_hash: contentHash, decision },
      token,
    ),
  /** Where a source lives (`{kind, team_id}`); 404 for one out of reach. */
  getSourceWorkspace: (
    sourceId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.SOURCE_WORKSPACE(sourceId), token),
  /**
   * The chunk behind a citation, by the content key retrieval labelled it
   * with and, when it has one, its document: text other documents share
   * then reopens the one cited.
   */
  getSourceChunk: (
    sourceId: string,
    chunkKey: string,
    token: string | null,
    excerpt?: string,
    docId?: string,
  ): Promise<Response> =>
    throttledApiClient.get(
      endpoints.USER.SOURCE_CHUNK(sourceId, chunkKey, excerpt, docId),
      token,
    ),
  /** One document of a source by its tree path: its catalog row and failed fetches. */
  getSourceDocument: (
    sourceId: string,
    path: string,
    token: string | null,
    docId?: string,
  ): Promise<Response> =>
    throttledApiClient.get(
      endpoints.USER.SOURCE_DOCUMENT(sourceId, path, docId),
      token,
    ),
  addChunk: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.ADD_CHUNK, data, token),
  deleteChunk: (
    docId: string,
    chunkId: string,
    token: string | null,
  ): Promise<any> =>
    apiClient.delete(endpoints.USER.DELETE_CHUNK(docId, chunkId), token),
  updateChunk: (data: any, token: string | null): Promise<any> =>
    apiClient.put(endpoints.USER.UPDATE_CHUNK, data, token),
  getDirectoryStructure: (docId: string, token: string | null): Promise<any> =>
    throttledApiClient.get(endpoints.USER.DIRECTORY_STRUCTURE(docId), token),
  manageSourceFiles: (data: FormData, token: string | null): Promise<any> =>
    apiClient.postFormData(endpoints.USER.MANAGE_SOURCE_FILES, data, token),
  testMCPConnection: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.MCP_TEST_CONNECTION, data, token),
  saveMCPServer: (data: any, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.MCP_SAVE_SERVER, data, token),
  cancelMCPOAuth: (taskId: string, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.MCP_OAUTH_CANCEL, { task_id: taskId }, token),
  getMCPAuthStatus: (token: string | null): Promise<any> =>
    throttledApiClient.get(endpoints.USER.MCP_AUTH_STATUS, token),
  // The source's own connection syncs it; no browser token is involved.
  syncConnector: (docId: string, token: string | null): Promise<any> =>
    apiClient.post(endpoints.USER.SYNC_CONNECTOR, { source_id: docId }, token),
  // `owner: 'team'` signs a new account in for the current team (Admins).
  getConnectorAuthUrl: (
    provider: string,
    token: string | null,
    connectionId?: string,
    install?: boolean,
    owner?: 'personal' | 'team',
  ): Promise<any> =>
    apiClient.get(
      endpoints.USER.CONNECTOR_AUTH(provider, connectionId, install, owner),
      token,
    ),
  completeConnectorAuth: (
    data: { code: string; state: string },
    token: string | null,
  ): Promise<any> =>
    apiClient.post(endpoints.USER.CONNECTOR_AUTH_COMPLETE, data, token),
  getConnectorFiles: (
    data: any,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<any> =>
    throttledApiClient.post(
      endpoints.USER.CONNECTOR_FILES,
      data,
      token,
      {},
      signal,
    ),
  textToSpeech: (
    text: string,
    token: string | null,
    signal?: AbortSignal,
  ): Promise<any> =>
    apiClient.post(endpoints.USER.TTS, { text }, token, {}, signal),
  /**
   * The workspace's folder tree, oldest first: `{folders: [{id, name,
   * parent_id, created_by, counts {agent, source, tool, prompt}, item_count,
   * folder_count, used_by}], workspace}`. `workspace` reads another
   * workspace's tree than the current one (a move's target).
   */
  getFolders: (
    token: string | null,
    options: { workspace?: string } = {},
  ): Promise<any> =>
    apiClient.get(
      endpoints.USER.FOLDERS(),
      token,
      options.workspace ? workspaceHeader(options.workspace) : {},
    ),
  /**
   * 201 with the folder, in the current workspace's tree; 409
   * `folder_name_taken`, 400 `folder_too_deep`, 403 `workspace_role_required`.
   */
  createFolder: (
    data: { name: string; parent_id?: string | null },
    token: string | null,
  ): Promise<any> => apiClient.post(endpoints.USER.FOLDERS_CREATE, data, token),
  /** Rename or move a folder; `parent_id: null` moves it to the top level. */
  updateFolder: (
    id: string,
    data: { name?: string; parent_id?: string | null },
    token: string | null,
  ): Promise<any> => apiClient.put(endpoints.USER.FOLDER(id), data, token),
  /**
   * `{moved_items, moved_folders, renamed: [{id, from, to}]}`: the contents
   * move to the parent, and a child folder whose name is taken there is
   * renamed.
   */
  deleteFolder: (id: string, token: string | null): Promise<any> =>
    apiClient.delete(endpoints.USER.FOLDER(id), token),
  /**
   * File items of one kind (up to 500) into a folder; `folder_id: null`
   * unfiles them from the current workspace's tree. `{moved, skipped}`:
   * skipped ids are ones the caller can't see. 409 `team_item_not_fileable`
   * (a team's item into a personal folder) or `item_not_in_team` (anything
   * else into a team's folder), with `ids`; nothing is filed then.
   */
  fileFolderItems: (
    data: {
      type: 'agent' | 'source' | 'tool' | 'prompt';
      folder_id: string | null;
      ids: string[];
    },
    token: string | null,
  ): Promise<any> => apiClient.post(endpoints.USER.FOLDER_ITEMS, data, token),
  getArtifact: (artifactId: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.GET_ARTIFACT(artifactId), token),
  getDocumentArtifact: (
    artifactId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(endpoints.USER.GET_DOCUMENT_ARTIFACT(artifactId), token),
  listWorkflowRunArtifacts: (
    workflowRunId: string,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(
      endpoints.USER.LIST_WORKFLOW_RUN_ARTIFACTS(workflowRunId),
      token,
    ),
  getWorkflowRunStep: (
    workflowRunId: string,
    stepIndex: number,
    token: string | null,
  ): Promise<Response> =>
    apiClient.get(
      endpoints.USER.WORKFLOW_RUN_STEP(workflowRunId, stepIndex),
      token,
    ),
  downloadArtifact: (
    artifactId: string,
    token: string | null,
    version?: number,
    disposition?: 'url',
    signal?: AbortSignal,
  ): Promise<Response> =>
    apiClient.get(
      endpoints.USER.DOWNLOAD_ARTIFACT(artifactId, version, disposition),
      token,
      // ?disposition=url asks the s3 strategy to return the presigned URL as
      // JSON (for a top-level navigation) instead of a CORS-blocked 302; the
      // Accept header is the same opt-in via content negotiation.
      disposition === 'url' ? { Accept: 'application/json' } : {},
      signal,
    ),
  restoreArtifactVersion: (
    artifactId: string,
    version: number,
    token: string | null,
  ): Promise<Response> =>
    apiClient.post(
      endpoints.USER.RESTORE_ARTIFACT(artifactId),
      { version },
      token,
    ),
  getWorkflow: (id: string, token: string | null): Promise<any> =>
    apiClient.get(endpoints.USER.WORKFLOW(id), token),
  getWorkflowNodeCount: (id: string, token: string | null): Promise<Response> =>
    apiClient.get(`${endpoints.USER.WORKFLOW(id)}?node_count_only=true`, token),
};

export default userService;
