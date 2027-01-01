/** A team Usage page's starting rows and original spending cutoff. */
export type TeamUsageOffsets = {
  as_of?: string;
  by_person_offset?: number;
  by_agent_offset?: number;
};

const endpoints = {
  USER: {
    CONFIG: '/api/config',
    ME: '/api/user/me',
    QUOTA: '/api/user/quota',
    PREFERENCES: '/api/user/preferences',
    NEW_TOKEN: '/api/generate_token',
    OIDC_LOGIN: '/api/auth/oidc/login',
    OIDC_TOKEN: '/api/auth/oidc/token',
    OIDC_REFRESH: '/api/auth/oidc/refresh',
    OIDC_LOGOUT: '/api/auth/oidc/logout',
    MODELS: '/api/models',
    DOCS: '/api/sources',
    DOCS_PAGINATED: '/api/sources/paginated',
    AGENT: (id: string) => `/api/get_agent?id=${id}`,
    AGENTS: '/api/get_agents',
    GUARDRAIL_CATALOG: '/api/guardrails/catalog',
    AGENT_DEFAULTS: '/api/agents/defaults',
    GUARDRAIL_EVENTS: (
      agentId: string,
      limit = 100,
      offset = 0,
      filters: { days?: number; check?: string; outcome?: string } = {},
    ) => {
      const params = new URLSearchParams({
        agent_id: agentId,
        limit: String(limit),
        offset: String(offset),
      });
      if (filters.days) params.set('days', String(filters.days));
      if (filters.check) params.set('check', filters.check);
      if (filters.outcome) params.set('outcome', filters.outcome);
      return `/api/guardrails/events?${params.toString()}`;
    },
    GUARDRAIL_SUMMARY: (agentId?: string, days = 30) =>
      `/api/guardrails/summary?days=${days}` +
      (agentId ? `&agent_id=${agentId}` : ''),
    CREATE_AGENT: '/api/create_agent',
    UPDATE_AGENT: (agent_id: string) => `/api/update_agent/${agent_id}`,
    DELETE_AGENT: (id: string) => `/api/delete_agent?id=${id}`,
    PINNED_AGENTS: '/api/pinned_agents',
    TOGGLE_PIN_AGENT: (id: string) => `/api/pin_agent?id=${id}`,
    SHARED_AGENT: (id: string) => `/api/shared_agent?token=${id}`,
    SHARED_AGENTS: '/api/shared_agents',
    SHARE_AGENT: `/api/share_agent`,
    REMOVE_SHARED_AGENT: (id: string) => `/api/remove_shared_agent?id=${id}`,
    AGENT_WEBHOOK: (id: string) => `/api/agent_webhook?id=${id}`,
    // Only the URL the agent has: never makes one.
    READ_AGENT_WEBHOOK: (id: string) =>
      `/api/agent_webhook?id=${id}&existing_only=true`,
    REGENERATE_AGENT_WEBHOOK: (id: string) =>
      `/api/agent_webhook/regenerate?id=${id}`,
    REGENERATE_AGENT_KEY: (id: string) => `/api/regenerate_agent_key/${id}`,
    EXPORT_AGENT: (id: string) => `/api/export_agent?id=${id}`,
    IMPORT_AGENT_PLAN: '/api/import_agent/plan',
    IMPORT_AGENT: '/api/import_agent',
    TEAMS: '/api/teams',
    TEAM: (id: string) => `/api/teams/${id}`,
    TEAM_MEMBERS: (id: string) => `/api/teams/${id}/members`,
    TEAM_MEMBER: (id: string, memberId: string) =>
      `/api/teams/${id}/members/${encodeURIComponent(memberId)}`,
    TEAM_GRANTS: (id: string) => `/api/teams/${id}/grants`,
    TEAM_TRANSFER_OWNER: (id: string) => `/api/teams/${id}/transfer_owner`,
    // Admins and the Owner while not locked, then the Owner only; closed to access tokens.
    TEAM_OUTSIDE_POLICY: (id: string) =>
      `/api/teams/${encodeURIComponent(id)}/outside_policy`,
    // Every member: the team's shares with other teams and its published agents.
    TEAM_OUTSIDE: (id: string) =>
      `/api/teams/${encodeURIComponent(id)}/outside`,
    // Owner and Admins of the team only; closed to access tokens.
    // Each list from its own offset (`by_person_offset`, `by_agent_offset`).
    TEAM_USAGE: (
      id: string,
      period: 'current' | 'previous' = 'current',
      offsets: TeamUsageOffsets = {},
    ) => {
      const params = new URLSearchParams({ period });
      for (const [name, value] of Object.entries(offsets))
        if (value) params.set(name, String(value));
      return `/api/teams/${encodeURIComponent(id)}/usage?${params.toString()}`;
    },
    // 404 while TEAM_CHAT_EXPORT_ENABLED is off.
    TEAM_CHATS_EXPORT: (id: string) =>
      `/api/teams/${encodeURIComponent(id)}/chats/export`,
    AGENT_OUTSIDE_ACCESS_TAKE_OVER: (agentId: string) =>
      `/api/agents/${encodeURIComponent(agentId)}/outside_access/take_over`,
    WORKSPACES: '/api/workspaces',
    WORKSPACE_MOVE_PLAN: '/api/workspace_moves/plan',
    WORKSPACE_MOVES: '/api/workspace_moves',
    RESOURCE_SHARES: (resourceType: string, resourceId: string) =>
      `/api/resource_shares?resource_type=${resourceType}&resource_id=${resourceId}`,
    RESOURCE_SETTINGS: '/api/resource_settings',
    ALL_TEAMS: '/api/admin/teams',
    // The drafter's routes (session-only on the server; access tokens get 403).
    DRAFTER_CONFIG: '/api/drafter/config',
    DRAFTER_STREAM: '/api/drafter/stream',
    DRAFTER_TURN_CANCEL: (turnId: string) =>
      `/api/drafter/turns/${encodeURIComponent(turnId)}/cancel`,
    DRAFTER_AGENT_GAPS: (agentId: string) =>
      `/api/drafter/agent_gaps?agent_id=${encodeURIComponent(agentId)}`,
    CHECK_PROMPT: '/api/check_prompt',
    PROMPTS: '/api/get_prompts',
    CREATE_PROMPT: '/api/create_prompt',
    DELETE_PROMPT: '/api/delete_prompt',
    UPDATE_PROMPT: '/api/update_prompt',
    SINGLE_PROMPT: (id: string) => `/api/get_single_prompt?id=${id}`,
    DELETE_PATH: (docPath: string) => `/api/delete_old?source_id=${docPath}`,
    MESSAGE_ANALYTICS: '/api/get_message_analytics',
    TOKEN_ANALYTICS: '/api/get_token_analytics',
    FEEDBACK_ANALYTICS: '/api/get_feedback_analytics',
    TOOL_ANALYTICS: '/api/get_tool_analytics',
    SCHEDULE_ANALYTICS: '/api/get_schedule_analytics',
    CONVERSATION_INSIGHTS: '/api/get_conversation_insights',
    DOCS_GAPS: '/api/get_docs_gaps',
    TOPIC_FOLDERS: (agentId: string) =>
      `/api/analytics/topic_folders?agent_id=${encodeURIComponent(agentId)}`,
    AGENT_TOPICS: (agentId: string) =>
      `/api/analytics/topics?agent_id=${encodeURIComponent(agentId)}`,
    DISCOVERED_TOPICS: (agentId: string) =>
      `/api/analytics/discovered_topics?agent_id=${encodeURIComponent(agentId)}`,
    PROMOTE_DISCOVERED_TOPIC: (topicId: string) =>
      `/api/analytics/discovered_topics/${encodeURIComponent(topicId)}/promote`,
    LOGS: `/api/get_user_logs`,
    TRACES: (params: string) => `/api/traces?${params}`,
    MANAGE_SYNC: '/api/manage_sync',
    SYNC_SOURCE: '/api/sync_source',
    WEBSITE: (sourceId: string) =>
      `/api/website?id=${encodeURIComponent(sourceId)}`,
    WEBSITE_SAVE: '/api/website',
    WEBSITE_PAGES: '/api/website/pages',
    WEBSITE_REFRESH: '/api/website/refresh',
    WEBSITE_REMOVE: '/api/website/remove',
    REINGEST_SOURCE: '/api/sources/reingest',
    SOURCE_FROM_ATTACHMENTS: '/api/sources/from_attachments',
    SOURCE: (id: string) => `/api/sources/${id}`,
    SOURCE_CONFIG: (id: string) => `/api/sources/${id}/config`,
    SOURCE_SEARCH: (id: string) => `/api/sources/${id}/search`,
    SOURCE_DEFAULTS: '/api/sources/defaults',
    SOURCE_WORKSPACE: (id: string) =>
      `/api/sources/${encodeURIComponent(id)}/workspace`,
    S3_SKIPPED: (id: string) =>
      `/api/sources/${encodeURIComponent(id)}/s3-skipped`,
    SOURCE_DOCUMENT: (id: string, path: string, docId?: string) =>
      `/api/sources/${encodeURIComponent(id)}/documents?${new URLSearchParams(
        docId ? { path, doc_id: docId } : { path },
      ).toString()}`,
    SOURCE_CHUNK: (
      id: string,
      chunkKey: string,
      excerpt?: string,
      docId?: string,
    ) => {
      const params = new URLSearchParams({ chunk_key: chunkKey });
      if (docId) params.set('doc_id', docId);
      if (excerpt) params.set('excerpt', excerpt);
      return `/api/sources/${id}/chunk?${params.toString()}`;
    },
    CREATE_WIKI: '/api/sources/wiki',
    CONVERT_TO_WIKI: (id: string) => `/api/sources/${id}/wiki/convert`,
    ENABLE_GRAPHRAG: (id: string) => `/api/sources/${id}/graphrag/enable`,
    SOURCE_GRAPH: (id: string, limit?: number) =>
      `/api/sources/${id}/graph${limit ? `?limit=${limit}` : ''}`,
    SOURCE_GRAPH_NODES: (
      id: string,
      params: { q?: string; type?: string; page?: number; perPage?: number },
    ) => {
      const search = new URLSearchParams();
      if (params.q) search.set('q', params.q);
      // An empty type filters to untyped nodes, so it is sent only when set.
      if (params.type !== undefined) search.set('type', params.type);
      if (params.page) search.set('page', String(params.page));
      if (params.perPage) search.set('per_page', String(params.perPage));
      const qs = search.toString();
      return `/api/sources/${id}/graph/nodes${qs ? `?${qs}` : ''}`;
    },
    SOURCE_GRAPH_NODE: (id: string, nodeId: string) =>
      `/api/sources/${id}/graph/node/${encodeURIComponent(nodeId)}`,
    SOURCE_GRAPH_CHUNK: (id: string, chunkId: string) =>
      `/api/sources/${id}/graph/chunk/${encodeURIComponent(chunkId)}`,
    TASK_STATUS: (taskId: string) => `/api/task_status?task_id=${taskId}`,
    WIKI_PAGES: (id: string) => `/api/sources/${id}/wiki/pages`,
    WIKI_PAGE: (id: string, path: string) =>
      `/api/sources/${id}/wiki/page?path=${encodeURIComponent(path)}`,
    WIKI_SETTINGS: (id: string) => `/api/sources/${id}/wiki/settings`,
    WIKI_REVISIONS: (id: string, query: { path?: string; pageId?: string }) =>
      query.pageId
        ? `/api/sources/${id}/wiki/revisions?page_id=${encodeURIComponent(query.pageId)}`
        : `/api/sources/${id}/wiki/revisions?path=${encodeURIComponent(query.path ?? '')}`,
    WIKI_REVISION: (id: string, revisionId: string) =>
      `/api/sources/${id}/wiki/revisions/${encodeURIComponent(revisionId)}`,
    WIKI_REVISION_RESTORE: (id: string, revisionId: string) =>
      `/api/sources/${id}/wiki/revisions/${encodeURIComponent(revisionId)}/restore`,
    WIKI_DELETED_PAGES: (id: string, page: { limit: number; after?: string }) =>
      `/api/sources/${id}/wiki/deleted?${new URLSearchParams({
        limit: String(page.limit),
        ...(page.after ? { after: page.after } : {}),
      }).toString()}`,
    GET_AVAILABLE_TOOLS: '/api/available_tools',
    GET_USER_TOOLS: '/api/get_tools',
    CREATE_TOOL: '/api/create_tool',
    /** A team tool that runs on each person's own account (Editors). */
    CREATE_MEMBER_TOOL: '/api/tools/member',
    UPDATE_TOOL_STATUS: '/api/update_tool_status',
    UPDATE_TOOL: '/api/update_tool',
    DELETE_TOOL: '/api/delete_tool',
    PARSE_SPEC: '/api/parse_spec',
    SYNC_CONNECTOR: '/api/connectors/sync',
    // `owner=team` signs an account in for the team the workspace header
    // names (Admins); without it the account is the caller's own.
    CONNECTOR_AUTH: (
      provider: string,
      connectionId?: string,
      install?: boolean,
      owner?: 'personal' | 'team',
    ) =>
      `/api/connectors/auth?provider=${encodeURIComponent(provider)}${
        connectionId ? `&connection_id=${encodeURIComponent(connectionId)}` : ''
      }${install ? '&install=1' : ''}${owner === 'team' ? '&owner=team' : ''}`,
    CONNECTOR_AUTH_COMPLETE: '/api/connectors/auth/complete',
    CONNECTOR_FILES: '/api/connectors/files',
    CONNECTORS_CATALOG: '/api/connectors/catalog',
    /** The catalog's states for the header's team's connections. */
    CONNECTORS_CATALOG_TEAM: '/api/connectors/catalog?owner=team',
    CONNECTIONS: '/api/connections',
    /** The header's team's connections (any member). */
    CONNECTIONS_TEAM: '/api/connections?owner=team',
    CONNECTION: (id: string) => `/api/connections/${encodeURIComponent(id)}`,
    CONNECTION_DISCONNECT: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/disconnect`,
    CONNECTION_SETUP: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/setup`,
    CONNECTION_RECONNECT: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/reconnect`,
    /** A broken team account's "Tell the Admins": GET when, POST to tell. */
    CONNECTION_TELL_ADMINS: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/tell-admins`,
    CONNECTION_PICKER_TOKEN: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/picker-token`,
    CONNECTION_REFRESH_TOOLS: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/refresh-tools`,
    CONNECTION_TOOL_PERMISSIONS: (id: string, toolId: string) =>
      `/api/connections/${encodeURIComponent(id)}/tools/${encodeURIComponent(toolId)}/permissions`,
    CONNECTION_REPOSITORIES: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/repositories`,
    CONNECTION_LINEAR: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/linear`,
    CONNECTION_TOOL_PARAMETERS: (id: string, toolId: string) =>
      `/api/connections/${encodeURIComponent(id)}/tools/${encodeURIComponent(toolId)}/parameters`,
    CONNECTION_WRITES: (id: string) =>
      `/api/connections/${encodeURIComponent(id)}/writes`,
    TOOL_CREDENTIAL_MODE: (toolId: string) =>
      `/api/connections/tools/${encodeURIComponent(toolId)}/credential-mode`,
    ADMIN_CONNECTORS: '/api/admin/connectors',
    GET_CHUNKS: (
      docId: string,
      page: number,
      per_page: number,
      path?: string,
      search?: string,
      injection?: 'flagged',
      manual?: 'unattached',
      locate?: string,
    ) =>
      `/api/get_chunks?id=${docId}&page=${page}&per_page=${per_page}${
        path ? `&path=${encodeURIComponent(path)}` : ''
      }${search ? `&search=${encodeURIComponent(search)}` : ''}${
        injection ? `&injection=${injection}` : ''
      }${manual ? `&manual=${manual}` : ''}${
        locate ? `&locate=${encodeURIComponent(locate)}` : ''
      }`,
    INJECTION_REVIEW: (sourceId: string) =>
      `/api/sources/${encodeURIComponent(sourceId)}/injection_review`,
    ADD_CHUNK: '/api/add_chunk',
    DELETE_CHUNK: (docId: string, chunkId: string) =>
      `/api/delete_chunk?id=${docId}&chunk_id=${chunkId}`,
    UPDATE_CHUNK: '/api/update_chunk',
    STORE_ATTACHMENT: '/api/store_attachment',
    STT: '/api/stt',
    TTS: '/api/tts',
    LIVE_STT_START: '/api/stt/live/start',
    LIVE_STT_CHUNK: '/api/stt/live/chunk',
    LIVE_STT_FINISH: '/api/stt/live/finish',
    DIRECTORY_STRUCTURE: (docId: string) =>
      `/api/directory_structure?id=${docId}`,
    MANAGE_SOURCE_FILES: '/api/manage_source_files',
    MCP_TEST_CONNECTION: '/api/mcp_server/test',
    MCP_SAVE_SERVER: '/api/mcp_server/save',
    MCP_OAUTH_CANCEL: '/api/mcp_server/oauth_cancel',
    MCP_AUTH_STATUS: '/api/mcp_server/auth_status',
    // The workspace's one tree; `type` narrows the counts to one kind.
    FOLDERS: (type?: 'agent' | 'source' | 'tool' | 'prompt') =>
      type ? `/api/folders?type=${encodeURIComponent(type)}` : '/api/folders',
    FOLDERS_CREATE: '/api/folders',
    FOLDER: (id: string) => `/api/folders/${encodeURIComponent(id)}`,
    FOLDER_ITEMS: '/api/folders/items',
    GET_ARTIFACT: (artifactId: string) => `/api/artifact/${artifactId}`,
    GET_DOCUMENT_ARTIFACT: (artifactId: string) =>
      `/api/artifacts/${artifactId}`,
    LIST_WORKFLOW_RUN_ARTIFACTS: (workflowRunId: string) =>
      `/api/artifacts?workflow_run_id=${encodeURIComponent(workflowRunId)}`,
    DOWNLOAD_ARTIFACT: (
      artifactId: string,
      version?: number,
      disposition?: string,
    ) => {
      const params = new URLSearchParams();
      if (version != null) params.set('version', String(version));
      if (disposition) params.set('disposition', disposition);
      const qs = params.toString();
      return `/api/artifacts/${artifactId}/download${qs ? `?${qs}` : ''}`;
    },
    RESTORE_ARTIFACT: (artifactId: string) =>
      `/api/artifacts/${artifactId}/restore`,
    WORKFLOW_RUN_STEP: (workflowRunId: string, stepIndex: number) =>
      `/api/workflow_runs/${encodeURIComponent(workflowRunId)}/steps/${stepIndex}`,
    WORKFLOW: (id: string) => `/api/workflows/${id}`,
    CUSTOM_MODELS: '/api/user/models',
    /** The header's team's custom models (any member). */
    CUSTOM_MODELS_TEAM: '/api/user/models?owner=team',
    CUSTOM_MODEL: (id: string) => `/api/user/models/${id}`,
    /** Copies the caller's own model into a team (body `team_id`; its Admins). */
    CUSTOM_MODEL_COPY: (id: string) =>
      `/api/user/models/${encodeURIComponent(id)}/copy`,
    CUSTOM_MODEL_TEST: (id: string) => `/api/user/models/${id}/test`,
    /** The owner's agents and workflows that name a model (for a delete confirm). */
    CUSTOM_MODEL_USAGE: (id: string) =>
      `/api/user/models/${encodeURIComponent(id)}/usage`,
    CUSTOM_MODEL_TEST_PAYLOAD: '/api/user/models/test',
    ACTIVITY_NOW: '/api/activity/now',
    /** What waits for the caller, as rows (the "Waiting for you" toast) and per workspace (the switcher's marks); any workspace. */
    ACTIVITY_WAITING_FOR_YOU: '/api/activity/waiting_for_you',
    ACTIVITY_HISTORY: (params: string) => `/api/activity/history?${params}`,
    ACTIVITY_PLANNED: (from: string, to: string, tz: string) =>
      `/api/activity/planned?from=${encodeURIComponent(from)}&to=${encodeURIComponent(to)}&tz=${encodeURIComponent(tz)}`,
    /** A request a run made of the caller (Ask a Person); any workspace. */
    PERSON_REQUEST: (id: string) =>
      `/api/person_requests/${encodeURIComponent(id)}`,
    PERSON_REQUEST_ANSWER: (id: string) =>
      `/api/person_requests/${encodeURIComponent(id)}/answer`,
    PERSON_REQUEST_CANCEL: (id: string) =>
      `/api/person_requests/${encodeURIComponent(id)}/cancel`,
    MESSAGE_CANCEL: (messageId: string) =>
      `/api/messages/${encodeURIComponent(messageId)}/cancel`,
    USER_SCHEDULES: '/api/schedules',
    AGENT_SCHEDULES: (agentId: string) => `/api/agents/${agentId}/schedules`,
    AGENT_SCHEDULE_STATS: (agentId: string, days?: number) =>
      `/api/agents/${agentId}/schedules/stats?days=${days ?? 30}`,
    SCHEDULE: (id: string) => `/api/schedules/${id}`,
    SCHEDULE_RUN_NOW: (id: string) => `/api/schedules/${id}/run`,
    SCHEDULE_TAKE_OVER: (id: string) =>
      `/api/schedules/${encodeURIComponent(id)}/take_over`,
    SCHEDULE_RUNS: (id: string, limit?: number, offset?: number) =>
      `/api/schedules/${id}/runs?limit=${limit ?? 50}&offset=${offset ?? 0}`,
    SCHEDULE_RUN: (id: string, runId: string) =>
      `/api/schedules/${id}/runs/${runId}`,
    DEVICES: '/api/devices',
    DEVICE: (id: string) => `/api/devices/${id}`,
    DEVICE_AUTO_APPROVE: (id: string) => `/api/devices/${id}/auto-approve`,
    DEVICE_AUDIT: (id: string, limit = 100, offset = 0) =>
      `/api/devices/${id}/audit?limit=${limit}&offset=${offset}`,
    DEVICE_PAIRINGS: '/api/devices/pairings',
    DEVICE_PAIRING: (deviceCode: string) =>
      `/api/devices/pairings/${deviceCode}`,
    ACCESS_TOKENS: '/api/user/tokens',
    ACCESS_TOKEN: (id: string) => `/api/user/tokens/${id}`,
    ACCESS_TOKEN_REGENERATE: (id: string) =>
      `/api/user/tokens/${id}/regenerate`,
    ACCESS_TOKEN_TOOL: (id: string) => `/api/user/tokens/${id}/tool`,
    MONITORS: (conversationId?: string) =>
      conversationId
        ? `/api/monitors?conversation_id=${encodeURIComponent(conversationId)}`
        : '/api/monitors',
    MONITOR_ACTION: (id: string, action: 'pause' | 'resume' | 'cancel') =>
      `/api/monitors/${encodeURIComponent(id)}/${action}`,
    MONITOR_SECRET: (id: string) =>
      `/api/monitors/${encodeURIComponent(id)}/secret`,
    MONITOR_SECRET_EXPOSURE: (id: string) =>
      `/api/monitors/${encodeURIComponent(id)}/secret/exposure`,
    APPROVAL: (token: string) => `/api/approvals/${encodeURIComponent(token)}`,
  },
  V1: {
    CHAT_COMPLETIONS: '/v1/chat/completions',
  },
  ADMIN: {
    OVERVIEW: '/api/admin/overview',
    USERS: '/api/admin/users',
    USER: (id: string) => `/api/admin/users/${encodeURIComponent(id)}`,
    USER_ROLE: (id: string) =>
      `/api/admin/users/${encodeURIComponent(id)}/role`,
    USER_REVOKE_SESSIONS: (id: string) =>
      `/api/admin/users/${encodeURIComponent(id)}/revoke-sessions`,
    USER_USAGE: (id: string) =>
      `/api/admin/users/${encodeURIComponent(id)}/usage`,
    ADMINS: '/api/admin/admins',
    USAGE: '/api/admin/usage',
    ACTIVITY: '/api/admin/activity',
    ACTIVITY_EVENTS: '/api/admin/activity/events',
    ACTIVITY_EXPORT: '/api/admin/activity/export',
    QUOTAS: '/api/admin/quotas',
    QUOTA_INSTANCE: '/api/admin/quotas/instance',
    QUOTA_TEAM: (id: string) =>
      `/api/admin/quotas/teams/${encodeURIComponent(id)}`,
    QUOTA_USER: (id: string) =>
      `/api/admin/quotas/users/${encodeURIComponent(id)}`,
    SOURCE_DEFAULTS: '/api/admin/defaults/sources',
    AGENT_DEFAULTS: '/api/admin/defaults/agents',
    MODEL_DEFAULTS: '/api/admin/defaults/models',
    VISUALS_MODE: '/api/admin/defaults/visuals',
    GUARDRAILS: '/api/admin/guardrails',
  },
  CONVERSATION: {
    ANSWER: '/api/answer',
    ANSWER_STREAMING: '/stream',
    FEEDBACK: '/api/feedback',
    CONVERSATION: (id: string) => `/api/get_single_conversation?id=${id}`,
    CONVERSATIONS: '/api/get_conversations',
    SEARCH_CONVERSATIONS: (q: string, limit = 30) =>
      `/api/search_conversations?q=${encodeURIComponent(q)}&limit=${limit}`,
    MESSAGE_TAIL: (messageId: string) => `/api/messages/${messageId}/tail`,
    SHARE_CONVERSATION: (isPromptable: boolean) =>
      `/api/share?isPromptable=${isPromptable}`,
    SHARE_LINKS: (conversationId: string) =>
      `/api/share?conversation_id=${encodeURIComponent(conversationId)}`,
    SHARE_LINK: (identifier: string) =>
      `/api/share/${encodeURIComponent(identifier)}`,
    SHARED_CONVERSATION: (identifier: string) =>
      `/api/shared_conversation/${identifier}`,
    DELETE: (id: string) => `/api/delete_conversation?id=${id}`,
    DELETE_ALL: '/api/delete_all_conversations',
    UPDATE: '/api/update_conversation_name',
    VISUAL: (id: string, shareToken?: string) =>
      shareToken
        ? `/api/visuals/${id}?share_token=${encodeURIComponent(shareToken)}`
        : `/api/visuals/${id}`,
    VISUAL_FRAME: (scripts: boolean) =>
      scripts ? '/api/visual' : '/api/visual?scripts=off',
    FILE_VIEWER: '/api/file-viewer',
    DOCUMENT_VIEWER: '/api/file-viewer?mode=document',
  },
};

export default endpoints;
