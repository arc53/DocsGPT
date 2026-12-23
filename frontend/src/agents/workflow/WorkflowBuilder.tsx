import { StatusTag } from '@/components/ui/status-mark';
import { ACTIONS } from '@/components/ui/actions';
import 'reactflow/dist/style.css';

import isEqual from 'lodash/isEqual';
import { Bot, Link, Users } from 'lucide-react';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';
import { useNavigate, useParams, useSearchParams } from 'react-router-dom';
import ReactFlow, {
  addEdge,
  applyEdgeChanges,
  applyNodeChanges,
  Background,
  Connection,
  Edge,
  EdgeChange,
  Node,
  NodeChange,
  NodeTypes,
  ReactFlowProvider,
  useReactFlow,
  XYPosition,
} from 'reactflow';

import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { EmptyState } from '@/components/ui/empty-state';

import modelService from '../../api/services/modelService';
import userService from '../../api/services/userService';
import AgentDetailsModal from '../../modals/AgentDetailsModal';
import ConfirmationModal from '../../modals/ConfirmationModal';
import { isCustomModelSaveRefusal } from '../../models/customModelErrors';
import { ActiveState } from '../../models/misc';
import {
  isCatalogModel,
  offeredModels,
  withHiddenModels,
} from '../../models/modelGroups';
import ShareToTeamModal from '../../teams/ShareToTeamModal';
import { can, canOpenShare, canPublish } from '../../utils/accessUtils';
import { asRecord } from '../../utils/wireGuards';
import {
  selectCurrentOutsidePolicyOrNull,
  selectWorkspaceId,
  selectWorkspaceRoleOrNull,
  selectWorkspaces,
} from '../../workspace/workspaceSlice';
import {
  selectPrompts,
  selectToken,
  selectWorkflowLimits,
} from '../../preferences/preferenceSlice';
import { agentsListPath } from '../paths';
import AgentPageHeader from '../AgentPageHeader';
import AgentPreviewSheet from '../components/AgentPreviewSheet';

import ResourceStatusNotice, {
  type NamedResource,
  unnamedResourceLabel,
} from '../components/ResourceStatusNotice';
import FloatingResourceNotice from './components/FloatingResourceNotice';
import { useSignInAgain } from '../../connectors/SignInAgainNotice';
import WorkflowDetailsSheet, {
  type WorkflowDetailsSave,
} from './components/WorkflowDetailsSheet';
import type { SponsorAudience } from '../sponsorConsent';
import { Agent, AgentConfig, ResourceSponsor, ResourceState } from '../types';
import { analyticsOf } from '../analyticsConfig';
import { largestModelWindow } from '../contextLimit';
import type { FolderRefDetail } from '../../components/folders/pickedFolders';
import { cleanStarters } from '../starters';
import { useAnalyticsAvailability } from '../../settings/insights/useAnalyticsAvailability';
import { ConditionCase, RetryConfig, WorkflowNode } from '../types/workflow';
import {
  containerData,
  createDefaultLoopConfig,
  findLoopAt,
  LOOP_BODY_ORIGIN,
  LOOP_BODY_TYPES,
  LOOP_DEFAULT_SIZE,
  loopProblems,
  parentsFirst,
  readContainerData,
  sameContainer,
  toLoopPosition,
} from './loopNodeConfig';
import {
  createDefaultCodeConfig,
  normalizeCodeConfig,
  parseCodeJsonSchemaDraft,
  serializeCodeConfig,
  validateCodeJsonSchema,
} from './codeNodeConfig';
import MobileBlocker from './components/MobileBlocker';
import { parseSimpleCel } from './simpleCel';
import { isValidRetryConfig, normalizeRetryConfig } from './retryConfig';
import { extractUpstreamVariables } from './components/PromptTextArea';
import { toDocumentVariableOptions } from './documentConfig';
import { useUndoRedo, WorkflowSnapshot } from './hooks/useUndoRedo';
import {
  askPersonConfigToSave,
  askPersonProblems,
  askPersonSavedFieldKeys,
  askPersonWorkspace,
  createDefaultAskPersonConfig,
  NO_ANSWER_HANDLE,
  normalizeAskPersonConfig,
} from './askPersonConfig';
import { AskPersonWorkspaceContext } from './AskPersonWorkspaceContext';
import {
  AgentNode,
  AskPersonNode,
  CodeNode,
  ConditionNode,
  EndNode,
  LoopNode,
  NoteNode,
  SetStateNode,
  StartNode,
} from './nodes';
import CanvasControls from './CanvasControls';
import NodePalette from './NodePalette';
import { overlongPath, pathLimitMessage, samePathInputs } from './limits';
import { NODE_META, type WorkflowNodeType } from './nodeTones';
import NodePanel from './panels/NodePanel';
import { WorkflowModelsContext } from './WorkflowModelsContext';
import { promptNameMap, WorkflowPromptNamesContext } from './stepPrompt';
import type { ItemWorkspace } from '../../components/pickerScope';
import AgentPanel, { type NodeLeave } from './panels/AgentPanel';
import StartFromAgent from './components/StartFromAgent';
import AskPersonPanel from './panels/AskPersonPanel';
import CodePanel from './panels/CodePanel';
import ConditionPanel from './panels/ConditionPanel';
import LoopPanel from './panels/LoopPanel';
import NotePanel from './panels/NotePanel';
import StatePanel from './panels/StatePanel';
import WorkflowPreview from './WorkflowPreview';
import {
  deletedNodeResources,
  nodeResourceIds,
  stoppedNodeResources,
  WorkflowDeletedResourcesContext,
  withoutNodeResource,
} from './nodeResources';
import {
  type AgentNodeConfig,
  aiDecisionErrors,
  findFreePosition,
  NO_ESCAPE,
  normalizeConditionCases,
  panToReveal,
  schemaErrorText,
  type UserTool,
  validateJsonSchemaConfig,
} from './workflowHelpers';
import { selectWorkflowPreviewStatus } from './workflowPreviewSlice';
import { readerIdFromToken } from '../../utils/personLabel';
import { sponsorAddedBy } from '../sponsorAddedBy';
import { useLeaveGuard } from '../../hooks/useLeaveGuard';
import { useBuilderDirtyState } from '../hooks/useBuilderDirtyState';
import { useSponsoredSave } from '../hooks/useSponsoredSave';
import {
  getToolDisplayName,
  isWorkflowNodeToolVisible,
} from '../../utils/toolUtils';

import type { Model } from '../../models/types';

const PRIMARY_ACTION_SPINNER_DELAY_MS = 180;

/** How a save ended; `cancelled` when the caller declined to sponsor. */
type WorkflowSaveOutcome = 'saved' | 'failed' | 'cancelled';
// A node added from the palette while one is selected lands this far right
// of it (then moves down until it covers nothing).
const ADD_BESIDE_GAP_X = 80;
// Roughly half a node's size, to centre a new node in the view.
const NEW_NODE_HALF_WIDTH = 100;
const NEW_NODE_HALF_HEIGHT = 32;
// A duplicate sits this far down and right of its original.
const DUPLICATE_OFFSET = 40;
// After the docked panel's last resize frame, how long to wait before
// panning a node it hid back into view, and how long the pan takes.
const REVEAL_SETTLE_MS = 100;
const REVEAL_PAN_MS = 300;

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
}

// A modal, popover or menu over the canvas (Add tool, a picker, a confirm):
// its keys are its own.
const LAYER_SELECTOR =
  '[role="dialog"], [role="alertdialog"], [role="menu"], [role="listbox"], [data-radix-popper-content-wrapper]';

function isLayerTarget(target: EventTarget | null): boolean {
  return target instanceof Element && target.closest(LAYER_SELECTOR) !== null;
}

/**
 * Whether a key comes from the canvas: the page itself (nothing focused) or
 * the flow's nodes, edges and pane. A control in the node panel, the
 * palette or a notice is not, so Delete there leaves the selection alone.
 *
 * Args:
 *   target: The keydown's target.
 *
 * Returns:
 *   True when a canvas shortcut such as Delete may act on the selection.
 */
function isCanvasTarget(target: EventTarget | null): boolean {
  if (!(target instanceof Element)) return true;
  if (target === document.body || target === document.documentElement)
    return true;
  return target.closest('.react-flow__renderer') !== null;
}

/**
 * The ids a deletion removes: never Start, and a loop takes the nodes
 * inside it.
 *
 * Args:
 *   nodes: Every node on the canvas.
 *   nodesToDelete: The nodes asked to go.
 *
 * Returns:
 *   The ids of the nodes the deletion removes.
 */
function removableNodeIds(nodes: Node[], nodesToDelete: Node[]): Set<string> {
  const removableIds = new Set(
    nodesToDelete.filter((n) => n.type !== 'start').map((n) => n.id),
  );
  nodes.forEach((n) => {
    if (n.parentNode && removableIds.has(n.parentNode)) {
      removableIds.add(n.id);
    }
  });
  return removableIds;
}

function createEmptyWorkflowAgent(): Agent {
  return {
    id: '',
    name: '',
    description: '',
    image: '',
    source: '',
    chunks: '6',
    retriever: '',
    prompt_id: '',
    tools: [],
    agent_type: 'workflow',
    status: 'published',
  };
}

// Types whose saved ``data`` is the node's config rather than its canvas data.
const CONFIG_DATA_TYPES = new Set([
  'agent',
  'condition',
  'state',
  'loop',
  'ask_person',
]);

/**
 * A canvas node as the workflow API stores it: the type's config (or the
 * node's data), plus the loop it sits in and a loop's canvas size.
 */
function serializeNode(node: Node, personal: boolean): WorkflowNode {
  const data =
    node.type === 'code'
      ? serializeCodeConfig(node.data.config)
      : node.type === 'ask_person'
        ? askPersonConfigToSave(node.data.config, personal)
        : CONFIG_DATA_TYPES.has(node.type ?? '')
          ? node.data.config
          : node.data;
  const extra = containerData(node);
  return {
    id: node.id,
    type: node.type as WorkflowNode['type'],
    title: node.data.title || node.data.label || node.type,
    position: node.position,
    data: Object.keys(extra).length > 0 ? { ...(data ?? {}), ...extra } : data,
  };
}

/**
 * What a save sends, and what the unsaved-changes check compares: the
 * agent's name, description and starters (cleaned, as the server stores
 * them), and the workflow's graph. In Personal an Ask a Person step is sent
 * asking whoever started the run, the only choice the backend takes there.
 */
function createWorkflowPayload(
  name: string,
  description: string,
  starters: string[],
  workflowNodes: Node[],
  workflowEdges: Edge[],
  retryDefaults: RetryConfig | null,
  personal = false,
) {
  return {
    name,
    description,
    starters: cleanStarters(starters),
    // Always sent, so clearing the defaults saves too.
    retry_defaults: normalizeRetryConfig(retryDefaults) ?? null,
    nodes: workflowNodes.map((node) => serializeNode(node, personal)),
    edges: workflowEdges.map((edge) => ({
      id: edge.id,
      source: edge.source,
      target: edge.target,
      sourceHandle: edge.sourceHandle || undefined,
      targetHandle: edge.targetHandle || undefined,
    })),
  };
}

/** The keys the builder writes when it fills in a model. */
const AUTO_FILLED_KEYS = ['model_id', 'llm_name'] as const;

/**
 * A model put on a node that had none, and the node's own `model_id` and
 * `llm_name` before it (a key the node lacked is left out).
 */
type AutoFilledModel = {
  modelId: string;
  previous: Partial<Record<(typeof AUTO_FILLED_KEYS)[number], unknown>>;
};

/**
 * The payload as the user changed it: a model the builder filled in on a node
 * that had none (on select) is taken back out while it is still that model,
 * so it alone never reads as an unsaved change. The node's own values go
 * back where they were, null and empty ones included.
 */
function withoutAutoFilledModels(
  payload: ReturnType<typeof createWorkflowPayload>,
  filled: Record<string, AutoFilledModel>,
): ReturnType<typeof createWorkflowPayload> {
  if (Object.keys(filled).length === 0) return payload;
  return {
    ...payload,
    nodes: payload.nodes.map((node) => {
      const entry = filled[node.id];
      const data = node.data as Record<string, unknown> | undefined;
      if (!entry || !data || data.model_id !== entry.modelId) return node;
      // Filling spreads the old config first, so a key the node had keeps
      // its place and a new one comes last: walking the keys keeps the order.
      const rest: Record<string, unknown> = {};
      Object.entries(data).forEach(([key, value]) => {
        if (!(AUTO_FILLED_KEYS as readonly string[]).includes(key)) {
          rest[key] = value;
        } else if (key in entry.previous) {
          rest[key] = entry.previous[key as keyof typeof entry.previous];
        }
      });
      return { ...node, data: rest } as WorkflowNode;
    }),
  };
}

/**
 * Whether a node's output schema text holds an edit the node doesn't: text
 * that doesn't parse, or a schema other than the one it has. Only a valid
 * schema reaches the node, so a save would send the old one.
 */
function schemaDraftPending(draft: string | undefined, held: unknown): boolean {
  if (draft === undefined) return false;
  if (draft.trim() === '') return held !== undefined && held !== null;
  try {
    return !isEqual(JSON.parse(draft), held);
  } catch {
    return true;
  }
}

const NODE_TYPES: NodeTypes = {
  start: StartNode,
  agent: AgentNode,
  end: EndNode,
  note: NoteNode,
  state: SetStateNode,
  condition: ConditionNode,
  code: CodeNode,
  loop: LoopNode,
  ask_person: AskPersonNode,
};

function WorkflowBuilderInner() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const token = useSelector(selectToken);
  const workspaceRole = useSelector(selectWorkspaceRoleOrNull);
  const outsidePolicy = useSelector(selectCurrentOutsidePolicyOrNull);
  const appWorkspaceId = useSelector(selectWorkspaceId);
  const workspaceRows = useSelector(selectWorkspaces);
  const readerId = useMemo(() => readerIdFromToken(token), [token]);
  const previewStatus = useSelector(selectWorkflowPreviewStatus);
  const limits = useSelector(selectWorkflowLimits);
  const { agentId } = useParams<{ agentId?: string }>();
  const [searchParams] = useSearchParams();
  const folderId = searchParams.get('folder_id');
  // A saved agent's workflow, known once the agent loads or a save creates it.
  const [workflowId, setWorkflowId] = useState<string | null>(null);
  const reactFlowInstance = useReactFlow();
  const [currentAgentId, setCurrentAgentId] = useState<string | null>(
    agentId || null,
  );
  // A saved workflow's agent is loading (the phone screen waits for it).
  const [agentLoading, setAgentLoading] = useState(Boolean(agentId));
  // The agent or its graph failed to load: an error with Retry stands in for
  // the canvas, and nothing saves. Bumping the attempt loads both again.
  const [loadFailed, setLoadFailed] = useState(false);
  const [loadAttempt, setLoadAttempt] = useState(0);
  // The name, description and starters the agent was loaded with: the
  // builder shows and saves the agent's own fields (its workflow's follow
  // them; a workflow has no starters).
  const loadedAgentFields = useRef<{
    name: string;
    description: string;
    starters: string[];
  } | null>(null);
  // The workflow a first save just created: its graph is the one on the
  // canvas, so it isn't read back.
  const justSavedWorkflowId = useRef<string | null>(null);

  const reactFlowWrapper = useRef<HTMLDivElement>(null);
  const paletteRef = useRef<HTMLDivElement>(null);
  const [canvasCovered, setCanvasCovered] = useState(false);
  const handleCanvasCover = useCallback((panel: HTMLElement | null) => {
    // The palette sits outside the panel host. Move focus before its
    // buttons become disabled on a snap or a change of host width.
    if (panel && paletteRef.current?.contains(document.activeElement))
      panel.focus({ preventScroll: true });
    setCanvasCovered(!!panel);
  }, []);

  const [selectedNode, setSelectedNode] = useState<Node | null>(null);
  const [workflowName, setWorkflowName] = useState('New Workflow');
  const [workflowDescription, setWorkflowDescription] = useState('');
  // The agent's starters, cleaned (`agents/starters.ts`).
  const [workflowStarters, setWorkflowStarters] = useState<string[]>([]);
  // What a node's unset retry fields fall back to (``retry_defaults``).
  const [retryDefaults, setRetryDefaults] = useState<RetryConfig | null>(null);
  const [showDetails, setShowDetails] = useState(false);
  // A save asked for by the details sheet runs after its values reach state.
  const [detailsSaveRequested, setDetailsSaveRequested] = useState(false);
  const [detailsSaving, setDetailsSaving] = useState(false);
  const [detailsSaveFailed, setDetailsSaveFailed] = useState(false);
  const [isPublishing, setIsPublishing] = useState(false);
  // Which save is out, so only its button spins.
  const [savingStatus, setSavingStatus] = useState<'draft' | 'published'>(
    'published',
  );
  const [showPrimaryActionSpinner, setShowPrimaryActionSpinner] =
    useState(false);
  const [publishErrors, setPublishErrors] = useState<string[]>([]);
  // The path over the visit limit that the last save kept.
  const [savedPathWarning, setSavedPathWarning] = useState<string | null>(null);
  // Saves ask before a node resource the owner can't use runs with the
  // caller's access, and carry the stopped node resources the caller agreed
  // to run with theirs (takeovers, sent as ``confirm_sponsor``).
  const sponsoredSave = useSponsoredSave({
    refresh: () => void refreshResourceDetails(workflowId),
  });
  const { takeovers } = sponsoredSave;
  // What runs on the nodes with an editor's access and what stopped, from
  // the workflow read (people who may edit it).
  const [workflowResources, setWorkflowResources] = useState<{
    sponsors: ResourceSponsor[];
    states: ResourceState[];
    audience?: SponsorAudience;
  }>({ sponsors: [], states: [] });
  // Bumped after a reconnect so the run state is read again.
  const [resourcesReloadKey, setResourcesReloadKey] = useState(0);
  // What the error list is about: a preview, a save, or a first publish.
  const [errorContext, setErrorContext] = useState<
    'preview' | 'save' | 'publish'
  >('publish');
  const [showNodeConfig, setShowNodeConfig] = useState(false);
  const [showPreview, setShowPreview] = useState(false);
  const [deleteConfirmation, setDeleteConfirmation] =
    useState<ActiveState>('INACTIVE');
  const [agentDetails, setAgentDetails] = useState<ActiveState>('INACTIVE');
  // Access details opened from Share to allow changes: its allowlist unfolds.
  const [detailsOnApiWrites, setDetailsOnApiWrites] = useState(false);
  const [shareModalOpen, setShareModalOpen] = useState(false);
  const [isDeletingAgent, setIsDeletingAgent] = useState(false);
  // The delete confirm's Alert text after a failed delete.
  const [deleteError, setDeleteError] = useState<string>();
  const [currentAgent, setCurrentAgent] = useState<Agent>(
    createEmptyWorkflowAgent(),
  );
  const holderWorkspace = (currentAgent as { workspace?: ItemWorkspace })
    .workspace;
  // Where the workflow lives: Ask a Person asks only its starter in Personal.
  const askWorkspace = useMemo(
    () => askPersonWorkspace(holderWorkspace, appWorkspaceId, workspaceRows),
    [holderWorkspace, appWorkspaceId, workspaceRows],
  );
  const askPersonal = askWorkspace.personal;
  // Read by the graph load, which must not run again when it changes.
  const askPersonalRef = useRef(askPersonal);
  askPersonalRef.current = askPersonal;
  const [imageFile, setImageFile] = useState<File | null>(null);
  // The config keys changed in Workflow details (insights, context limit),
  // laid over the saved config with the next save; null when none changed.
  const [pendingConfig, setPendingConfig] = useState<AgentConfig | null>(null);
  const analyticsAvailability = useAnalyticsAvailability();
  const [listedModels, setListedModels] = useState<Model[]>([]);
  // A node's model resolves in the owner's account, so a team editor picks
  // from the owner's custom models, not their own (the save refuses those).
  // Null for the owner.
  const [ownerModels, setOwnerModels] = useState<Model[] | null>(null);
  const availableModels = useMemo(
    () =>
      ownerModels
        ? [
            // The catalog from the list; every custom model is the owner's
            // (a team's own models come with the list too: not twice).
            ...listedModels.filter(isCatalogModel),
            ...ownerModels,
          ]
        : listedModels,
    [listedModels, ownerModels],
  );
  // What a new choice may take; `availableModels` also names saved hidden ones.
  const modelsOnOffer = useMemo(
    () => offeredModels(availableModels),
    [availableModels],
  );
  const modelNames = useMemo(
    () =>
      Object.fromEntries(
        availableModels.map((model) => [model.id, model.display_name]),
      ),
    [availableModels],
  );
  const [defaultAgentModelId, setDefaultAgentModelId] = useState('');
  // Models filled in on nodes that had none, by node id, until a save
  // stores them: not a change the user made.
  const [autoFilledModels, setAutoFilledModels] = useState<
    Record<string, AutoFilledModel>
  >({});
  const [availableTools, setAvailableTools] = useState<UserTool[]>([]);
  // Names of every tool and source the saved graph references, whoever owns
  // them, so node pickers keep a remove-only option for the owner's private
  // ones (GET /api/workflows/<id> ``ref_details``).
  const [nodeRefNames, setNodeRefNames] = useState<{
    tools: { id: string; label: string; name?: string }[];
    sources: { id: string; label: string }[];
    folders: FolderRefDetail[];
    prompts: { id: string; label: string }[];
  }>({ tools: [], sources: [], folders: [], prompts: [] });
  // The steps' prompt names for the canvas cards, as their panel names them.
  const storedPrompts = useSelector(selectPrompts);
  const promptNames = useMemo(
    () =>
      promptNameMap(
        Array.isArray(storedPrompts) ? storedPrompts : null,
        nodeRefNames.prompts,
      ),
    [storedPrompts, nodeRefNames.prompts],
  );
  // The open step's prompt view: the panel widens for it.
  const [nodePromptOpen, setNodePromptOpen] = useState(false);
  // The open step's prompt view holds unsaved text, which the graph doesn't.
  const [nodePromptDirty, setNodePromptDirty] = useState(false);
  // The AI Agent step whose menu asked for Start from an agent.
  const [copyFromAgentFor, setCopyFromAgentFor] = useState<string | null>(null);
  const [agentJsonSchemaDrafts, setAgentJsonSchemaDrafts] = useState<
    Record<string, string>
  >({});
  const [agentJsonSchemaErrors, setAgentJsonSchemaErrors] = useState<
    Record<string, string | null>
  >({});

  const nodeTypes = NODE_TYPES;

  const initialNodes: Node[] = useMemo(
    () => [
      {
        id: 'start',
        type: 'start',
        data: { label: 'Start' },
        position: { x: 250, y: 50 },
      },
    ],
    [],
  );

  const [nodes, setNodes] = useState<Node[]>(initialNodes);
  const [edges, setEdges] = useState<Edge[]>([]);

  const buildWorkflowPayload = useCallback(
    () =>
      createWorkflowPayload(
        workflowName,
        workflowDescription,
        workflowStarters,
        nodes,
        edges,
        retryDefaults,
        askPersonal,
      ),
    [
      workflowName,
      workflowDescription,
      workflowStarters,
      nodes,
      edges,
      retryDefaults,
      askPersonal,
    ],
  );

  const workflowPayloadSignature = useMemo(
    () =>
      JSON.stringify(
        withoutAutoFilledModels(buildWorkflowPayload(), autoFilledModels),
      ),
    [buildWorkflowPayload, autoFilledModels],
  );
  // A new workflow compares with what it opened with (its Start node); a
  // saved one with what was loaded, then with each save.
  const [opensNew] = useState(() => !agentId);
  // Nodes whose schema text holds an edit they don't: unsaved work that no
  // save can send yet.
  const pendingSchemaNodes = useMemo(
    () =>
      nodes.filter((node) =>
        schemaDraftPending(
          agentJsonSchemaDrafts[node.id],
          node.data?.config?.json_schema,
        ),
      ),
    [nodes, agentJsonSchemaDrafts],
  );
  const {
    dirty: hasUnsavedWork,
    hasBaseline,
    markSaved,
    baseline: savedPayload,
  } = useBuilderDirtyState(workflowPayloadSignature, {
    ready: opensNew,
    extras:
      imageFile !== null ||
      pendingConfig !== null ||
      takeovers.length > 0 ||
      pendingSchemaNodes.length > 0,
  });
  // Each Ask a Person step's field keys as last loaded or saved: a renamed
  // field keeps those, since later steps may read them.
  const savedFieldKeys = useMemo(
    () => askPersonSavedFieldKeys(savedPayload),
    [savedPayload],
  );
  // Saves wait for what they would replace: the graph (or, for a draft with
  // none yet, the agent) has loaded, and no load failed.
  const canSave = hasBaseline && !loadFailed;
  // A node's Go to link asks first while there is unsaved work, the open
  // step's prompt text included.
  const leaveGuard = useLeaveGuard(hasUnsavedWork || nodePromptDirty);
  // A broken connection signs in again in place, or on its connector page,
  // which is an exit like any other.
  const signInAgain = useSignInAgain({
    onConnected: () => {
      setResourcesReloadKey((key) => key + 1);
      // The node pickers' Reconnect badges follow the connection.
      void loadTools().catch(() => undefined);
    },
    onNavigate: leaveGuard.leaveTo,
  });

  const handleHistoryRestore = useCallback(
    (snapshot: WorkflowSnapshot) => {
      setAgentJsonSchemaDrafts({});
      setAgentJsonSchemaErrors({});
      if (!selectedNode) return;
      const restoredNode = snapshot.nodes.find((n) => n.id === selectedNode.id);
      if (restoredNode) {
        setSelectedNode(restoredNode);
      } else {
        setSelectedNode(null);
        setShowNodeConfig(false);
      }
    },
    [selectedNode],
  );

  const {
    takeSnapshot,
    undo: undoNow,
    redo: redoNow,
    peekUndo,
    peekRedo,
    clearHistory,
    canUndo,
    canRedo,
  } = useUndoRedo({
    nodes,
    edges,
    setNodes,
    setEdges,
    onRestore: handleHistoryRestore,
  });

  const snapshotBeforeCanvasChange = useCallback(
    () => takeSnapshot(),
    [takeSnapshot],
  );

  const onNodesChange = useCallback(
    (changes: NodeChange[]) =>
      setNodes((nds) => applyNodeChanges(changes, nds)),
    [],
  );

  const onEdgesChange = useCallback(
    (changes: EdgeChange[]) =>
      setEdges((eds) => applyEdgeChanges(changes, eds)),
    [],
  );

  const onConnect = useCallback(
    (params: Connection) => {
      // The nodes in a loop run per item: they connect only to each other.
      if (!sameContainer(nodes, params.source, params.target)) return;
      const exists = edges.some(
        (e) =>
          e.source === params.source &&
          e.sourceHandle === params.sourceHandle &&
          e.target === params.target &&
          e.targetHandle === params.targetHandle,
      );
      if (exists) return;

      takeSnapshot();

      const targetNode = nodes.find((n) => n.id === params.target);
      const isEndNode = targetNode?.type === 'end';

      setEdges((eds) => {
        const filtered = eds.filter(
          (e) =>
            !(
              e.source === params.source &&
              e.sourceHandle === (params.sourceHandle ?? null)
            ) &&
            // End nodes accept multiple incoming edges
            (isEndNode ||
              !(
                e.target === params.target &&
                e.targetHandle === (params.targetHandle ?? null)
              )),
        );
        return addEdge(params, filtered);
      });
    },
    [nodes, edges, takeSnapshot],
  );

  const onEdgeClick = useCallback(
    (_event: React.MouseEvent, edge: Edge) => {
      takeSnapshot();
      setEdges((eds) => eds.filter((e) => e.id !== edge.id));
    },
    [takeSnapshot],
  );

  const handleNodeDragStart = useCallback(
    (e: React.DragEvent, nodeType: string) => {
      e.dataTransfer.setData('application/reactflow', nodeType);
      e.dataTransfer.effectAllowed = 'move';
      const el = e.currentTarget as HTMLElement;
      const clone = el.cloneNode(true) as HTMLElement;
      clone.style.position = 'absolute';
      clone.style.top = '-9999px';
      clone.style.width = `${el.offsetWidth}px`;
      clone.style.borderRadius = '9999px';
      clone.style.overflow = 'hidden';
      document.body.appendChild(clone);
      e.dataTransfer.setDragImage(
        clone,
        clone.offsetWidth / 2,
        clone.offsetHeight / 2,
      );
      requestAnimationFrame(() => document.body.removeChild(clone));
    },
    [],
  );

  const onDragOver = useCallback((event: React.DragEvent) => {
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
  }, []);

  /**
   * Add a node of a palette type at a flow position, with its default config.
   * Inside a loop the position is relative to the loop. Takes an undo
   * snapshot first; the selection is left as it was.
   */
  const createNode = useCallback(
    (type: string, position: XYPosition, loop?: Node) => {
      takeSnapshot();

      // Named as the palette names it, in the user's language.
      const labelKey = NODE_META[type as WorkflowNodeType]?.labelKey;
      const title = labelKey ? t(labelKey) : `${type} node`;
      const baseNode: Node = {
        id: `${type}_${Date.now()}`,
        type,
        position,
        data: { title, label: title },
      };

      if (type === 'agent') {
        const defaultModel = availableModels.find(
          (model) => model.id === defaultAgentModelId,
        );
        baseNode.data.config = {
          agent_type: 'classic',
          model_id: defaultModel?.id ?? '',
          llm_name: defaultModel?.provider ?? '',
          // The default prompt, as on a new agent, so the step runs as
          // added; its own text stays empty until the first row is picked.
          system_prompt: '',
          prompt_id: 'default',
          prompt_template: '',
          stream_to_user: true,
          sources: [],
          tools: [],
        } as AgentNodeConfig;
      } else if (type === 'state') {
        baseNode.data.config = {
          operations: [{ expression: '', target_variable: '' }],
        };
      } else if (type === 'condition') {
        baseNode.data.config = {
          mode: 'simple',
          cases: [{ name: '', expression: '', sourceHandle: 'case_0' }],
        };
      } else if (type === 'code') {
        baseNode.data.config = createDefaultCodeConfig();
      } else if (type === 'ask_person') {
        baseNode.data.config = createDefaultAskPersonConfig({
          approve: t('agents.workflow.askPerson.approve'),
          reject: t('agents.workflow.askPerson.reject'),
        });
      } else if (type === 'loop') {
        baseNode.data.config = createDefaultLoopConfig();
        baseNode.style = { ...LOOP_DEFAULT_SIZE };
      }
      if (loop) {
        baseNode.parentNode = loop.id;
        baseNode.extent = 'parent';
      }

      setNodes((nds) => nds.concat(baseNode));
    },
    [availableModels, defaultAgentModelId, takeSnapshot, t],
  );

  const onDrop = useCallback(
    (event: React.DragEvent) => {
      event.preventDefault();

      const type = event.dataTransfer.getData('application/reactflow');
      if (!type) return;

      const point = reactFlowInstance.screenToFlowPosition({
        x: event.clientX,
        y: event.clientY,
      });
      // Dropped on a loop: the node joins its body.
      const loop = LOOP_BODY_TYPES.has(type)
        ? findLoopAt(nodes, point)
        : undefined;
      createNode(type, loop ? toLoopPosition(loop, point) : point, loop);
    },
    [reactFlowInstance, createNode, nodes],
  );

  // Click or Enter on a palette pill: beside the selected node, else in the
  // middle of what the canvas shows.
  const handleAddNodeFromPalette = useCallback(
    (type: string) => {
      const anchor = selectedNode
        ? nodes.find((n) => n.id === selectedNode.id)
        : undefined;
      const fitsInLoop = LOOP_BODY_TYPES.has(type);
      // A selected loop takes the new node into its body.
      if (anchor?.type === 'loop' && fitsInLoop) {
        createNode(
          type,
          findFreePosition(
            nodes.filter((n) => n.parentNode === anchor.id),
            LOOP_BODY_ORIGIN,
          ),
          anchor,
        );
        return;
      }
      // Beside a node inside a loop stays inside it, when the type may.
      const anchorLoop =
        anchor?.parentNode && fitsInLoop
          ? nodes.find((n) => n.id === anchor.parentNode)
          : undefined;
      if (anchor && (anchorLoop || !anchor.parentNode)) {
        createNode(
          type,
          findFreePosition(
            nodes.filter((n) => (n.parentNode || undefined) === anchorLoop?.id),
            {
              x: anchor.position.x + (anchor.width ?? 0) + ADD_BESIDE_GAP_X,
              y: anchor.position.y,
            },
          ),
          anchorLoop,
        );
        return;
      }
      const rect = reactFlowWrapper.current?.getBoundingClientRect();
      const center = rect
        ? reactFlowInstance.screenToFlowPosition({
            x: rect.left + rect.width / 2,
            y: rect.top + rect.height / 2,
          })
        : { x: 0, y: 0 };
      // Positions are a node's top-left corner; centre a typical node.
      createNode(
        type,
        findFreePosition(
          nodes.filter((n) => !n.parentNode),
          {
            x: center.x - NEW_NODE_HALF_WIDTH,
            y: center.y - NEW_NODE_HALF_HEIGHT,
          },
        ),
      );
    },
    [selectedNode, nodes, createNode, reactFlowInstance],
  );

  // The open AI Agent step's way out of its prompt view (AgentPanel fills
  // it): closing the panel or opening another node waits until unsaved
  // text there has its answer.
  const nodeLeaveRef = useRef<NodeLeave | null>(null);
  const leaveOpenNode = useCallback((then: () => void) => {
    const leave = nodeLeaveRef.current;
    if (leave) leave(then);
    else then();
  }, []);
  const openNodeIdRef = useRef<string | null>(null);
  useEffect(() => {
    openNodeIdRef.current = showNodeConfig ? (selectedNode?.id ?? null) : null;
  });

  // Undo and Redo that would remove the open node leave it first: unsaved
  // prompt text there isn't in the graph history.
  const restoreLeaving = useCallback(
    (restored: WorkflowSnapshot | undefined, restore: () => void) => {
      const openId = openNodeIdRef.current;
      if (openId && restored && !restored.nodes.some((n) => n.id === openId)) {
        leaveOpenNode(restore);
      } else restore();
    },
    [leaveOpenNode],
  );
  const undo = useCallback(
    () => restoreLeaving(peekUndo(), undoNow),
    [restoreLeaving, peekUndo, undoNow],
  );
  const redo = useCallback(
    () => restoreLeaving(peekRedo(), redoNow),
    [restoreLeaving, peekRedo, redoNow],
  );

  const handleNodeClick = useCallback(
    (_event: React.MouseEvent, node: Node) => {
      const open = () => {
        setSelectedNode(node);
        setShowNodeConfig(true);
      };
      // The node whose panel is open already shows: nothing to leave.
      if (openNodeIdRef.current === node.id) open();
      else leaveOpenNode(open);
    },
    [leaveOpenNode],
  );

  const deleteNodesAndEdges = useCallback(
    (nodesToDelete: Node[], edgesToDelete: Edge[]) => {
      const removableIds = removableNodeIds(nodes, nodesToDelete);
      const edgeIdsToDelete = new Set(edgesToDelete.map((e) => e.id));
      if (removableIds.size === 0 && edgeIdsToDelete.size === 0) return;

      takeSnapshot();
      setNodes((nds) => nds.filter((n) => !removableIds.has(n.id)));
      setEdges((eds) =>
        eds.filter(
          (e) =>
            !edgeIdsToDelete.has(e.id) &&
            !removableIds.has(e.source) &&
            !removableIds.has(e.target),
        ),
      );
      const dropRemoved = <T,>(prev: Record<string, T>): Record<string, T> => {
        const next = { ...prev };
        let changed = false;
        removableIds.forEach((id) => {
          if (id in next) {
            delete next[id];
            changed = true;
          }
        });
        return changed ? next : prev;
      };
      setAgentJsonSchemaDrafts(dropRemoved);
      setAgentJsonSchemaErrors(dropRemoved);
      if (selectedNode && removableIds.has(selectedNode.id)) {
        setSelectedNode(null);
        setShowNodeConfig(false);
      }
    },
    [nodes, selectedNode, takeSnapshot],
  );

  // A deletion that takes the open node leaves it first, as Undo does:
  // unsaved prompt text there isn't in the graph.
  const deleteLeaving = useCallback(
    (nodesToDelete: Node[], edgesToDelete: Edge[]) => {
      const openId = openNodeIdRef.current;
      const remove = () => deleteNodesAndEdges(nodesToDelete, edgesToDelete);
      if (openId && removableNodeIds(nodes, nodesToDelete).has(openId)) {
        leaveOpenNode(remove);
      } else remove();
    },
    [nodes, deleteNodesAndEdges, leaveOpenNode],
  );

  const handleDeleteNode = useCallback(() => {
    if (!selectedNode) return;
    deleteLeaving([selectedNode], []);
  }, [selectedNode, deleteLeaving]);

  // Clone the open node beside itself and open the copy, once the open
  // node lets go. The copy waits for the render after that: the leave
  // dialog's Save puts the prompt view's text on the node just before it
  // lets go, so the copy holds it.
  const [duplicateOf, setDuplicateOf] = useState<string | null>(null);
  const handleDuplicateNode = useCallback(() => {
    if (!selectedNode || selectedNode.type === 'start') return;
    const id = selectedNode.id;
    leaveOpenNode(() => setDuplicateOf(id));
  }, [selectedNode, leaveOpenNode]);

  useEffect(() => {
    if (!duplicateOf) return;
    setDuplicateOf(null);
    const original = nodes.find((n) => n.id === duplicateOf);
    if (!original) return;
    const stamp = Date.now();
    const copy: Node = {
      id: `${original.type}_${stamp}`,
      type: original.type,
      position: {
        x: original.position.x + DUPLICATE_OFFSET,
        y: original.position.y + DUPLICATE_OFFSET,
      },
      data: structuredClone(original.data),
      selected: true,
      ...(original.parentNode
        ? { parentNode: original.parentNode, extent: original.extent }
        : {}),
      ...(original.style ? { style: { ...original.style } } : {}),
    };
    // A loop's copy gets copies of the nodes inside it and their edges.
    const children = nodes.filter((n) => n.parentNode === original.id);
    const childIds = new Map(
      children.map((child, index) => [
        child.id,
        `${child.type}_${stamp}_${index}`,
      ]),
    );
    const childCopies: Node[] = children.map((child) => ({
      id: childIds.get(child.id) as string,
      type: child.type,
      position: { ...child.position },
      data: structuredClone(child.data),
      parentNode: copy.id,
      extent: 'parent',
    }));
    const edgeCopies: Edge[] = edges
      .filter((edge) => childIds.has(edge.source) && childIds.has(edge.target))
      .map((edge) => ({
        ...edge,
        id: `${edge.id}_${stamp}`,
        source: childIds.get(edge.source) as string,
        target: childIds.get(edge.target) as string,
        selected: false,
      }));
    takeSnapshot();
    setNodes((nds) =>
      nds
        .map((n) => (n.selected ? { ...n, selected: false } : n))
        .concat(copy, childCopies),
    );
    if (edgeCopies.length > 0) setEdges((eds) => eds.concat(edgeCopies));
    setSelectedNode(copy);
    setShowNodeConfig(true);
  }, [duplicateOf, nodes, edges, takeSnapshot]);

  const handleRemoveConditionBranch = useCallback(
    (sourceHandle: string) => {
      if (!selectedNode) return;
      const nodeId = selectedNode.id;
      setEdges((eds) =>
        eds.filter(
          (edge) =>
            !(edge.source === nodeId && edge.sourceHandle === sourceHandle),
        ),
      );
    },
    [selectedNode],
  );

  const handleUpdateNodeData = useCallback(
    (data: Record<string, unknown>, options?: { snapshot?: boolean }) => {
      if (!selectedNode) return;
      if (options?.snapshot !== false) {
        // Group per node so a burst of keystrokes becomes one undo step
        takeSnapshot(`node-data:${selectedNode.id}`);
      }
      setNodes((nds) =>
        nds.map((n) =>
          n.id === selectedNode.id ? { ...n, data: { ...n.data, ...data } } : n,
        ),
      );
      setSelectedNode((prev) =>
        prev ? { ...prev, data: { ...prev.data, ...data } } : null,
      );
    },
    [selectedNode, takeSnapshot],
  );

  const handleAgentJsonSchemaChange = useCallback(
    (text: string) => {
      if (!selectedNode || selectedNode.type !== 'agent') return;

      const nodeId = selectedNode.id;
      setAgentJsonSchemaDrafts((prev) => ({ ...prev, [nodeId]: text }));

      if (text.trim() === '') {
        setAgentJsonSchemaErrors((prev) => ({ ...prev, [nodeId]: null }));
        handleUpdateNodeData({
          config: {
            ...(selectedNode.data.config || {}),
            json_schema: undefined,
          },
        });
        return;
      }

      try {
        const parsed = JSON.parse(text);
        const validationError = validateJsonSchemaConfig(parsed);
        setAgentJsonSchemaErrors((prev) => ({
          ...prev,
          [nodeId]: validationError,
        }));
        if (!validationError) {
          handleUpdateNodeData({
            config: {
              ...(selectedNode.data.config || {}),
              json_schema: parsed,
            },
          });
        }
      } catch {
        setAgentJsonSchemaErrors((prev) => ({
          ...prev,
          [nodeId]: 'must be valid JSON',
        }));
      }
    },
    [handleUpdateNodeData, selectedNode],
  );

  // The ask lasts while its step stays open.
  const selectedNodeId = selectedNode?.id;
  useEffect(() => {
    setCopyFromAgentFor((asked) => (asked === selectedNodeId ? asked : null));
  }, [selectedNodeId]);

  // The docked panel narrows the canvas as it opens or widens (an AI Agent
  // step's prompt view, Expand), or covers it at full width. Once it has
  // settled, an open node it hid pans back into what is left; one still in
  // view keeps the canvas where it is.
  const openNodeId = showNodeConfig ? selectedNodeId : undefined;
  useEffect(() => {
    const canvas = reactFlowWrapper.current;
    if (!openNodeId || !canvas || typeof ResizeObserver === 'undefined') {
      return;
    }
    const host = canvas.parentElement;
    const getPanel = () => host?.querySelector('[data-slot="side-panel"]');
    const visibleCanvas = () => {
      const rect = canvas.getBoundingClientRect();
      // At full width the panel lies over the canvas instead of beside it.
      const panel = getPanel();
      const right = panel
        ? Math.min(rect.right, panel.getBoundingClientRect().left)
        : rect.right;
      return { width: right - rect.left, height: rect.height };
    };
    let settledWidth: number | undefined;
    const reveal = () => {
      if (host?.hasAttribute('data-resizing-panel')) return;
      // A click or cancelled drag also fires panelresizeend. Preserve the
      // user's pan if the canvas ends up with the same visible width.
      const visible = visibleCanvas();
      if (visible.width === settledWidth) return;
      settledWidth = visible.width;
      const node = reactFlowInstance.getNode(openNodeId);
      if (!node?.positionAbsolute) return;
      const next = panToReveal(
        reactFlowInstance.getViewport(),
        {
          ...node.positionAbsolute,
          width: node.width ?? 0,
          height: node.height ?? 0,
        },
        visible,
      );
      if (!next) return;
      const reduced =
        typeof window.matchMedia === 'function' &&
        window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      reactFlowInstance.setViewport(next, {
        duration: reduced ? 0 : REVEAL_PAN_MS,
      });
    };
    let timer: number | undefined;
    const scheduleReveal = () => {
      // A pause mid-drag isn't the end. On release allow the snap to settle.
      window.clearTimeout(timer);
      if (host?.hasAttribute('data-resizing-panel')) return;
      if (settledWidth === undefined) {
        settledWidth = visibleCanvas().width;
        return;
      }
      timer = window.setTimeout(reveal, REVEAL_SETTLE_MS);
    };
    // A full panel reserves its collapsed width. Only the panel changes
    // width as it uncovers the canvas.
    const observer = new ResizeObserver(scheduleReveal);
    observer.observe(canvas);
    const panel = getPanel();
    if (panel) observer.observe(panel);
    host?.addEventListener('panelresizeend', scheduleReveal);
    return () => {
      host?.removeEventListener('panelresizeend', scheduleReveal);
      observer.disconnect();
      window.clearTimeout(timer);
    };
  }, [openNodeId, reactFlowInstance]);

  // An agent copied onto the open step: its config fields, and its schema
  // as the step's schema field shows it.
  const handleCopyFromAgent = useCallback(
    (patch: Record<string, unknown>, schemaText: string) => {
      if (!selectedNode || selectedNode.type !== 'agent') return;
      const nodeId = selectedNode.id;
      setAgentJsonSchemaDrafts((prev) => ({ ...prev, [nodeId]: schemaText }));
      setAgentJsonSchemaErrors((prev) => ({
        ...prev,
        [nodeId]: validateJsonSchemaConfig(patch.json_schema),
      }));
      handleUpdateNodeData({
        config: { ...(selectedNode.data.config || {}), ...patch },
      });
    },
    [handleUpdateNodeData, selectedNode],
  );

  const handleCodeJsonSchemaChange = useCallback(
    (text: string) => {
      if (!selectedNode || selectedNode.type !== 'code') return;

      const nodeId = selectedNode.id;
      setAgentJsonSchemaDrafts((prev) => ({ ...prev, [nodeId]: text }));

      const { schema, error } = parseCodeJsonSchemaDraft(text);
      setAgentJsonSchemaErrors((prev) => ({ ...prev, [nodeId]: error }));
      if (!error) {
        handleUpdateNodeData({
          config: {
            ...(selectedNode.data.config || {}),
            json_schema: schema,
          },
        });
      }
    },
    [handleUpdateNodeData, selectedNode],
  );

  const navigateBackToAgents = useCallback(() => {
    navigate(agentsListPath(folderId));
  }, [navigate, folderId]);

  // Access details saves these itself; the builder's copy follows, so the
  // dialog (desktop or phone) reopens on what was saved.
  const handleKeyRegenerated = useCallback(
    (key: string) => setCurrentAgent((prev) => ({ ...prev, key })),
    [],
  );
  const handleConfigChange = useCallback(
    (config: AgentConfig, updatedAt?: string) =>
      setCurrentAgent((prev) => ({
        ...prev,
        // The allowlist save moved the stamp the next save sends.
        updated_at: updatedAt ?? prev.updated_at,
        config: {
          ...(prev.config ?? {}),
          api_write_allowlist: config.api_write_allowlist,
        },
      })),
    [],
  );

  const handleDeleteAgent = useCallback(async () => {
    const agentToDelete = currentAgentId || currentAgent.id;
    if (!agentToDelete) return;
    setIsDeletingAgent(true);
    try {
      const response = await userService.deleteAgent(agentToDelete, token);
      if (!response.ok) {
        const errorData = await response.json().catch(() => ({}));
        throw new Error(
          errorData.message || t('agents.workflow.builder.deleteFailed'),
        );
      }
      navigateBackToAgents();
    } catch (error) {
      // Rethrown so the confirm stays open and shows deleteError.
      setDeleteError(
        (error instanceof Error && error.message) ||
          t('agents.workflow.builder.deleteFailed'),
      );
      throw error;
    } finally {
      setIsDeletingAgent(false);
    }
  }, [currentAgentId, currentAgent.id, token, navigateBackToAgents, t]);

  useEffect(() => {
    if (!isPublishing) {
      setShowPrimaryActionSpinner(false);
      return;
    }

    const spinnerTimer = window.setTimeout(() => {
      setShowPrimaryActionSpinner(true);
    }, PRIMARY_ACTION_SPINNER_DELAY_MS);

    return () => window.clearTimeout(spinnerTimer);
  }, [isPublishing]);

  useEffect(() => {
    // Shared guard for the canvas shortcuts (undo/redo, Delete/Backspace to
    // remove the selection, Escape to close the config panel): ignore the
    // keystroke while typing in a field, while the Preview Sheet is open (its
    // own inputs own the keys — a stray Delete there must not delete the node
    // behind it), when it comes from a dialog, popover or menu (Backspace on
    // an Add tool card), or once another handler has already consumed the
    // event. Kept in one place so the branches can't drift apart. Delete
    // and Backspace act only from the canvas itself (`isCanvasTarget`).
    const shouldIgnoreShortcut = (e: KeyboardEvent): boolean =>
      e.defaultPrevented ||
      showPreview ||
      showDetails ||
      isEditableTarget(e.target) ||
      isLayerTarget(e.target);

    const handleKeyDown = (e: KeyboardEvent) => {
      if (shouldIgnoreShortcut(e)) return;

      if (e.ctrlKey || e.metaKey) {
        const key = e.key.toLowerCase();
        if (key === 'z') {
          e.preventDefault();
          if (e.shiftKey) redo();
          else undo();
          return;
        }
        if (key === 'y') {
          e.preventDefault();
          redo();
          return;
        }
      }
      if (
        (e.key === 'Delete' || e.key === 'Backspace') &&
        isCanvasTarget(e.target)
      ) {
        e.preventDefault();
        if (canvasCovered) return;
        deleteLeaving(
          nodes.filter((n) => n.selected || n.id === selectedNode?.id),
          edges.filter((edge) => edge.selected),
        );
      }
      if (e.key === 'Escape') {
        leaveOpenNode(() => {
          setShowNodeConfig(false);
          setSelectedNode(null);
        });
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [
    nodes,
    edges,
    selectedNode,
    deleteLeaving,
    canvasCovered,
    undo,
    redo,
    showPreview,
    showDetails,
    leaveOpenNode,
  ]);

  const handlePaneClick = useCallback(() => {
    leaveOpenNode(() => {
      setShowNodeConfig(false);
      setSelectedNode(null);
    });
  }, [leaveOpenNode]);

  // The tools a node can pick, loaded with the models and again when a node
  // adds one from its Tools picker. Shared tools the caller can't add to
  // their own agents and tools the server attaches by itself stay out.
  const loadTools = useCallback(async (): Promise<UserTool[]> => {
    const response = await userService.getUserTools(token);
    if (!response.ok) throw new Error('Failed to load tools');
    const data = await response.json();
    const tools = (data.tools as UserTool[]).filter(isWorkflowNodeToolVisible);
    setAvailableTools(tools);
    return tools;
  }, [token]);

  useEffect(() => {
    const loadModelsAndTools = async () => {
      try {
        const modelsResponse = await modelService.getModels(token);
        if (modelsResponse.ok) {
          const modelsData = await modelsResponse.json();
          const transformedModels = modelService.transformModels(
            withHiddenModels(modelsData),
          );
          setListedModels(transformedModels);
          const preferredDefaultModel =
            transformedModels.find(
              (model) => model.id === modelsData.default_model_id,
            )?.id ?? '';
          setDefaultAgentModelId(preferredDefaultModel);
        }

        await loadTools();
      } catch (error) {
        console.error('Failed to load models or tools:', error);
      }
    };
    loadModelsAndTools();
  }, [token, loadTools]);

  useEffect(() => {
    if (!selectedNode || selectedNode.type !== 'agent') return;
    if (!defaultAgentModelId) return;
    const currentId = selectedNode.data.config?.model_id;
    // A user may have deliberately chosen the run's model during import.
    if (currentId === null || currentId) return;

    const config = selectedNode.data.config || {};
    setAutoFilledModels((prev) => ({
      ...prev,
      [selectedNode.id]: {
        modelId: defaultAgentModelId,
        previous: Object.fromEntries(
          AUTO_FILLED_KEYS.filter((key) => key in config).map((key) => [
            key,
            config[key],
          ]),
        ),
      },
    }));
    handleUpdateNodeData(
      {
        config: {
          ...(selectedNode.data.config || {}),
          model_id: defaultAgentModelId,
          llm_name:
            availableModels.find((model) => model.id === defaultAgentModelId)
              ?.provider || '',
        },
      },
      { snapshot: false },
    );
  }, [
    selectedNode,
    defaultAgentModelId,
    availableModels,
    handleUpdateNodeData,
  ]);

  useEffect(() => {
    if (!selectedNode || selectedNode.type !== 'agent') return;
    const nodeId = selectedNode.id;
    const rawSchema = selectedNode.data.config?.json_schema;

    setAgentJsonSchemaDrafts((prev) => {
      if (prev[nodeId] !== undefined) return prev;
      if (rawSchema === undefined || rawSchema === null) {
        return { ...prev, [nodeId]: '' };
      }

      try {
        return { ...prev, [nodeId]: JSON.stringify(rawSchema, null, 2) };
      } catch {
        return { ...prev, [nodeId]: String(rawSchema) };
      }
    });

    setAgentJsonSchemaErrors((prev) => {
      if (prev[nodeId] !== undefined) return prev;
      return { ...prev, [nodeId]: validateJsonSchemaConfig(rawSchema) };
    });
  }, [selectedNode]);

  useEffect(() => {
    if (!selectedNode || selectedNode.type !== 'code') return;
    const nodeId = selectedNode.id;
    const rawSchema = selectedNode.data.config?.json_schema;

    setAgentJsonSchemaDrafts((prev) => {
      if (prev[nodeId] !== undefined) return prev;
      if (rawSchema === undefined || rawSchema === null) {
        return { ...prev, [nodeId]: '' };
      }
      try {
        return { ...prev, [nodeId]: JSON.stringify(rawSchema, null, 2) };
      } catch {
        return { ...prev, [nodeId]: String(rawSchema) };
      }
    });

    setAgentJsonSchemaErrors((prev) => {
      if (prev[nodeId] !== undefined) return prev;
      return { ...prev, [nodeId]: validateCodeJsonSchema(rawSchema) };
    });
  }, [selectedNode]);

  useEffect(() => {
    // A load superseded by another (a token change, StrictMode's second
    // run) sets nothing.
    let cancelled = false;
    const loadAgentDetails = async () => {
      if (!agentId) return;
      setAgentLoading(true);
      try {
        const response = await userService.getAgent(agentId, token);
        if (!response.ok) throw new Error('Failed to fetch agent');
        const agent = await response.json();
        if (cancelled) return;
        setCurrentAgent({
          ...createEmptyWorkflowAgent(),
          ...agent,
          agent_type: 'workflow',
        });
        if (agent.agent_type !== 'workflow') return;
        setCurrentAgentId(agent.id);
        const loadedStarters = cleanStarters(agent.starters);
        loadedAgentFields.current = {
          name: agent.name ?? '',
          description: agent.description || '',
          starters: loadedStarters,
        };
        setWorkflowName(agent.name);
        setWorkflowDescription(agent.description || '');
        setWorkflowStarters(loadedStarters);
        if (agent.workflow) {
          setWorkflowId(agent.workflow);
        } else {
          // A draft saved before it had a graph: the canvas starts as a new
          // one does, and that is what is saved.
          markSaved(
            JSON.stringify(
              createWorkflowPayload(
                agent.name,
                agent.description || '',
                loadedStarters,
                initialNodes,
                [],
                null,
              ),
            ),
          );
        }
      } catch (error) {
        console.error('Failed to load agent:', error);
        if (!cancelled) setLoadFailed(true);
      } finally {
        if (!cancelled) setAgentLoading(false);
      }
    };
    loadAgentDetails();
    return () => {
      cancelled = true;
    };
  }, [agentId, token, markSaved, initialNodes, loadAttempt]);

  const applyResourceDetails = useCallback(
    (data: {
      resource_sponsors?: ResourceSponsor[];
      resource_states?: ResourceState[];
      sponsor_audience?: SponsorAudience;
    }) =>
      setWorkflowResources({
        sponsors: data.resource_sponsors ?? [],
        states: data.resource_states ?? [],
        audience: data.sponsor_audience,
      }),
    [],
  );

  // Fresh sponsor details and run state after a save or a reconnect,
  // without touching the canvas.
  const refreshResourceDetails = useCallback(
    async (id: string | null) => {
      if (!id) return;
      try {
        const response = await userService.getWorkflow(id, token);
        if (!response.ok) return;
        const responseData = await response.json();
        applyResourceDetails(responseData.data ?? {});
      } catch {
        // The notice keeps what it showed.
      }
    },
    [applyResourceDetails, token],
  );

  useEffect(() => {
    if (resourcesReloadKey > 0) void refreshResourceDetails(workflowId);
    // Only a reconnect asks for this; the workflow id is read when it does.
  }, [resourcesReloadKey, refreshResourceDetails]);

  useEffect(() => {
    let cancelled = false;
    const loadWorkflow = async () => {
      if (!workflowId) return;
      if (justSavedWorkflowId.current === workflowId) {
        justSavedWorkflowId.current = null;
        return;
      }
      try {
        const response = await userService.getWorkflow(workflowId, token);
        if (!response.ok) throw new Error('Failed to fetch workflow');
        const responseData = await response.json();
        if (cancelled) return;
        const {
          workflow,
          nodes: apiNodes,
          edges: apiEdges,
          ref_details: refDetails,
        } = responseData.data;
        applyResourceDetails(responseData.data);
        setOwnerModels(
          responseData.data.owner_models
            ? modelService.transformModels(responseData.data.owner_models)
            : null,
        );
        setNodeRefNames({
          tools: (refDetails?.tools ?? []).map(
            (tool: { id: string; name?: string; display_name?: string }) => ({
              id: tool.id,
              label: getToolDisplayName(tool),
              name: tool.name,
            }),
          ),
          sources: (refDetails?.sources ?? []).map(
            (source: { id: string; name: string | null }) => ({
              id: source.id,
              label: source.name || '',
            }),
          ),
          folders: Array.isArray(refDetails?.folders) ? refDetails.folders : [],
          prompts: (refDetails?.prompts ?? []).map(
            (prompt: { id: string; name: string | null }) => ({
              id: prompt.id,
              label: prompt.name || '',
            }),
          ),
        });
        // The agent's own fields when there is one (an older agent's may
        // differ from its workflow's), else the workflow's.
        const nextWorkflowName =
          loadedAgentFields.current?.name ?? workflow.name;
        const nextWorkflowDescription =
          loadedAgentFields.current?.description ?? workflow.description ?? '';
        const nextWorkflowStarters = loadedAgentFields.current?.starters ?? [];
        const nextRetryDefaults =
          normalizeRetryConfig(workflow.retry_defaults) ?? null;
        const mappedNodes = parentsFirst<Node>(
          apiNodes.map((n: WorkflowNode) => {
            const { data: savedData, canvas } = readContainerData(n.data);
            const nodeData: Record<string, unknown> = {
              title: n.title,
              label: n.title,
            };
            if (n.type === 'agent' && n.data) {
              // The engine unwraps exactly one config. Edit its settings
              // flat without promoting a deeper wrapper or loop metadata.
              const nested = asRecord(savedData.config);
              const config = nested
                ? readContainerData(nested).data
                : savedData;
              delete config.config;
              config.retry = normalizeRetryConfig(config.retry);
              nodeData.config = config;
            } else if (n.type === 'loop' && n.data) {
              nodeData.config = savedData;
            } else if (n.type === 'condition' && n.data) {
              nodeData.config = {
                ...savedData,
                cases: normalizeConditionCases(
                  (savedData.cases as ConditionCase[]) || [],
                ),
              };
            } else if (n.type === 'state' && n.data) {
              nodeData.config = savedData;
            } else if (n.type === 'ask_person') {
              nodeData.config = normalizeAskPersonConfig(
                savedData,
                askPersonalRef.current,
              );
            } else if (n.type === 'code') {
              nodeData.config = normalizeCodeConfig(savedData);
            } else if (n.data) {
              Object.assign(nodeData, savedData);
            }
            return {
              id: n.id,
              type: n.type,
              position: n.position,
              data: nodeData,
              ...canvas,
            };
          }),
        );
        const mappedEdges = apiEdges.map(
          (e: {
            id: string;
            source: string;
            target: string;
            sourceHandle?: string;
            targetHandle?: string;
          }) => ({
            id: e.id,
            source: e.source,
            target: e.target,
            sourceHandle: e.sourceHandle,
            targetHandle: e.targetHandle,
          }),
        );
        setWorkflowName(nextWorkflowName);
        setWorkflowDescription(nextWorkflowDescription);
        setWorkflowStarters(nextWorkflowStarters);
        setRetryDefaults(nextRetryDefaults);
        setAgentJsonSchemaDrafts({});
        setAgentJsonSchemaErrors({});
        setNodes(mappedNodes);
        setEdges(mappedEdges);
        setAutoFilledModels({});
        clearHistory();
        markSaved(
          JSON.stringify(
            createWorkflowPayload(
              nextWorkflowName,
              nextWorkflowDescription,
              nextWorkflowStarters,
              mappedNodes,
              mappedEdges,
              nextRetryDefaults,
              askPersonalRef.current,
            ),
          ),
        );
        setTimeout(() => {
          reactFlowInstance.fitView({
            padding: 0.2,
            maxZoom: 0.8,
            duration: 300,
          });
        }, 100);
      } catch (error) {
        console.error('Failed to load workflow:', error);
        if (!cancelled) setLoadFailed(true);
      }
    };
    loadWorkflow();
    return () => {
      cancelled = true;
    };
  }, [
    workflowId,
    reactFlowInstance,
    token,
    clearHistory,
    applyResourceDetails,
    markSaved,
    loadAttempt,
  ]);

  const validateGraph = useCallback((): string[] => {
    const errors: string[] = [];

    if (!workflowName.trim()) {
      errors.push(t('agents.workflow.validation.nameRequired'));
    }

    const startNodes = nodes.filter((n) => n.type === 'start');
    if (startNodes.length !== 1) {
      errors.push(t('agents.workflow.validation.oneStart'));
    }

    const endNodes = nodes.filter((n) => n.type === 'end');
    const reachesEnd = new Set(endNodes.map((n) => n.id));
    if (endNodes.length === 0) {
      errors.push(t('agents.workflow.validation.needEnd'));
    }

    const agentNodes = nodes.filter((n) => n.type === 'agent');
    if (agentNodes.length === 0) {
      errors.push(t('agents.workflow.validation.needAgent'));
    }

    agentNodes.forEach((node) => {
      const config = node.data?.config;
      if (config?.model_id !== null && !config?.llm_name && !config?.model_id) {
        errors.push(
          t('agents.workflow.validation.agentModel', {
            ...NO_ESCAPE,
            name: node.data?.title || node.id,
          }),
        );
      }

      // Like its model, a step needs a prompt to publish: its own text or a
      // saved one. A step that omits the key runs the server's default; a
      // null text (the API keeps one) runs nothing.
      const ownText: unknown = config?.system_prompt;
      if (
        !config?.prompt_id &&
        ownText !== undefined &&
        !(typeof ownText === 'string' && ownText.trim())
      ) {
        errors.push(
          t('agents.workflow.validation.agentPrompt', {
            ...NO_ESCAPE,
            name: node.data?.title || node.id,
          }),
        );
      }

      const hasSchema =
        config?.json_schema !== undefined && config?.json_schema !== null;
      if (hasSchema && config?.model_id) {
        const selectedModel = availableModels.find(
          (model) => model.id === config.model_id,
        );
        if (selectedModel && !selectedModel.supports_structured_output) {
          errors.push(
            t('agents.workflow.validation.agentStructuredOutput', {
              ...NO_ESCAPE,
              name: node.data?.title || node.id,
            }),
          );
        }
      }

      const schemaValidationError = validateJsonSchemaConfig(
        config?.json_schema,
      );
      const draftSchemaError = agentJsonSchemaErrors[node.id];
      const effectiveSchemaError =
        draftSchemaError !== undefined
          ? draftSchemaError
          : schemaValidationError;
      if (effectiveSchemaError) {
        errors.push(
          t('agents.workflow.validation.agentSchema', {
            ...NO_ESCAPE,
            name: node.data?.title || node.id,
            error: schemaErrorText(t, effectiveSchemaError),
          }),
        );
      }
    });

    if (startNodes.length === 1) {
      const startId = startNodes[0].id;
      const hasOutgoing = edges.some((e) => e.source === startId);
      if (!hasOutgoing) {
        errors.push(t('agents.workflow.validation.startConnected'));
      }
    }

    endNodes.forEach((endNode) => {
      const hasIncoming = edges.some((e) => e.target === endNode.id);
      if (!hasIncoming) {
        errors.push(
          t('agents.workflow.validation.endIncoming', {
            ...NO_ESCAPE,
            name: endNode.id,
          }),
        );
      }
    });

    const nodeIds = new Set(nodes.map((n) => n.id));
    const incoming = new Map<string, string[]>();
    edges.forEach((edge) => {
      if (!nodeIds.has(edge.source)) {
        errors.push(t('agents.workflow.validation.edgeSource'));
      }
      if (!nodeIds.has(edge.target)) {
        errors.push(t('agents.workflow.validation.edgeTarget'));
      }
      if (nodeIds.has(edge.source) && nodeIds.has(edge.target)) {
        const sources = incoming.get(edge.target) ?? [];
        sources.push(edge.source);
        incoming.set(edge.target, sources);
      }
    });
    // One reverse walk checks all exits, even on paths too deep for recursion.
    const pending = [...reachesEnd];
    while (pending.length) {
      for (const source of incoming.get(pending.pop()!) ?? []) {
        if (!reachesEnd.has(source)) {
          reachesEnd.add(source);
          pending.push(source);
        }
      }
    }

    const conditionNodes = nodes.filter((n) => n.type === 'condition');
    conditionNodes.forEach((node) => {
      const conditionTitle = node.data?.title || node.id;
      const conditionMode = node.data?.config?.mode || 'simple';
      const isAi = conditionMode === 'ai';
      const cases = (node.data?.config?.cases || []) as ConditionCase[];
      // A rule case is set by its expression; an AI decision's branch by its name.
      const caseFilled = (c: ConditionCase) =>
        Boolean(((isAi ? c.name : c.expression) || '').trim());
      if (!cases.length || !cases.some(caseFilled)) {
        errors.push(
          t(
            isAi
              ? 'agents.workflow.validation.aiNeedsBranch'
              : 'agents.workflow.validation.conditionNeedsCase',
            { ...NO_ESCAPE, name: conditionTitle },
          ),
        );
      }
      if (isAi) {
        errors.push(
          ...aiDecisionErrors(
            t,
            conditionTitle,
            cases,
            node.data?.config?.min_confidence,
            node.data?.config?.fit_threshold,
          ),
        );
      }

      const caseHandles = new Set<string>();
      const duplicateCaseHandles = new Set<string>();
      cases.forEach((conditionCase: ConditionCase) => {
        const handle = (conditionCase.sourceHandle || '').trim();
        if (!handle) {
          errors.push(
            t('agents.workflow.validation.conditionCaseNoHandle', {
              ...NO_ESCAPE,
              name: conditionTitle,
            }),
          );
          return;
        }
        if (caseHandles.has(handle)) {
          duplicateCaseHandles.add(handle);
        }
        caseHandles.add(handle);
      });
      duplicateCaseHandles.forEach((handle) => {
        errors.push(
          t('agents.workflow.validation.conditionDuplicateHandle', {
            ...NO_ESCAPE,
            name: conditionTitle,
            handle,
          }),
        );
      });

      const outgoing = edges.filter((e) => e.source === node.id);
      if (outgoing.length < 2) {
        errors.push(
          t('agents.workflow.validation.conditionTwoOutgoing', {
            ...NO_ESCAPE,
            name: conditionTitle,
          }),
        );
      }

      const outgoingByHandle = new Map<string, Edge[]>();
      outgoing.forEach((edge) => {
        const handle = (edge.sourceHandle || '').trim();
        const handleEdges = outgoingByHandle.get(handle);
        if (handleEdges) {
          handleEdges.push(edge);
          return;
        }
        outgoingByHandle.set(handle, [edge]);
      });

      for (const [handle, handleEdges] of outgoingByHandle.entries()) {
        if (!handle) {
          errors.push(
            t('agents.workflow.validation.conditionEdgeNoHandle', {
              ...NO_ESCAPE,
              name: conditionTitle,
            }),
          );
          continue;
        }
        if (handle !== 'else' && !caseHandles.has(handle)) {
          errors.push(
            t('agents.workflow.validation.conditionUnknownBranch', {
              ...NO_ESCAPE,
              name: conditionTitle,
              handle,
            }),
          );
        }
        if (handleEdges.length > 1) {
          errors.push(
            t('agents.workflow.validation.conditionMultipleEdges', {
              ...NO_ESCAPE,
              name: conditionTitle,
              handle,
            }),
          );
        }
      }

      if (!outgoingByHandle.has('else')) {
        errors.push(
          t('agents.workflow.validation.conditionNeedsElse', {
            ...NO_ESCAPE,
            name: conditionTitle,
          }),
        );
      }

      cases.forEach((conditionCase: ConditionCase) => {
        const handle = (conditionCase.sourceHandle || '').trim();
        if (!handle) return;

        const hasExpression = caseFilled(conditionCase);
        const hasOutgoing = Boolean(outgoingByHandle.get(handle)?.length);
        if (hasExpression && !hasOutgoing) {
          errors.push(
            t(
              isAi
                ? 'agents.workflow.validation.aiBranchNoConnection'
                : 'agents.workflow.validation.caseNoConnection',
              { ...NO_ESCAPE, name: conditionTitle, handle },
            ),
          );
        }
        if (!hasExpression && hasOutgoing) {
          errors.push(
            t(
              isAi
                ? 'agents.workflow.validation.aiBranchNoName'
                : 'agents.workflow.validation.caseNoExpression',
              { ...NO_ESCAPE, name: conditionTitle, handle },
            ),
          );
        }
        if (conditionMode === 'simple' && hasExpression) {
          const parsedCondition = parseSimpleCel(
            conditionCase.expression || '',
          );
          if (!parsedCondition.variable.trim()) {
            errors.push(
              t('agents.workflow.validation.caseNoVariable', {
                ...NO_ESCAPE,
                name: conditionTitle,
                handle,
              }),
            );
          }
        }
      });

      outgoing.forEach((edge) => {
        // In a loop body a branch ends the item where it stops.
        if (node.parentNode) return;
        if (!reachesEnd.has(edge.target)) {
          const handle = edge.sourceHandle || 'branch';
          errors.push(
            t('agents.workflow.validation.branchReachEnd', {
              ...NO_ESCAPE,
              name: conditionTitle,
              handle,
            }),
          );
        }
      });
    });

    const codeNodes = nodes.filter((n) => n.type === 'code');
    codeNodes.forEach((node) => {
      const codeTitle = node.data?.title || node.id;
      const config = node.data?.config;
      if (!(config?.code || '').trim()) {
        errors.push(
          t('agents.workflow.validation.codeRequired', {
            ...NO_ESCAPE,
            name: codeTitle,
          }),
        );
      }

      const schemaValidationError = validateCodeJsonSchema(config?.json_schema);
      const draftSchemaError = agentJsonSchemaErrors[node.id];
      const effectiveSchemaError =
        draftSchemaError !== undefined
          ? draftSchemaError
          : schemaValidationError;
      if (effectiveSchemaError) {
        errors.push(
          t('agents.workflow.validation.codeSchema', {
            ...NO_ESCAPE,
            name: codeTitle,
            error: schemaErrorText(t, effectiveSchemaError),
          }),
        );
      }
    });

    nodes
      .filter((n) => n.type === 'ask_person')
      .forEach((node) => {
        const name = node.data?.title || node.id;
        askPersonProblems(node, edges, askPersonal).forEach(({ key, values }) =>
          errors.push(t(key, { ...NO_ESCAPE, ...values, name })),
        );
        // Each way out, No answer included, must lead to an End.
        const answers = normalizeAskPersonConfig(node.data?.config).answers;
        edges
          .filter((edge) => edge.source === node.id)
          .forEach((edge) => {
            if (reachesEnd.has(edge.target)) return;
            const answer =
              edge.sourceHandle === NO_ANSWER_HANDLE
                ? t('agents.workflow.askPerson.noAnswer')
                : answers.find((a) => a.sourceHandle === edge.sourceHandle)
                    ?.label || edge.sourceHandle;
            errors.push(
              t('agents.workflow.validation.askPerson.reachEnd', {
                ...NO_ESCAPE,
                name,
                answer,
              }),
            );
          });
      });

    if (!isValidRetryConfig(retryDefaults)) {
      errors.push(t('agents.workflow.validation.retryDefaults'));
    }
    nodes
      .filter(
        (n) =>
          n.type === 'agent' || n.type === 'code' || n.type === 'condition',
      )
      .forEach((node) => {
        if (!isValidRetryConfig(node.data?.config?.retry)) {
          errors.push(
            t('agents.workflow.validation.nodeRetry', {
              ...NO_ESCAPE,
              name: node.data?.title || node.id,
            }),
          );
        }
      });

    nodes
      .filter((n) => n.type === 'loop')
      .forEach((loop) => {
        loopProblems(loop, nodes, edges).forEach((key) =>
          errors.push(
            t(key, { ...NO_ESCAPE, name: loop.data?.title || loop.id }),
          ),
        );
      });

    return errors;
  }, [
    workflowName,
    nodes,
    edges,
    agentJsonSchemaErrors,
    availableModels,
    retryDefaults,
    askPersonal,
    t,
  ]);

  const canManageAgent = Boolean(currentAgentId || currentAgent.id);
  // A saved, published workflow: Save edits it. A new or draft one: Save
  // draft keeps it a draft and Publish publishes it.
  const isPublished = canManageAgent && currentAgent.status !== 'draft';

  const validateWorkflow = useCallback(
    (action: 'preview' | 'publish') => {
      // Resolve each ID to exactly one node or connection before checking paths.
      if (
        new Set(nodes.map((n) => n.id)).size !== nodes.length ||
        new Set(edges.map((e) => e.id)).size !== edges.length
      ) {
        return [t('agents.workflow.validation.duplicateIds')];
      }
      const path = overlongPath(nodes, edges, limits.visits, action);
      const errors = validateGraph();
      // One published before the limit was checked keeps its path until an
      // edit changes it; the server decides.
      const keepsPath =
        action === 'publish' &&
        isPublished &&
        samePathInputs(savedPayload, buildWorkflowPayload());
      if (path && !keepsPath)
        errors.unshift(pathLimitMessage(t, path, limits.visits));
      return errors;
    },
    [
      nodes,
      edges,
      limits.visits,
      validateGraph,
      isPublished,
      savedPayload,
      buildWorkflowPayload,
      t,
    ],
  );

  const effectiveAgentId = currentAgentId || currentAgent.id || '';
  const currentAgentImage = currentAgent.image || '';

  // The agent's config as the server has it now, read just before a save
  // that replaces it; throws when it can't be read.
  const readSavedConfig = useCallback(
    async (id: string) => {
      const response = await userService.getAgent(id, token);
      if (!response.ok)
        throw new Error(t('agents.workflow.builder.updateAgentFailed'));
      const agent = (await response.json()) as Agent;
      return agent.config;
    },
    [token, t],
  );
  // What an Access details allowlist change saves onto: the server's copy,
  // since the builder's may lack what the server added (a new agent's
  // default guardrails) and the config replaces the stored one whole.
  const getSavedConfig = useCallback(
    () => readSavedConfig(effectiveAgentId),
    [readSavedConfig, effectiveAgentId],
  );

  // One save at a time: a second one beside it would race it to the server.
  const persistingRef = useRef(false);
  /**
   * Save the workflow agent and its graph in one request: as a draft (an
   * unfinished graph saves; only its shape is checked) or published (the
   * whole graph must run). A first save creates the agent and its workflow.
   */
  const persistWorkflow = useCallback(
    async (status: 'draft' | 'published'): Promise<WorkflowSaveOutcome> => {
      if (persistingRef.current || !canSave) return 'cancelled';
      setPublishErrors([]);
      setSavedPathWarning(null);
      // Publishing a new or draft workflow, or saving one.
      setErrorContext(
        status === 'published' &&
          !(effectiveAgentId && currentAgent.status !== 'draft')
          ? 'publish'
          : 'save',
      );

      const validationErrors =
        status === 'published'
          ? validateWorkflow('publish')
          : [
              ...(workflowName.trim()
                ? []
                : [t('agents.workflow.validation.nameRequired')]),
              // A draft saves an unfinished graph, but not a schema edit it
              // would drop.
              ...pendingSchemaNodes.map((node) =>
                t(
                  node.type === 'code'
                    ? 'agents.workflow.validation.codeSchema'
                    : 'agents.workflow.validation.agentSchema',
                  {
                    ...NO_ESCAPE,
                    name: node.data?.title || node.id,
                    error: schemaErrorText(
                      t,
                      agentJsonSchemaErrors[node.id] ?? 'must be valid JSON',
                    ),
                  },
                ),
              ),
            ];
      if (validationErrors.length > 0) {
        setPublishErrors(validationErrors);
        return 'failed';
      }

      persistingRef.current = true;
      setSavingStatus(status);
      setIsPublishing(true);
      try {
        const workflowPayload = buildWorkflowPayload();
        const creating = !effectiveAgentId;
        const formData = new FormData();
        formData.append('name', workflowName);
        // As typed; a workflow agent's description may be blank.
        formData.append('description', workflowDescription);
        // Always sent, so clearing them saves too.
        formData.append('starters', JSON.stringify(workflowPayload.starters));
        formData.append('status', status);
        formData.append(
          'allow_system_prompt_override',
          currentAgent.allow_system_prompt_override ? 'True' : 'False',
        );
        formData.append(
          'workflow_graph',
          JSON.stringify({
            nodes: workflowPayload.nodes,
            edges: workflowPayload.edges,
            retry_defaults: workflowPayload.retry_defaults,
          }),
        );
        if (imageFile) formData.append('image', imageFile);
        if (creating) {
          formData.append('agent_type', 'workflow');
          if (folderId) formData.append('folder_id', folderId);
        } else if (currentAgent.updated_at) {
          // A team editor's save is refused when someone saved in between.
          formData.append('expected_updated_at', currentAgent.updated_at);
        }
        // Only what Workflow details changed. The config replaces the stored
        // one whole, so on an update the rest comes from the server's copy as
        // it is now, not as the builder loaded it: a guardrails or allowlist
        // change saved meanwhile elsewhere stays. No fresh copy, no save.
        const savedConfig = !pendingConfig
          ? null
          : creating
            ? { ...(currentAgent.config ?? {}), ...pendingConfig }
            : {
                ...((await readSavedConfig(effectiveAgentId)) ?? {}),
                ...pendingConfig,
              };
        if (savedConfig) formData.append('config', JSON.stringify(savedConfig));

        // A node tool or source the owner can't use would run with the
        // caller's access: ask first, then save again with their answer.
        const result = await sponsoredSave.save(
          (confirm) => {
            if (confirm.length > 0)
              formData.set('confirm_sponsor', JSON.stringify(confirm));
            else formData.delete('confirm_sponsor');
            return creating
              ? userService.createAgent(formData, token)
              : userService.updateAgent(effectiveAgentId, formData, token);
          },
          creating
            ? t('agents.workflow.builder.createAgentFailed')
            : t('agents.workflow.builder.updateAgentFailed'),
        );
        if (result.status === 'cancelled') return 'cancelled';
        if (result.status === 'failed') {
          // A graph the server can't run lists each problem; a refused
          // custom model is one line, already in the reader's words.
          const listed = (result.body as { errors?: unknown } | null)?.errors;
          setPublishErrors(
            Array.isArray(listed) &&
              listed.length > 0 &&
              !isCustomModelSaveRefusal(result.body)
              ? listed.map(String)
              : [result.message],
          );
          return 'failed';
        }

        const data = await result.response.json().catch(() => ({}));
        const agentId: string = data?.id || effectiveAgentId;
        const savedWorkflowId: string | null =
          data?.workflow_id || workflowId || null;
        setCurrentAgentId(agentId);
        setCurrentAgent((prev) => ({
          ...(creating ? createEmptyWorkflowAgent() : prev),
          id: agentId,
          name: workflowName,
          description: workflowDescription,
          starters: workflowPayload.starters,
          image: data?.image || prev.image || '',
          key: data?.key ?? prev.key,
          // The stamp the next save sends.
          updated_at: data?.updated_at ?? prev.updated_at,
          agent_type: 'workflow',
          status,
          workflow: savedWorkflowId || undefined,
          allow_system_prompt_override:
            currentAgent.allow_system_prompt_override,
          ...(savedConfig ? { config: savedConfig } : {}),
        }));
        loadedAgentFields.current = {
          name: workflowName,
          description: workflowDescription,
          starters: workflowPayload.starters,
        };
        if (savedWorkflowId && savedWorkflowId !== workflowId) {
          // The canvas holds what was saved: no reading it back.
          justSavedWorkflowId.current = savedWorkflowId;
          setWorkflowId(savedWorkflowId);
          // The save's own refresh ran before the workflow had an id here:
          // read its sponsors and run states now.
          void refreshResourceDetails(savedWorkflowId);
        }
        setPendingConfig(null);
        setImageFile(null);
        // What was sent is saved, a draft too: the leave guard starts over.
        markSaved(JSON.stringify(workflowPayload));
        setAutoFilledModels({});
        if (Array.isArray(data?.warnings) && data.warnings.length > 0) {
          const path = overlongPath(nodes, edges, limits.visits);
          setSavedPathWarning(
            path
              ? pathLimitMessage(t, path, limits.visits)
              : String(data.warnings[0]),
          );
        }
        return 'saved';
      } catch (error) {
        console.error('Failed to save workflow:', error);
        setPublishErrors([
          error instanceof Error
            ? error.message
            : t('agents.workflow.builder.saveFailed'),
        ]);
        return 'failed';
      } finally {
        persistingRef.current = false;
        setIsPublishing(false);
      }
    },
    [
      validateWorkflow,
      nodes,
      edges,
      limits.visits,
      pendingSchemaNodes,
      agentJsonSchemaErrors,
      buildWorkflowPayload,
      workflowId,
      token,
      effectiveAgentId,
      workflowName,
      workflowDescription,
      imageFile,
      currentAgent.allow_system_prompt_override,
      currentAgent.config,
      currentAgent.status,
      currentAgent.updated_at,
      readSavedConfig,
      pendingConfig,
      folderId,
      t,
      sponsoredSave.save,
      refreshResourceDetails,
      markSaved,
      canSave,
    ],
  );

  // Each opening of the details sheet: a save started from an earlier one
  // never closes or marks a later one.
  const detailsSessionRef = useRef(0);
  const openDetails = useCallback(() => {
    detailsSessionRef.current += 1;
    setDetailsSaveFailed(false);
    setShowDetails(true);
  }, []);
  // Cancel, the X, Escape and the scrim do nothing while its save is out.
  const handleDetailsOpenChange = useCallback(
    (open: boolean) => {
      if (open) {
        openDetails();
        return;
      }
      if (detailsSaving) return;
      detailsSessionRef.current += 1;
      setShowDetails(false);
    },
    [detailsSaving, openDetails],
  );

  // Save from the details sheet: put its values into the builder, then save
  // once they are in state (the effect below), so the request carries them.
  const handleDetailsSave = useCallback(
    (values: WorkflowDetailsSave) => {
      // A save is already out: this one would race it. Nothing saves before
      // the workflow has loaded.
      if (persistingRef.current || detailsSaving || !canSave) return;
      setWorkflowName(values.name);
      setWorkflowDescription(values.description);
      // Values without starters leave them as they are.
      if (values.starters !== undefined)
        setWorkflowStarters(cleanStarters(values.starters));
      setRetryDefaults(values.retryDefaults ?? null);
      setCurrentAgent((prev) => ({
        ...prev,
        allow_system_prompt_override: values.allowPromptOverride,
      }));
      if (values.imageFile) setImageFile(values.imageFile);
      // Only changed keys go in, and unchanged ones send no config at all,
      // so a stale copy never overwrites a save made meanwhile from the
      // Insights page.
      const changed: AgentConfig = {};
      if (
        values.analytics &&
        JSON.stringify(analyticsOf(values.analytics)) !==
          JSON.stringify(analyticsOf(currentAgent.config?.analytics))
      )
        changed.analytics = values.analytics;
      if (
        values.contextWindowLimit !== undefined &&
        values.contextWindowLimit !==
          (currentAgent.config?.context_window_limit ?? null)
      )
        changed.context_window_limit = values.contextWindowLimit;
      if (
        values.historyTokenLimit !== undefined &&
        values.historyTokenLimit !==
          (currentAgent.config?.history_token_limit ?? null)
      )
        changed.history_token_limit = values.historyTokenLimit;
      setPendingConfig(Object.keys(changed).length > 0 ? changed : null);
      setDetailsSaveRequested(true);
    },
    [
      currentAgent.config?.analytics,
      currentAgent.config?.context_window_limit,
      currentAgent.config?.history_token_limit,
      detailsSaving,
      canSave,
    ],
  );

  useEffect(() => {
    if (!detailsSaveRequested) return;
    setDetailsSaveRequested(false);
    setDetailsSaving(true);
    setDetailsSaveFailed(false);
    const session = detailsSessionRef.current;
    // Details save the workflow as it is: a draft stays a draft (a new one
    // becomes one), a published one stays published.
    void persistWorkflow(isPublished ? 'published' : 'draft').then(
      (outcome) => {
        setDetailsSaving(false);
        if (session !== detailsSessionRef.current) return;
        if (outcome === 'saved') setShowDetails(false);
        // Declining the sponsor confirmation leaves the sheet open, no error.
        else if (outcome === 'failed') setDetailsSaveFailed(true);
      },
    );
  }, [detailsSaveRequested, persistWorkflow, isPublished]);

  // Save on a published workflow is an edit and needs a change; Publish on a
  // new or draft one doesn't. A new workflow has no access fields: it is the
  // workspace's, which in a team its outside policy says who publishes.
  // Without the right the button isn't rendered, and Save draft is the main
  // button instead.
  const canSubmit = isPublished
    ? can(currentAgent, 'edit')
    : canPublish(currentAgent, workspaceRole, outsidePolicy);
  const isPrimaryActionDisabled =
    isPublishing || !canSave || (isPublished && !hasUnsavedWork);
  const primaryActionLabel = isPublished
    ? t('agents.form.buttons.save')
    : t('agents.form.buttons.publish');
  // Save draft, like the agent builder's, until the workflow is published.
  const canSaveDraft = !isPublished && can(currentAgent, 'edit');

  const handlePrimaryAction = useCallback(() => {
    if (isPrimaryActionDisabled) return;
    void persistWorkflow('published');
  }, [isPrimaryActionDisabled, persistWorkflow]);
  const handleSaveDraft = useCallback(() => {
    if (isPublishing || !canSave) return;
    void persistWorkflow('draft');
  }, [isPublishing, canSave, persistWorkflow]);

  // The deleted tools and sources, which the canvas cards don't count.
  const deletedResources = useMemo(
    () => deletedNodeResources(workflowResources.states),
    [workflowResources.states],
  );

  // Stopped node resources still on the canvas.
  const stoppedResources = useMemo(
    () =>
      stoppedNodeResources(workflowResources.states, nodeResourceIds(nodes)),
    [workflowResources.states, nodes],
  );

  const resolveResourceName = useCallback(
    (item: NamedResource): string => {
      if (item.name) return item.name;
      const known = (
        item.type === 'tool'
          ? nodeRefNames.tools
          : item.type === 'prompt'
            ? nodeRefNames.prompts
            : nodeRefNames.sources
      ).find((entry) => entry.id.toLowerCase() === item.id)?.label;
      return known || unnamedResourceLabel(t, item);
    },
    [nodeRefNames, t],
  );

  /** Take a stopped tool or source off every agent node; saving stores it. */
  const removeResource = useCallback(
    (item: ResourceState) => {
      takeSnapshot();
      setNodes((prev) => withoutNodeResource(prev, item));
      // The open node panel edits from the selected node: without this its
      // picker keeps the tool, and its next edit puts it back.
      setSelectedNode((prev) =>
        prev ? withoutNodeResource([prev], item)[0] : prev,
      );
      sponsoredSave.undoTakeover(item.key);
    },
    [takeSnapshot, sponsoredSave.undoTakeover],
  );

  /**
   * Ask before a stopped node resource runs with the caller's access,
   * naming who reaches it through the workflow; on yes the next save
   * confirms it.
   */
  const takeOverResource = useCallback(
    (item: ResourceState) =>
      sponsoredSave.takeOver(
        item,
        resolveResourceName(item),
        workflowResources.audience,
      ),
    [resolveResourceName, sponsoredSave.takeOver, workflowResources.audience],
  );

  /** Sign a stopped node tool's connection in again, in place where possible. */
  const reconnectResource = useCallback(
    (item: ResourceState) => {
      const connection = item.connection;
      if (!connection?.id || !connection.connector_key) return;
      const isMcp =
        availableTools.find((tool) => tool.id === item.id)?.name === 'mcp_tool';
      signInAgain.reconnect(
        { id: connection.id, connector_key: connection.connector_key },
        isMcp ? item.id : undefined,
      );
    },
    [availableTools, signInAgain],
  );

  // "Added by …" for a step's prompt that runs with an editor's access.
  const promptAddedBy = useCallback(
    (promptId: string) =>
      sponsorAddedBy(
        t,
        workflowResources.sponsors,
        readerId,
        'prompt',
        promptId,
      ),
    [t, workflowResources.sponsors, readerId],
  );

  const resourceNoticeAgent = useMemo<Agent>(
    () => ({ ...currentAgent, resource_sponsors: workflowResources.sponsors }),
    [currentAgent, workflowResources.sponsors],
  );
  // Only stopped items float; who added what is in the node pickers.
  const showResourceNotice = canManageAgent && stoppedResources.length > 0;

  const agentForDetails = useMemo<Agent>(
    () => ({
      ...createEmptyWorkflowAgent(),
      ...currentAgent,
      id: effectiveAgentId,
      name: workflowName,
      description:
        workflowDescription ||
        t('agents.workflow.builder.defaultDescription', {
          ...NO_ESCAPE,
          name: workflowName,
        }),
      image: currentAgentImage,
      agent_type: 'workflow',
      status: currentAgent.status || 'published',
      workflow: workflowId || currentAgent.workflow,
    }),
    [
      currentAgent,
      effectiveAgentId,
      workflowName,
      workflowDescription,
      currentAgentImage,
      workflowId,
      t,
    ],
  );

  const selectedAgentJsonSchemaText = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'agent') return '';

    const draft = agentJsonSchemaDrafts[selectedNode.id];
    if (draft !== undefined) return draft;

    const schema = selectedNode.data.config?.json_schema;
    if (schema === undefined || schema === null) return '';

    try {
      return JSON.stringify(schema, null, 2);
    } catch {
      return String(schema);
    }
  }, [selectedNode, agentJsonSchemaDrafts]);

  const selectedAgentJsonSchemaError = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'agent') return null;

    const cachedError = agentJsonSchemaErrors[selectedNode.id];
    if (cachedError !== undefined) return cachedError;

    return validateJsonSchemaConfig(selectedNode.data.config?.json_schema);
  }, [selectedNode, agentJsonSchemaErrors]);

  // The largest window among the agent nodes' models, for the note on a limit
  // past it; a node without one runs on the default.
  const workflowModelWindow = useMemo(() => {
    const ids = nodes
      .filter((node) => node.type === 'agent')
      .map((node) => node.data.config?.model_id || defaultAgentModelId);
    return largestModelWindow(
      availableModels,
      ids.length > 0 ? ids : [defaultAgentModelId],
    );
  }, [nodes, availableModels, defaultAgentModelId]);

  const selectedAgentModelSupportsStructuredOutput = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'agent') return true;
    const modelId = selectedNode.data.config?.model_id;
    if (!modelId) return true;

    const selectedModel = availableModels.find((model) => model.id === modelId);
    if (!selectedModel) return true;

    return selectedModel.supports_structured_output;
  }, [selectedNode, availableModels]);

  const selectedAgentDocumentOptions = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'agent') return [];
    return toDocumentVariableOptions(
      extractUpstreamVariables(nodes, edges, selectedNode.id),
    );
  }, [selectedNode, nodes, edges]);

  const selectedCodeDocumentOptions = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'code') return [];
    return toDocumentVariableOptions(
      extractUpstreamVariables(nodes, edges, selectedNode.id),
    );
  }, [selectedNode, nodes, edges]);

  const selectedCodeJsonSchemaText = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'code') return '';

    const draft = agentJsonSchemaDrafts[selectedNode.id];
    if (draft !== undefined) return draft;

    const schema = selectedNode.data.config?.json_schema;
    if (schema === undefined || schema === null) return '';

    try {
      return JSON.stringify(schema, null, 2);
    } catch {
      return String(schema);
    }
  }, [selectedNode, agentJsonSchemaDrafts]);

  const selectedCodeJsonSchemaError = useMemo(() => {
    if (!selectedNode || selectedNode.type !== 'code') return null;

    const cachedError = agentJsonSchemaErrors[selectedNode.id];
    if (cachedError !== undefined) return cachedError;

    return validateCodeJsonSchema(selectedNode.data.config?.json_schema);
  }, [selectedNode, agentJsonSchemaErrors]);

  return (
    <>
      <MobileBlocker
        agent={canManageAgent ? currentAgent : null}
        loading={agentLoading}
        onDeleted={navigateBackToAgents}
        onKeyRegenerated={handleKeyRegenerated}
        onConfigChange={handleConfigChange}
        getSavedConfig={getSavedConfig}
      />
      <div className="bg-background fixed inset-0 z-50 hidden h-dvh w-full flex-col lg:flex">
        <div className="border-border bg-background flex items-center justify-between gap-4 border-b px-6 py-4">
          <AgentPageHeader
            agentId={canManageAgent ? effectiveAgentId : undefined}
            agentName={workflowName || t('agents.workflow.builder.newWorkflow')}
            agentImage={currentAgentImage}
            access={canManageAgent ? currentAgent : undefined}
            onNameClick={openDetails}
            onNavigate={leaveGuard.onNavigate()}
            status={
              isPublished ? (
                <StatusTag
                  level="success"
                  label={t('agents.form.status.published')}
                />
              ) : (
                <StatusTag level="neutral" label={t('agents.card.draft')} />
              )
            }
            bar={{
              status: hasUnsavedWork
                ? t('agents.workflow.builder.unsavedChanges')
                : undefined,
              items: [
                ...(canSaveDraft
                  ? [
                      {
                        ...(canSubmit
                          ? {
                              look: 'secondary' as const,
                              icon: ACTIONS.saveDraft.icon,
                              firstInto: 'menu' as const,
                            }
                          : { look: 'main' as const }),
                        label: t('agents.form.buttons.saveDraft'),
                        onClick: handleSaveDraft,
                        disabled: isPublishing || !canSave,
                        loading:
                          showPrimaryActionSpinner && savingStatus === 'draft',
                      },
                    ]
                  : []),
                {
                  look: 'secondary',
                  icon: ACTIONS.preview.icon,
                  label: t('agents.form.sections.preview'),
                  onClick: () => {
                    const validationErrors = validateWorkflow('preview');
                    if (validationErrors.length > 0) {
                      setErrorContext('preview');
                      setPublishErrors(validationErrors);
                      return;
                    }
                    setShowPreview(true);
                  },
                },
                ...(canSubmit
                  ? [
                      {
                        look: 'main' as const,
                        label: primaryActionLabel,
                        onClick: handlePrimaryAction,
                        disabled: isPrimaryActionDisabled,
                        loading:
                          showPrimaryActionSpinner &&
                          savingStatus === 'published',
                      },
                    ]
                  : []),
              ],
              menu: [
                {
                  label: t('agents.workflow.builder.editDetailsMenu'),
                  icon: ACTIONS.edit.icon,
                  onClick: openDetails,
                },
                ...(canManageAgent && can(currentAgent, 'manage_access_details')
                  ? [
                      {
                        label: t('agents.form.buttons.accessDetails'),
                        icon: Link,
                        onClick: () => setAgentDetails('ACTIVE'),
                      },
                    ]
                  : []),
                ...(canManageAgent && canOpenShare(currentAgent)
                  ? [
                      {
                        label: t('agents.shareWithTeam'),
                        icon: Users,
                        onClick: () => setShareModalOpen(true),
                      },
                    ]
                  : []),
                ...(canManageAgent && can(currentAgent, 'delete')
                  ? [
                      {
                        label: t('agents.form.buttons.delete'),
                        icon: ACTIONS.delete.icon,
                        variant: 'destructive' as const,
                        disabled: isDeletingAgent,
                        onClick: () => setDeleteConfirmation('ACTIVE'),
                      },
                    ]
                  : []),
              ],
            }}
          />
        </div>

        {publishErrors.length > 0 && !showDetails && (
          <div className="pointer-events-none absolute top-20 right-0 left-0 z-20 flex justify-center px-4">
            <div className="bg-card pointer-events-auto w-full max-w-md rounded-xl shadow-md">
              <Alert variant="destructive" onClose={() => setPublishErrors([])}>
                <AlertTitle>
                  {errorContext === 'preview'
                    ? t('agents.workflow.builder.unablePreview')
                    : errorContext === 'save'
                      ? t('agents.workflow.builder.unableSave')
                      : t('agents.workflow.builder.unablePublish')}
                </AlertTitle>
                <AlertDescription>
                  <ul className="mt-2 list-disc space-y-1 pl-5 wrap-break-word">
                    {publishErrors.map((error, index) => (
                      <li key={index}>{error}</li>
                    ))}
                  </ul>
                </AlertDescription>
              </Alert>
            </div>
          </div>
        )}

        {savedPathWarning && publishErrors.length === 0 && !showDetails && (
          <div className="pointer-events-none absolute top-20 right-0 left-0 z-20 flex justify-center px-4">
            <div className="bg-card pointer-events-auto w-full max-w-md rounded-xl shadow-md">
              <Alert
                variant="warning"
                onClose={() => setSavedPathWarning(null)}
              >
                <AlertTitle>{t('agents.workflow.limits.savedOver')}</AlertTitle>
                <AlertDescription>{savedPathWarning}</AlertDescription>
              </Alert>
            </div>
          </div>
        )}

        <div className="relative flex min-h-0 flex-1 overflow-hidden">
          <NodePalette
            ref={paletteRef}
            nodeCount={nodes.length}
            limits={limits}
            disabled={canvasCovered}
            onAdd={handleAddNodeFromPalette}
            onDragStart={handleNodeDragStart}
          />

          {/* Only the canvas and its panel share the resizable width. */}
          <div className="relative flex min-w-0 flex-1">
            <div
              ref={reactFlowWrapper}
              className="bg-muted relative min-w-0 flex-1"
            >
              {showResourceNotice && (
                <FloatingResourceNotice
                  stoppedCount={stoppedResources.length}
                  // The publish errors and the kept path's warning float over
                  // the same corner; they win.
                  hidden={
                    (publishErrors.length > 0 || savedPathWarning !== null) &&
                    !showDetails
                  }
                >
                  {(close) => (
                    <ResourceStatusNotice
                      agent={resourceNoticeAgent}
                      stopped={stoppedResources}
                      resolveName={resolveResourceName}
                      readerId={readerId}
                      takeovers={takeovers}
                      onTakeOver={(item) => void takeOverResource(item)}
                      onUndoTakeover={sponsoredSave.undoTakeover}
                      onRemove={removeResource}
                      onReconnect={reconnectResource}
                      onClose={close}
                    />
                  )}
                </FloatingResourceNotice>
              )}
              {loadFailed ? (
                // Never an editable empty canvas: saving it would replace the
                // graph that didn't load.
                <div className="flex h-full items-center justify-center px-6">
                  <EmptyState
                    tone="destructive"
                    illustration="none"
                    title={t('agents.workflow.builder.loadFailedTitle')}
                    description={t(
                      'agents.workflow.builder.loadFailedDescription',
                    )}
                    onRetry={() => {
                      setLoadFailed(false);
                      setLoadAttempt((attempt) => attempt + 1);
                    }}
                  />
                </div>
              ) : (
                <WorkflowModelsContext.Provider value={modelNames}>
                  <WorkflowPromptNamesContext.Provider value={promptNames}>
                    <WorkflowDeletedResourcesContext.Provider
                      value={deletedResources}
                    >
                      <AskPersonWorkspaceContext.Provider value={askWorkspace}>
                        <ReactFlow
                          nodes={nodes}
                          edges={edges}
                          onNodesChange={onNodesChange}
                          onEdgesChange={onEdgesChange}
                          onConnect={onConnect}
                          onEdgeClick={onEdgeClick}
                          onDrop={onDrop}
                          onDragOver={onDragOver}
                          onNodeClick={handleNodeClick}
                          onPaneClick={handlePaneClick}
                          onNodeDragStart={snapshotBeforeCanvasChange}
                          onSelectionDragStart={snapshotBeforeCanvasChange}
                          nodeTypes={nodeTypes}
                          nodeDragThreshold={1}
                          deleteKeyCode={null}
                          proOptions={{ hideAttribution: true }}
                          fitView
                        >
                          <Background />
                          <CanvasControls
                            onUndo={undo}
                            onRedo={redo}
                            canUndo={canUndo}
                            canRedo={canRedo}
                          />
                        </ReactFlow>
                      </AskPersonWorkspaceContext.Provider>
                    </WorkflowDeletedResourcesContext.Provider>
                  </WorkflowPromptNamesContext.Provider>
                </WorkflowModelsContext.Provider>
              )}
            </div>

            {showNodeConfig && selectedNode && (
              <NodePanel
                node={selectedNode}
                onCoverChange={handleCanvasCover}
                subview={selectedNode.type === 'agent' && nodePromptOpen}
                onClose={() => leaveOpenNode(() => setShowNodeConfig(false))}
                onDuplicate={handleDuplicateNode}
                onDelete={handleDeleteNode}
                onUpdate={handleUpdateNodeData}
                lead={
                  selectedNode.type === 'agent' ? (
                    <StartFromAgent
                      config={selectedNode.data.config || {}}
                      requested={copyFromAgentFor === selectedNode.id}
                      onRequestedChange={(requested) =>
                        setCopyFromAgentFor(requested ? selectedNode.id : null)
                      }
                      availableTools={availableTools}
                      availableModels={modelsOnOffer}
                      holderWorkspace={
                        (currentAgent as { workspace?: ItemWorkspace })
                          .workspace
                      }
                      onCopy={handleCopyFromAgent}
                    />
                  ) : undefined
                }
                menuOptions={
                  selectedNode.type === 'agent' && !nodePromptOpen
                    ? [
                        {
                          label: t('agents.workflow.builder.fromAgent.menu'),
                          icon: Bot,
                          onClick: () => setCopyFromAgentFor(selectedNode.id),
                        },
                      ]
                    : undefined
                }
              >
                {selectedNode.type === 'agent' && (
                  <AgentPanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                    nodes={nodes}
                    edges={edges}
                    availableModels={availableModels}
                    modelsFromOwner={ownerModels !== null}
                    availableTools={availableTools}
                    attachedTools={nodeRefNames.tools}
                    attachedSources={nodeRefNames.sources}
                    attachedFolders={nodeRefNames.folders}
                    documentOptions={selectedAgentDocumentOptions}
                    jsonSchemaText={selectedAgentJsonSchemaText}
                    jsonSchemaError={selectedAgentJsonSchemaError}
                    modelSupportsStructuredOutput={
                      selectedAgentModelSupportsStructuredOutput
                    }
                    onJsonSchemaChange={handleAgentJsonSchemaChange}
                    retryDefaults={retryDefaults}
                    onReloadTools={loadTools}
                    onNavigateAway={leaveGuard.onNavigate()}
                    onLeaveTo={leaveGuard.leaveTo}
                    onReconnect={(connection, mcpToolId) =>
                      signInAgain.reconnect(connection, mcpToolId)
                    }
                    holderWorkspace={
                      (currentAgent as { workspace?: ItemWorkspace }).workspace
                    }
                    holderFolderId={currentAgent.folder_id ?? folderId}
                    attachedPrompts={nodeRefNames.prompts}
                    promptAddedBy={promptAddedBy}
                    onPromptViewChange={setNodePromptOpen}
                    onPromptDirtyChange={setNodePromptDirty}
                    leaveRef={nodeLeaveRef}
                    agentId={effectiveAgentId || undefined}
                  />
                )}
                {selectedNode.type === 'note' && (
                  <NotePanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                  />
                )}
                {selectedNode.type === 'state' && (
                  <StatePanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                  />
                )}
                {selectedNode.type === 'condition' && (
                  <ConditionPanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                    onRemoveBranch={handleRemoveConditionBranch}
                    nodes={nodes}
                    edges={edges}
                    retryDefaults={retryDefaults}
                  />
                )}
                {selectedNode.type === 'ask_person' && (
                  <AskPersonPanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                    nodes={nodes}
                    edges={edges}
                    workspace={askWorkspace}
                    onRemoveBranch={handleRemoveConditionBranch}
                    savedFieldKeys={savedFieldKeys[selectedNode.id]}
                  />
                )}
                {selectedNode.type === 'loop' && (
                  <LoopPanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                  />
                )}
                {selectedNode.type === 'code' && (
                  <CodePanel
                    node={selectedNode}
                    onUpdate={handleUpdateNodeData}
                    documentOptions={selectedCodeDocumentOptions}
                    jsonSchemaText={selectedCodeJsonSchemaText}
                    jsonSchemaError={selectedCodeJsonSchemaError}
                    onJsonSchemaChange={handleCodeJsonSchemaChange}
                    retryDefaults={retryDefaults}
                  />
                )}
              </NodePanel>
            )}
          </div>
        </div>

        <WorkflowDetailsSheet
          open={showDetails}
          onOpenChange={handleDetailsOpenChange}
          details={{
            name: workflowName,
            description: workflowDescription,
            starters: workflowStarters,
            allowPromptOverride: Boolean(
              currentAgent.allow_system_prompt_override,
            ),
            analytics:
              pendingConfig?.analytics ?? currentAgent.config?.analytics,
            contextWindowLimit:
              pendingConfig && 'context_window_limit' in pendingConfig
                ? (pendingConfig.context_window_limit ?? null)
                : (currentAgent.config?.context_window_limit ?? null),
            historyTokenLimit:
              pendingConfig && 'history_token_limit' in pendingConfig
                ? (pendingConfig.history_token_limit ?? null)
                : (currentAgent.config?.history_token_limit ?? null),
            retryDefaults,
          }}
          modelWindow={workflowModelWindow}
          policyEditable={can(currentAgent, 'edit_policy')}
          insights={{
            available: analyticsAvailability.enabled,
            maxTopics: analyticsAvailability.maxTopics,
            maxOverlapping: analyticsAvailability.maxOverlapping,
            agentId: effectiveAgentId || undefined,
            token,
          }}
          currentImage={currentAgentImage}
          saving={detailsSaving}
          errors={detailsSaveFailed ? publishErrors : []}
          onSave={handleDetailsSave}
        />
        <AgentPreviewSheet
          open={showPreview}
          onOpenChange={setShowPreview}
          title={t('agents.form.sections.preview')}
          description={
            workflowDescription
              ? `${workflowName} · ${workflowDescription}`
              : workflowName
          }
          running={previewStatus === 'loading'}
        >
          <WorkflowPreview
            chooseModel={!defaultAgentModelId}
            runModels={offeredModels(listedModels)}
            modelNames={modelNames}
            workflowId={workflowId}
            starters={workflowStarters}
            workflowData={{
              name: workflowName,
              description: workflowDescription,
              retry_defaults: normalizeRetryConfig(retryDefaults) ?? null,
              nodes: nodes
                .filter((n) => n.type !== 'note')
                .map((n) => serializeNode(n, askPersonal)),
              edges: edges.map((e) => ({
                id: e.id,
                source: e.source,
                target: e.target,
                sourceHandle: e.sourceHandle || undefined,
                targetHandle: e.targetHandle || undefined,
              })),
            }}
          />
        </AgentPreviewSheet>
        {sponsoredSave.modal}
        {signInAgain.modals}
        {leaveGuard.dialog}
        <ConfirmationModal
          message={
            workflowName
              ? t('agents.deleteConfirmation', {
                  ...NO_ESCAPE,
                  name: workflowName,
                })
              : t('agents.workflow.builder.deleteConfirmUnnamed')
          }
          description={t('agents.deleteConsequence')}
          modalState={deleteConfirmation}
          setModalState={setDeleteConfirmation}
          submitLabel={t('agents.form.buttons.delete')}
          handleSubmit={handleDeleteAgent}
          error={deleteError}
          cancelLabel={t('agents.form.buttons.cancel')}
          variant="destructive"
        />
        {shareModalOpen && effectiveAgentId && (
          <ShareToTeamModal
            resourceType="agent"
            resourceId={effectiveAgentId}
            resourceName={workflowName}
            onClose={() => setShareModalOpen(false)}
            // Moved to a team, it is that workspace's: back to the list.
            onMoved={() => navigate(agentsListPath())}
            onOpenAccessDetails={
              canManageAgent && can(currentAgent, 'manage_access_details')
                ? () => {
                    setShareModalOpen(false);
                    setDetailsOnApiWrites(true);
                    setAgentDetails('ACTIVE');
                  }
                : undefined
            }
          />
        )}
        {canManageAgent && (
          <AgentDetailsModal
            agent={agentForDetails}
            mode="edit"
            modalState={agentDetails}
            setModalState={(state) => {
              setAgentDetails(state);
              if (state === 'INACTIVE') setDetailsOnApiWrites(false);
            }}
            openApiWrites={detailsOnApiWrites}
            onKeyRegenerated={handleKeyRegenerated}
            onConfigChange={handleConfigChange}
            getSavedConfig={getSavedConfig}
          />
        )}
      </div>
    </>
  );
}

export default function WorkflowBuilder() {
  return (
    <ReactFlowProvider>
      <WorkflowBuilderInner />
    </ReactFlowProvider>
  );
}
