import { PickerButton } from '@/components/ui/button';
import { type BarItem } from '@/components/ui/action-bar';
import { ACTIONS } from '@/components/ui/actions';
import { StatusTag } from '@/components/ui/status-mark';
import {
  ArrowRight,
  BookOpen,
  CircleCheck,
  CircleMinus,
  Folder as FolderIcon,
  MessageCircleWarning,
  MessageSquare,
  PencilLine,
  Scissors,
  ScanSearch,
  ShieldCheck,
  SquarePen,
  type LucideIcon,
} from 'lucide-react';
import React, {
  useCallback,
  useEffect,
  useMemo,
  useId,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import {
  useLocation,
  useNavigate,
  useParams,
  useSearchParams,
} from 'react-router-dom';

import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert';
import { Collapsible, CollapsibleTrigger } from '@/components/ui/collapsible';
import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import { EmptyState } from '@/components/ui/empty-state';
import { FormField } from '@/components/ui/form-field';
import { Input } from '@/components/ui/input';
import { Modal } from '@/components/ui/modal';

import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { SectionHeader } from '@/components/ui/section-header';
import { SettingRow, SettingRows } from '@/components/ui/setting-row';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';

import modelService from '../api/services/modelService';
import userService from '../api/services/userService';
import { FileUpload } from '../components/FileUpload';
import {
  MultiSelectPopover,
  type MultiSelectPopoverItem,
} from '../components/MultiSelectPopover';
import connectorsService from '../api/services/connectorsService';
import { useSignInAgain } from '../connectors/SignInAgainNotice';
import type { Connection, ConnectorDefinition } from '../connectors/types';
import AgentDetailsModal from '../modals/AgentDetailsModal';
import { ActiveState } from '../models/misc';
import {
  loadFolders,
  selectFolderList,
} from '../components/folders/foldersSlice';
import {
  pickedFolderLabel,
  pickedFolders,
  pickedFoldersHint,
  stoppedFolderLines,
  unlistedFolderRow,
} from '../components/folders/pickedFolders';
import { useSourceFolderTree } from '../components/folders/useKnowledgeFolderPicker';
import {
  holderFolderOf,
  type ItemWorkspace,
  usePickerScope,
} from '../components/pickerScope';
import {
  selectSourceDocs,
  selectToken,
  selectPrompts,
  selectTurnLimitDefaults,
  setSelectedAgent,
} from '../preferences/preferenceSlice';
import { PRESET_PROMPT_IDS } from '../prompts/promptAccess';
import { PromptPicker } from '../prompts/PromptPicker';
import { PromptReviewActions } from '../prompts/PromptViewChrome';
import type { AppDispatch } from '../store';

import { useLeaveGuard } from '../hooks/useLeaveGuard';
import { useMediaQuery } from '../hooks';
import {
  DraftPanel,
  type DraftPanelHelpers,
  type DraftSuggestion,
  type DraftSuggestionGroup,
} from '../drafter/DraftPanel';
import { suggestionIconClass } from '../hero/SuggestionRows';
import { DraftedField, DraftedSettingRow } from '../drafter/DraftedBadge';
import { DrafterStepRow, FilledRow } from '../drafter/DrafterStepRow';
import {
  DRAFTER_STARTERS,
  type DrafterStarter,
  FEATURED_STARTERS,
  HAS_MORE_STARTERS,
  starterQuestions,
} from '../drafter/starters';
import { TemplatePicker } from '../drafter/TemplatePicker';
import { ProposalSummary } from '../drafter/ProposalSummary';
import { useDraftedFields } from '../drafter/useDraftedFields';
import { useDrafterConfig } from '../drafter/useDrafterConfig';
import {
  type DrafterSendOptions,
  useDrafterSession,
} from '../drafter/useDrafterSession';
import { WandButton } from '../drafter/WandButton';
import { UserToolType } from '../settings/types';
import { joinList } from '../settings/insights/format';
import { can, canPublish, isOwner } from '../utils/accessUtils';
import { isUuid } from '../utils/wireGuards';
import { formatCount } from '../utils/dateTimeUtils';
import { readerIdFromToken } from '../utils/personLabel';
import {
  selectedSourceIdsFromAgent,
  serializeAgentSources,
  sourceItemId,
} from '../utils/sourceUtils';
import {
  getToolDisplayName,
  isAgentPickerToolVisible,
  SHOW_VISUAL,
} from '../utils/toolUtils';
import { agentEditPath, agentsListPath, isWorkflowAgent } from './paths';
import { cleanStarters } from './starters';
import StartersFields from './components/StartersFields';
import GuardrailsSection, {
  guardrailsIncomplete,
} from './components/GuardrailsSection';
import AnalyticsSection from './components/AnalyticsSection';
import ContextLimitRows from './components/ContextLimitRows';
import SearchModelRow from './components/SearchModelRow';
import TurnLimitRows from './components/TurnLimitRows';
import UnattendedApprovalsRow from './components/UnattendedApprovalsRow';
import {
  offersUnattendedApprovals,
  unattendedApprovalsConfigToSave,
  unattendedApprovalsProblem,
} from './unattendedApprovals';
import { askPersonWorkspace } from './workflow/askPersonConfig';
import { analyticsOf, configToSave } from './analyticsConfig';
import {
  isContextLimitInvalid,
  isHistoryLimitInvalid,
  largestModelWindow,
} from './contextLimit';
import {
  hiddenInvalidTurnLimits,
  isTurnLimitInvalid,
  offersTurnLimits,
  turnLimitsConfigToSave,
} from './turnLimits';
import { useAnalyticsAvailability } from '../settings/insights/useAnalyticsAvailability';
import AgentPreview from './AgentPreview';
import AllowedOriginsSetting, {
  originsIncomplete,
} from './components/AllowedOriginsSetting';
import { resetPreview, selectPreviewStatus } from './agentPreviewSlice';
import AgentPageToolbar, { LastUsedMeta } from './components/AgentPageToolbar';
import AgentPreviewSheet from './components/AgentPreviewSheet';
import { BuildStepStrip } from './components/BuildStepStrip';
import KnowledgePicker from './components/KnowledgePicker';
import ToolsPicker from './components/ToolsPicker';
import SectionShell from '../navigation/SectionShell';
import ResourceStatusNotice, {
  type NamedResource,
  unnamedResourceLabel,
} from './components/ResourceStatusNotice';

import { useAgentMenu } from './hooks/useAgentMenu';
import { useAttachAddedTools } from './hooks/useAttachAddedTools';
import { useBuilderDirtyState } from './hooks/useBuilderDirtyState';
import { useSponsoredSave } from './hooks/useSponsoredSave';
import { sponsorAddedBy } from './sponsorAddedBy';
import { Agent, ResourceSponsor, ResourceState, ToolSummary } from './types';
import {
  AGENT_BUILD_STEPS,
  AGENT_FIELD_LABEL_KEYS,
  AGENT_LINKED_FIELDS,
  type AgentBuildStep,
  type AgentDraftField,
  type AgentDraftForm,
  type AgentImproveFocus,
  type AgentLimitsValue,
  agentDraftContext,
  agentDraftValues,
  agentProposalSummary,
  agentStepResult,
  gapLine,
  gapName,
  gapRequest,
  gapTitle,
  isAgentFormEmpty,
  linkedFields,
  MAX_GAP_ROWS,
  improveSuggestions,
  type ImproveSuggestion,
  isSafetyUnset,
  topicName,
} from './agentDraft';
import { readDraftStart } from './draftStart';
import { useAgentBuild } from './useAgentBuild';
import { useAgentPromptView } from './useAgentPromptView';
import type { PickerPrompt } from '../prompts/promptPickerGroups';
import { useAgentProposals } from './useAgentProposals';
import { useAgentGaps } from './useAgentGaps';
import { IMPROVE_PARAMS, readImproveHandoff } from './improveLink';
import AgentGapCards from './AgentGapCards';

import { customModelRefusedIds } from '../models/customModelErrors';
import {
  groupModels,
  offeredModels,
  withHiddenModels,
} from '../models/modelGroups';
import type { Model } from '../models/types';
import {
  selectCurrentOutsidePolicyOrNull,
  selectWorkspaceRoleOrNull,
  type WorkspaceState,
} from '../workspace/workspaceSlice';

/** The app's workspace and the caller's workspaces; null in a store without the workspace slice. */
const selectAppWorkspace = (state: { workspace?: WorkspaceState }) =>
  state.workspace ?? null;

const IMPROVE_ICONS: Record<ImproveSuggestion, LucideIcon> = {
  safety: ShieldCheck,
  knowledge: BookOpen,
  writePrompt: SquarePen,
  starters: MessageSquare,
  shorter: PencilLine,
  tightenPrompt: Scissors,
};

/** A part of the form that keeps Publish off. */
type PublishBlocker =
  | 'name'
  | 'description'
  | 'prompt'
  | 'agentType'
  | 'defaultModel'
  | 'jsonSchema'
  | 'contextLimit'
  | 'toolRounds'
  | 'turnDeadline'
  | 'searchCalls'
  | 'origins'
  | 'unattendedApprovals'
  | 'guardrails';
/** Each blocker's field label, for "Go to Name". */
const BLOCKER_LABEL_KEYS: Record<PublishBlocker, string> = {
  name: 'agents.form.labels.name',
  description: 'agents.form.labels.description',
  prompt: 'agents.form.sections.prompt',
  agentType: 'agents.form.sections.agentType',
  defaultModel: 'agents.form.labels.defaultModel',
  jsonSchema: 'agents.form.advanced.jsonSchema',
  contextLimit: 'agents.form.advanced.contextLimit',
  toolRounds: 'agents.form.advanced.toolRounds',
  turnDeadline: 'agents.form.advanced.turnDeadline',
  searchCalls: 'agents.form.advanced.searchCalls',
  origins: 'agents.form.advanced.origins.label',
  unattendedApprovals: 'agents.form.advanced.unattended.title',
  guardrails: 'agents.form.sections.guardrails',
};
/**
 * Blockers a draft save stops on too: it posts the same `config` blob and
 * hits the same server-side validation as publish, so an incomplete control
 * would 400 the draft behind a message that names no field.
 */
const DRAFT_BLOCKERS: PublishBlocker[] = [
  'jsonSchema',
  'contextLimit',
  'toolRounds',
  'turnDeadline',
  'searchCalls',
  'origins',
  'unattendedApprovals',
  'guardrails',
];
/** Blockers inside the Advanced section, which opens to show them. */
const ADVANCED_BLOCKERS: PublishBlocker[] = [
  'jsonSchema',
  'contextLimit',
  'toolRounds',
  'turnDeadline',
  'searchCalls',
  'origins',
  'unattendedApprovals',
];
/** A phone sheet's slide out (300ms), after which it hands focus back. */
const SHEET_CLOSE_MS = 350;
/** What "Go to" focuses inside a blocker's part of the form. */
const FOCUSABLE =
  'input:not([disabled]), textarea:not([disabled]), button:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * What a save sends, in a shape two copies compare by: the unsaved-changes
 * baseline. The schema counts as typed; the config reads a missing insights
 * block or limit as its default, as `sameAgent` does.
 */
function agentSavePayload(agent: Agent, jsonSchemaText: string) {
  return {
    name: agent.name ?? '',
    description: agent.description ?? '',
    starters: cleanStarters(agent.starters),
    source: agent.source ?? '',
    sources: agent.sources ?? [],
    folders: agent.folders ?? [],
    chunks: agent.chunks ?? '',
    retriever: agent.retriever ?? '',
    prompt_id: agent.prompt_id ?? '',
    agent_type: agent.agent_type ?? '',
    tools: agent.tools ?? [],
    json_schema: jsonSchemaText,
    limited_token_mode: Boolean(agent.limited_token_mode),
    token_limit: agent.token_limit ?? null,
    limited_request_mode: Boolean(agent.limited_request_mode),
    request_limit: agent.request_limit ?? null,
    allow_system_prompt_override: Boolean(agent.allow_system_prompt_override),
    models: agent.models ?? [],
    default_model_id: agent.default_model_id ?? '',
    config: {
      ...(agent.config ?? {}),
      analytics: analyticsOf(agent.config?.analytics),
      context_window_limit: agent.config?.context_window_limit ?? null,
      history_token_limit: agent.config?.history_token_limit ?? null,
      max_tool_rounds: agent.config?.max_tool_rounds ?? null,
      turn_deadline_seconds: agent.config?.turn_deadline_seconds ?? null,
      max_search_calls: agent.config?.max_search_calls ?? null,
      search_model: agent.config?.search_model ?? null,
    },
  };
}
type AgentSavePayload = ReturnType<typeof agentSavePayload>;

/** The ids of the picked tools, in their order: what a save sends. */
const toolIdsOf = (tools: ToolSummary[]): string[] =>
  tools
    .map((tool) => tool?.id)
    .filter((id): id is string => typeof id === 'string');

export default function NewAgent({ mode }: { mode: 'new' | 'edit' | 'draft' }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const dispatch = useDispatch<AppDispatch>();
  const { agentId } = useParams();

  const [searchParams, setSearchParams] = useSearchParams();
  const folderIdFromUrl = searchParams.get('folder_id');

  const token = useSelector(selectToken);
  const readerId = useMemo(() => readerIdFromToken(token), [token]);
  const analyticsAvailability = useAnalyticsAvailability();
  // What the Tool rounds, Tool time limit and Knowledge searches rows switch on at.
  const turnLimitDefaults = useSelector(selectTurnLimitDefaults);
  const sourceDocs = useSelector(selectSourceDocs);

  const prompts = useSelector(selectPrompts);
  const agentFolders = useSelector(selectFolderList('agent'));

  const [validatedFolderId, setValidatedFolderId] = useState<string | null>(
    null,
  );

  const [effectiveMode, setEffectiveMode] = useState(mode);
  const [agent, setAgent] = useState<Agent>({
    id: agentId || '',
    name: '',
    description: '',
    image: '',
    source: '',
    sources: [],
    chunks: '6',
    retriever: 'classic',
    prompt_id: 'default',
    tools: [],
    agent_type: 'classic',
    status: '',
    json_schema: undefined,
    limited_token_mode: false,
    token_limit: undefined,
    limited_request_mode: false,
    request_limit: undefined,
    allow_system_prompt_override: false,
    models: [],
    default_model_id: '',
  });
  const [avatar, setAvatar] = useState<{ file: File | null; key: number }>({
    file: null,
    key: 0,
  });
  const [rawUserTools, setRawUserTools] = useState<UserToolType[]>([]);
  // What the tool rows are drawn from beside the tools themselves.
  const [toolContext, setToolContext] = useState<{
    connections: Connection[];
    catalog: ConnectorDefinition[];
  }>({ connections: [], catalog: [] });
  const [toolsReloadKey, setToolsReloadKey] = useState(0);
  // Bumped after a reconnect so the agent's run state is read again.
  const [detailsReloadKey, setDetailsReloadKey] = useState(0);
  const [availableModels, setAvailableModels] = useState<Model[]>([]);
  // The instance's default model: what an agent with no models of its own
  // answers with.
  const [systemDefaultModelId, setSystemDefaultModelId] = useState('');
  const [isSourcePopupOpen, setIsSourcePopupOpen] = useState(false);
  const [isToolsPopupOpen, setIsToolsPopupOpen] = useState(false);
  const [isModelsPopupOpen, setIsModelsPopupOpen] = useState(false);
  const [selectedSourceIds, setSelectedSourceIds] = useState<Set<string>>(
    new Set(),
  );
  // Whole knowledge folders on the agent, read live on every answer.
  const [selectedFolderIds, setSelectedFolderIds] = useState<string[]>([]);
  const { tree: sourceFolderTree } = useSourceFolderTree();
  // The pickers list the current workspace's items only; for an agent that
  // lives in another workspace (before the page follows it there), none.
  const pickerScope = usePickerScope(
    (agent as { workspace?: ItemWorkspace }).workspace,
  );
  const appWorkspace = useSelector(selectAppWorkspace);
  // Where the agent lives, for who its unattended tool approvals may ask.
  const approvalsWorkspace = useMemo(
    () =>
      askPersonWorkspace(
        (agent as { workspace?: ItemWorkspace }).workspace,
        appWorkspace?.current,
        appWorkspace?.workspaces,
      ),
    [agent, appWorkspace],
  );
  const workspaceRole = useSelector(selectWorkspaceRoleOrNull);
  const outsidePolicy = useSelector(selectCurrentOutsidePolicyOrNull);
  // The agent's folder (a new one's, from the address it was started in):
  // the pickers list what is filed there first.
  const holderFolder = pickerScope.holderElsewhere
    ? null
    : holderFolderOf(
        t,
        sourceFolderTree,
        agent.folder_id ?? validatedFolderId,
        'agent',
      );
  const pickerDocs = useMemo(
    () => pickerScope.scope(sourceDocs),
    [pickerScope, sourceDocs],
  );
  const pickerTools = useMemo(
    () => pickerScope.scope(rawUserTools),
    [pickerScope, rawUserTools],
  );
  const pickerPrompts = useMemo(
    () => pickerScope.scope(prompts as PickerPrompt[]),
    [pickerScope, prompts],
  );
  const [selectedTools, setSelectedTools] = useState<ToolSummary[]>([]);
  // Tools on the agent when it loaded: the owner's private ones don't come
  // back in the caller's own tool list, so the picker adds a row for each.
  const [attachedTools, setAttachedTools] = useState<ToolSummary[]>([]);
  // Research and structured output answer in one fixed form, without visuals.
  const canShowVisuals = agent.agent_type !== 'research' && !agent.json_schema;
  const offersTool = useCallback(
    (tool: UserToolType) =>
      isAgentPickerToolVisible(tool) &&
      (canShowVisuals || tool.name !== SHOW_VISUAL),
    [canShowVisuals],
  );
  // The line under the Tools field once Visuals is ticked. The tool list
  // leaves Visuals out while an admin has them off.
  const visualsHint = !selectedTools.some((tool) => tool.name === SHOW_VISUAL)
    ? undefined
    : rawUserTools.length > 0 &&
        !rawUserTools.some((tool) => tool.name === SHOW_VISUAL)
      ? t('conversation.visual.off')
      : canShowVisuals
        ? t('agents.form.visuals.elsewhere')
        : t('agents.form.visuals.notHere');
  // Saves ask before what the caller added runs with their access, and
  // carry the stopped items the caller chose to keep running (takeovers).
  // A new agent has no sponsors to read again.
  const sponsoredSave = useSponsoredSave({
    refresh: () => void refreshSponsors(agent.id),
  });
  const { takeovers } = sponsoredSave;
  const [modelsLoaded, setModelsLoaded] = useState(false);
  const selectedModelIds = useMemo(() => {
    const ids = new Set(agent.models ?? []);
    if (agent.default_model_id) ids.add(agent.default_model_id);
    return ids;
  }, [agent.models, agent.default_model_id]);
  // The editor's personal list says nothing about a different owner's
  // custom models. Keep those selections until the server reports a problem.
  const canListOwnerModels =
    !pickerScope.holderElsewhere &&
    (agent.workspace?.kind === 'team' || isOwner(agent));
  const ownerModelUnlisted = (id: string) => !canListOwnerModels && isUuid(id);
  const modelLabel = (id: string) => {
    if (ownerModelUnlisted(id)) {
      return t('agents.form.refusedModels.unlisted', { count: 1 });
    }
    const model = availableModels.find((m) => m.id === id);
    if (model) return model.display_name;
    return id === 'docsgpt-local'
      ? t('conversation.models.hostedDocsGPT')
      : t('agents.form.modelsPopup.unavailableLabel');
  };
  const modelMissing = (id: string) =>
    modelsLoaded &&
    !ownerModelUnlisted(id) &&
    !availableModels.some((m) => m.id === id);
  const missingModelIds = [...selectedModelIds].filter(modelMissing);
  // The models a picker offers, the hidden ones only where `saved`. Custom
  // models are the workspace's (a person's own or the team's): none for an
  // agent whose owner's list this isn't.
  const pickableModels = (saved: (string | null | undefined)[]) => {
    const groups = groupModels(offeredModels(availableModels, saved));
    return canListOwnerModels ? groups : { ...groups, team: [], user: [] };
  };
  const searchModelId = agent.config?.search_model;
  const searchModelMissingLabel =
    searchModelId &&
    (ownerModelUnlisted(searchModelId) || modelMissing(searchModelId))
      ? modelLabel(searchModelId)
      : null;
  const defaultPlaceholder =
    agent.default_model_id &&
    (ownerModelUnlisted(agent.default_model_id) ||
      missingModelIds.includes(agent.default_model_id))
      ? modelLabel(agent.default_model_id)
      : null;
  // With no models the agent inherits the instance default. Once it has
  // models, publishing without a primary would silently inherit it too.
  const needsDefaultModel =
    selectedModelIds.size > 0 && !agent.default_model_id?.trim();
  const updateSelectedModels = (ids: Set<string>, chosen?: string) => {
    // A deliberate addition can fill an empty choice. Removing the primary
    // never promotes a backup, even if it is the instance default.
    setAgent((prev) => ({
      ...prev,
      models: [...ids],
      default_model_id:
        prev.default_model_id && ids.has(prev.default_model_id)
          ? prev.default_model_id
          : (chosen ?? ''),
    }));
  };
  const [agentDetails, setAgentDetails] = useState<ActiveState>('INACTIVE');
  // Access details opened from Share to allow changes: its allowlist unfolds.
  const [detailsOnApiWrites, setDetailsOnApiWrites] = useState(false);
  const [draftLoading, setDraftLoading] = useState(false);
  const [publishLoading, setPublishLoading] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  // The custom models a refused save named: ones the agent's owner can't
  // run (a person's on a team agent, a team's on another workspace's).
  const [refusedModelIds, setRefusedModelIds] = useState<string[]>([]);
  const [jsonSchemaText, setJsonSchemaText] = useState('');
  const [jsonSchemaValid, setJsonSchemaValid] = useState(true);
  // Unsaved changes: what a save would send against what was loaded or last
  // saved (a draft save too); a new agent against what it opened with.
  const savePayload = useMemo(
    () => agentSavePayload(agent, jsonSchemaText),
    [agent, jsonSchemaText],
  );
  const {
    dirty: hasChanges,
    markSaved,
    baseline,
  } = useBuilderDirtyState<AgentSavePayload>(savePayload, {
    ready: mode === 'new',
    extras: avatar.file !== null || takeovers.length > 0,
  });
  const tokenLimitSwitchId = useId();
  const requestLimitSwitchId = useId();
  const promptOverrideSwitchId = useId();
  const sourcesPickerId = useId();
  const toolsPickerId = useId();
  const promptPickerId = useId();
  const modelsPickerId = useId();
  const [previewOpen, setPreviewOpen] = useState(false);
  const previewStatus = useSelector(selectPreviewStatus);

  // The preview chat outlives its drawer: closing and reopening keeps the
  // conversation. It starts over on New chat, after a save, and on leaving.
  useEffect(() => {
    dispatch(resetPreview());
    return () => {
      dispatch(resetPreview());
    };
  }, [dispatch]);
  const [isAdvancedSectionExpanded, setIsAdvancedSectionExpanded] =
    useState(false);
  const advancedSectionId = React.useId();

  const initialAgentRef = useRef<Agent | null>(null);
  const sourceAnchorButtonRef = useRef<HTMLButtonElement>(null);
  const toolAnchorButtonRef = useRef<HTMLButtonElement>(null);
  const modelAnchorButtonRef = useRef<HTMLButtonElement>(null);

  const modeConfig = {
    new: {
      heading: t('agents.form.headings.new'),
      buttonText: t('agents.form.buttons.publish'),
      showSaveDraft: true,
      showAccessDetails: false,
    },
    edit: {
      heading: t('agents.form.headings.edit'),
      buttonText: t('agents.form.buttons.save'),
      showSaveDraft: false,
      showAccessDetails: true,
    },
    draft: {
      heading: t('agents.form.headings.draft'),
      buttonText: t('agents.form.buttons.publish'),
      showSaveDraft: true,
      showAccessDetails: false,
    },
  };
  const agentTypes = [
    { label: t('agents.form.agentTypes.classic'), value: 'classic' },
    { label: t('agents.form.agentTypes.research'), value: 'research' },
  ];

  // The refused models by name; one the list doesn't offer (a person's own
  // in a team) is only counted.
  const refusedModelsLine = (() => {
    if (refusedModelIds.length === 0) return '';
    const listed = refusedModelIds
      .map((id) => availableModels.find((m) => m.id === id)?.display_name)
      .filter((name): name is string => !!name);
    const unlisted = refusedModelIds.length - listed.length;
    const names = [
      ...listed,
      ...(unlisted > 0
        ? [t('agents.form.refusedModels.unlisted', { count: unlisted })]
        : []),
    ].join(t('agents.form.refusedModels.separator'));
    return t('agents.form.refusedModels.line', {
      names,
      interpolation: { escapeValue: false },
    });
  })();
  const setSearchModel = (id: string | null) =>
    setAgent((prev) => ({
      ...prev,
      config: { ...(prev.config ?? {}), search_model: id },
    }));
  const modelsToRemove = refusedModelIds.length
    ? refusedModelIds
    : missingModelIds;
  const removeUnavailableModels = () => {
    updateSelectedModels(
      new Set(
        [...selectedModelIds].filter((id) => !modelsToRemove.includes(id)),
      ),
    );
    // A refused save may name the search model too.
    if (
      searchModelId &&
      modelsToRemove.includes(searchModelId) &&
      can(agent, 'edit_policy')
    )
      setSearchModel(null);
    setRefusedModelIds([]);
  };

  // The largest window of the agent's models: a limit past it is noted.
  const modelWindow = useMemo(
    () =>
      largestModelWindow(
        availableModels,
        selectedModelIds.size > 0 ? selectedModelIds : [systemDefaultModelId],
      ),
    [availableModels, selectedModelIds, systemDefaultModelId],
  );
  const contextLimitInvalid =
    isContextLimitInvalid(agent.config?.context_window_limit) ||
    isHistoryLimitInvalid(
      agent.config?.history_token_limit,
      agent.config?.context_window_limit,
    );
  // Tool rounds, tool time limit and knowledge searches stop a turn's tool
  // rounds; a research agent has none, so they show (and block) only where
  // they apply.
  const turnLimitsShown = offersTurnLimits(agent.agent_type);

  /**
   * What keeps Publish off, in form order: the drafter's done line names
   * them and goes to the first. Sources are optional: an agent without one
   * answers from the model and its tools only.
   */
  const publishBlockers = (
    [
      ['name', !agent.name],
      ['description', !agent.description],
      ['prompt', !agent.prompt_id],
      ['agentType', !agent.agent_type],
      ['defaultModel', needsDefaultModel],
      ['jsonSchema', jsonSchemaText.trim() !== '' && !jsonSchemaValid],
      ['contextLimit', contextLimitInvalid],
      [
        'toolRounds',
        turnLimitsShown &&
          isTurnLimitInvalid('max_tool_rounds', agent.config?.max_tool_rounds),
      ],
      [
        'turnDeadline',
        turnLimitsShown &&
          isTurnLimitInvalid(
            'turn_deadline_seconds',
            agent.config?.turn_deadline_seconds,
          ),
      ],
      [
        'searchCalls',
        turnLimitsShown &&
          isTurnLimitInvalid(
            'max_search_calls',
            agent.config?.max_search_calls,
          ),
      ],
      ['origins', originsIncomplete(agent.config)],
      [
        'unattendedApprovals',
        unattendedApprovalsProblem(
          agent.config?.unattended_approvals,
          agent.agent_type,
          approvalsWorkspace,
        ) !== null,
      ],
      ['guardrails', guardrailsIncomplete(agent.config?.guardrails)],
    ] as const
  )
    .filter(([, blocks]) => blocks)
    .map(([blocker]): PublishBlocker => blocker);
  const isPublishable = publishBlockers.length === 0;
  const isDraftBlocked = publishBlockers.some((blocker) =>
    DRAFT_BLOCKERS.includes(blocker),
  );

  // Resolve a selected source id to its display name. Prefer the caller's own
  // source list; fall back to the owner-resolved name embedded in the agent
  // payload (source_details) so a team member viewing a shared agent sees the
  // source name instead of "External KB"; only then show the generic label.
  const resolveSourceLabel = useCallback(
    (id: string): string => {
      const matchedDoc = sourceDocs?.find(
        (source) => sourceItemId(source) === id,
      );
      if (matchedDoc?.name) return matchedDoc.name;
      const detail = agent.source_details?.find((d) => d.id === id);
      if (detail?.name) return detail.name;
      return t('agents.form.externalKb');
    },
    [agent.source_details, sourceDocs, t],
  );

  // Name of a tool/source/prompt that runs with an editor's access, from the
  // same owner-agnostic details the pickers show.
  const resolveSponsoredName = useCallback(
    (sponsor: NamedResource): string => {
      if (sponsor.name) return sponsor.name;
      if (sponsor.type === 'source') return resolveSourceLabel(sponsor.id);
      if (sponsor.type === 'prompt') {
        return (
          prompts.find((prompt) => prompt.id === sponsor.id)?.name ||
          agent.prompt_name ||
          unnamedResourceLabel(t, sponsor)
        );
      }
      const tool = selectedTools.find((item) => item.id === sponsor.id);
      return tool ? getToolDisplayName(tool) : unnamedResourceLabel(t, sponsor);
    },
    [agent.prompt_name, prompts, resolveSourceLabel, selectedTools, t],
  );

  // "Added by …" for a tool, source or prompt that runs with an editor's
  // access (`resource_sponsors`), shown where it is picked; null otherwise.
  const addedByLabel = useCallback(
    (type: ResourceSponsor['type'], id: string): string | null =>
      sponsorAddedBy(t, agent.resource_sponsors, readerId, type, id),
    [agent.resource_sponsors, readerId, t],
  );

  const promptAddedBy = agent.prompt_id
    ? addedByLabel('prompt', agent.prompt_id)
    : null;

  // The picked prompt's name for the trigger, from the full list, so a kind
  // filter that hides it never shows another; else, for the prompt the agent
  // was loaded with, its name from the agent (a teammate's agent names the
  // owner's prompt); a preset reads as its id before the list loads.
  const pickedPromptId = agent.prompt_id || 'default';
  const pickedPromptLabel =
    prompts.find((prompt) => prompt.id === pickedPromptId)?.name ||
    (pickedPromptId === initialAgentRef.current?.prompt_id
      ? agent.prompt_name
      : '') ||
    (PRESET_PROMPT_IDS.includes(pickedPromptId) ? pickedPromptId : '');

  const location = useLocation();

  // Who added a source or tool, joined to its picker row's line.
  const sourceAddedBy = useCallback(
    (id: string) => addedByLabel('source', id),
    [addedByLabel],
  );
  const toolAddedBy = useCallback(
    (id: string) => addedByLabel('tool', id),
    [addedByLabel],
  );

  const selectedSourceNames = useMemo(
    () =>
      Array.from(selectedSourceIds)
        .map((id) => resolveSourceLabel(id))
        .filter(Boolean),
    [resolveSourceLabel, selectedSourceIds],
  );
  // The picked folders, named and counted (a teammate's or a deleted one
  // from the agent's folder_details).
  const knowledgeFolders = useMemo(
    () =>
      pickedFolders(
        sourceFolderTree,
        sourceDocs ?? [],
        selectedFolderIds,
        agent.folder_details,
      ),
    [sourceFolderTree, sourceDocs, selectedFolderIds, agent.folder_details],
  );
  const folderNames = knowledgeFolders.map((folder) =>
    pickedFolderLabel(t, folder),
  );
  // A folder counts once, like a source.
  const knowledgeCount = selectedSourceIds.size + selectedFolderIds.length;
  const loneFolder = selectedSourceIds.size === 0 && folderNames.length === 1;
  const sourceTriggerLabel =
    knowledgeCount === 0
      ? t('agents.form.placeholders.selectSources')
      : knowledgeCount === 1
        ? (selectedSourceNames[0] ?? folderNames[0])
        : t('conversation.sources.selectedCount', {
            count: knowledgeCount,
          });
  const knowledgeHint =
    knowledgeCount === 0 ? (
      t('agents.form.sourcePopup.noSourceHint')
    ) : knowledgeFolders.length > 0 ? (
      <>
        {[
          pickedFoldersHint(t, knowledgeFolders),
          ...stoppedFolderLines(t, knowledgeFolders),
        ]
          .filter(Boolean)
          .map((line) => (
            <span key={line} className="block">
              {line}
            </span>
          ))}
      </>
    ) : undefined;

  // Select the source an upload started from this form created. The id comes
  // from the upload itself, so a source that appeared meanwhile for another
  // reason is never picked up by accident.
  const handleUploadedSource = (sourceId?: string) => {
    if (!sourceId) return;
    setSelectedSourceIds((prev) => new Set([...prev, sourceId]));
  };

  // Sources go out as the legacy single ``source`` for one selection and as
  // the ``sources`` list for several; an empty selection sends both empty.
  const appendSourceFields = (formData: FormData) => {
    const { source, sources } = serializeAgentSources(
      selectedSourceIds,
      sourceDocs,
    );
    formData.append('source', source);
    formData.append('sources', JSON.stringify(sources));
    formData.append('folders', JSON.stringify(selectedFolderIds));
  };

  const handleUpload = useCallback((files: File[]) => {
    if (files && files.length > 0) {
      const file = files[0];
      setAvatar((current) => ({ ...current, file }));
    }
  }, []);

  const clearAvatar = () => {
    // Remount FileUpload to drop its preview and any pending FileReader result.
    // A save in flight must leave a newer selection and its preview intact.
    setAvatar((current) =>
      current === avatar ? { file: null, key: current.key + 1 } : current,
    );
  };

  const navigateBackToAgents = useCallback(() => {
    const targetPath = validatedFolderId
      ? agentsListPath(validatedFolderId)
      : agentsListPath();
    navigate(targetPath);
  }, [navigate, validatedFolderId]);

  // Fresh sponsor details and run state after a save or a reconnect,
  // without touching unsaved fields.
  const refreshSponsors = useCallback(
    async (id?: string) => {
      if (!id) return;
      try {
        const response = await userService.getAgent(id, token);
        if (!response.ok) return;
        const data = await response.json();
        const details: Partial<Agent> = {
          resource_sponsors: data.resource_sponsors ?? [],
          resource_states: data.resource_states ?? [],
          sponsor_audience: data.sponsor_audience,
        };
        setAgent((prev) => ({ ...prev, ...details }));
        if (initialAgentRef.current)
          initialAgentRef.current = { ...initialAgentRef.current, ...details };
      } catch {
        // The notice keeps what it showed.
      }
    },
    [token],
  );

  useEffect(() => {
    if (detailsReloadKey > 0) void refreshSponsors(agent.id);
    // Only a reconnect asks for this; agent.id is read when it does.
  }, [detailsReloadKey, refreshSponsors]);

  /**
   * Create or update the agent, asking whenever the server wants the
   * caller's confirmation to run what they added with their access.
   */
  const sendAgent = (formData: FormData, fallback: string) => {
    // A team editor's update is refused when someone saved in between.
    if (effectiveMode !== 'new' && agent.updated_at)
      formData.set('expected_updated_at', agent.updated_at);
    return sponsoredSave.save((confirm) => {
      if (confirm.length > 0)
        formData.set('confirm_sponsor', JSON.stringify(confirm));
      else formData.delete('confirm_sponsor');
      return effectiveMode === 'new'
        ? userService.createAgent(formData, token)
        : userService.updateAgent(agent.id || '', formData, token);
    }, fallback);
  };
  // One save at a time: Save draft and Publish beside each other would both
  // create a new agent.
  const savingRef = useRef(false);

  const undoTakeover = sponsoredSave.undoTakeover;

  // Stopped items still on the agent in the form: one removed here (not yet
  // saved) leaves the notice.
  const stoppedResources = useMemo(() => {
    const toolIds = new Set(
      selectedTools.map((tool) => String(tool?.id).toLowerCase()),
    );
    const sourceIds = new Set(
      Array.from(selectedSourceIds, (id) => id.toLowerCase()),
    );
    const promptId = String(agent.prompt_id || '').toLowerCase();
    return (agent.resource_states ?? []).filter(
      (item) =>
        item.state === 'stopped' &&
        (item.type === 'tool'
          ? toolIds.has(item.id)
          : item.type === 'source'
            ? sourceIds.has(item.id)
            : promptId === item.id),
    );
  }, [
    agent.resource_states,
    agent.prompt_id,
    selectedSourceIds,
    selectedTools,
  ]);

  /** Take a stopped item off the agent; the next save stores it. */
  const removeResource = (item: ResourceState) => {
    if (item.type === 'tool')
      setSelectedTools((prev) =>
        prev.filter((tool) => String(tool?.id).toLowerCase() !== item.id),
      );
    else if (item.type === 'source')
      setSelectedSourceIds(
        (prev) =>
          new Set(
            Array.from(prev).filter((id) => id.toLowerCase() !== item.id),
          ),
      );
    else setAgent((prev) => ({ ...prev, prompt_id: 'default' }));
    undoTakeover(item.key);
  };

  /**
   * Ask before a stopped item runs with the caller's access, naming who
   * reaches it through the agent; on yes the next save confirms it.
   */
  const takeOverResource = (item: ResourceState) =>
    sponsoredSave.takeOver(
      item,
      resolveSponsoredName(item),
      agent.sponsor_audience,
    );

  /** Sign a stopped tool's connection in again, in place where possible. */
  const reconnectResource = (item: ResourceState) => {
    const connection = item.connection;
    if (!connection?.id || !connection.connector_key) return;
    const isMcp =
      rawUserTools.find((tool) => tool.id === item.id)?.name === 'mcp_tool';
    signInAgain.reconnect(
      { id: connection.id, connector_key: connection.connector_key },
      isMcp ? item.id : undefined,
    );
  };

  // The drafter ("Draft with DocsGPT"): it reads the form, and each proposal
  // fills it as unsaved edits, every changed field marked Drafted with undo.
  // On an empty new agent it builds the agent step by step (useAgentBuild).
  const drafterConfig = useDrafterConfig();
  const { isMobile } = useMediaQuery();
  const [drafterOpen, setDrafterOpen] = useState(false);
  const pageRef = useRef<HTMLDivElement>(null);
  // A full docked drawer makes its page inert, whether expanded by hand
  // or filling a narrow host. Keep a drawer beside the form in place.
  const revealPage = () => {
    if (isMobile || pageRef.current?.inert) setDrafterOpen(false);
  };
  // Every template, opened from the drawer's Browse all templates.
  const [templatesOpen, setTemplatesOpen] = useState(false);
  // Bumped by the drawer's Turn on Insights: the form's Insights section
  // opens and comes into view.
  const [insightsOpenSignal, setInsightsOpenSignal] = useState(0);
  const formColumnRef = useRef<HTMLDivElement>(null);
  // Hidden while the server says it is off, and from anyone who can't edit.
  // A saved agent's form holds a stub with no access fields (read as the
  // owner's) until the agent loads: nothing shows before then.
  const accessKnown = mode === 'new' || initialAgentRef.current !== null;
  const drafterEnabled =
    drafterConfig?.enabled === true && accessKnown && can(agent, 'edit');

  const draftForm = useMemo<AgentDraftForm>(
    () => ({
      name: agent.name ?? '',
      description: agent.description ?? '',
      agent_type: agent.agent_type ?? '',
      sources: Array.from(selectedSourceIds),
      folders: selectedFolderIds,
      tools: selectedTools,
      starters: agent.starters ?? [],
      prompt: agent.prompt_id || 'default',
      limits: {
        limited_request_mode: Boolean(agent.limited_request_mode),
        request_limit: agent.request_limit,
        limited_token_mode: Boolean(agent.limited_token_mode),
        token_limit: agent.token_limit,
      },
      guardrails: agent.config?.guardrails,
      analytics: analyticsOf(agent.config?.analytics),
    }),
    [
      agent.name,
      agent.description,
      agent.agent_type,
      agent.starters,
      agent.prompt_id,
      agent.limited_request_mode,
      agent.request_limit,
      agent.limited_token_mode,
      agent.token_limit,
      agent.config?.guardrails,
      agent.config?.analytics,
      selectedSourceIds,
      selectedFolderIds,
      selectedTools,
    ],
  );
  // What each message sends and each proposal applies onto: the form now.
  const draftFormRef = useRef(draftForm);
  draftFormRef.current = draftForm;
  const draftValues = useMemo(() => agentDraftValues(draftForm), [draftForm]);

  /** Write one drafted field (a draft's value, or undo's previous one). */
  const writeDraftField = useCallback(
    (field: AgentDraftField, value: unknown) => {
      switch (field) {
        case 'sources':
          setSelectedSourceIds(new Set(value as string[]));
          return;
        case 'folders':
          setSelectedFolderIds(value as string[]);
          return;
        case 'tools':
          setSelectedTools(value as ToolSummary[]);
          return;
        case 'prompt':
          setAgent((prev) => ({ ...prev, prompt_id: value as string }));
          return;
        case 'starters':
          setAgent((prev) => ({ ...prev, starters: value as string[] }));
          return;
        case 'limits':
          setAgent((prev) => ({ ...prev, ...(value as AgentLimitsValue) }));
          return;
        case 'guardrails':
        case 'analytics':
          // Undo to none drops the key, so the form reads as saved again.
          setAgent((prev) => {
            const config = { ...(prev.config ?? {}), [field]: value };
            if (value === undefined) delete config[field];
            return { ...prev, config };
          });
          return;
        default:
          setAgent((prev) => ({ ...prev, [field]: value as string }));
      }
    },
    [],
  );
  const drafted = useDraftedFields<AgentDraftField>(
    draftValues,
    writeDraftField,
    AGENT_LINKED_FIELDS,
  );

  // Tools a draft can name: the caller's, and those already on the agent.
  const draftToolOptions = useMemo<ToolSummary[]>(
    () => [
      ...rawUserTools.map((tool) => ({
        id: tool.id,
        name: tool.name,
        display_name: getToolDisplayName(tool),
      })),
      ...attachedTools,
    ],
    [rawUserTools, attachedTools],
  );

  // The prompt view: a prompt shown in place of the form, from the drafter
  // or the Prompt picker.
  const promptView = useAgentPromptView({
    prompts,
    pickerId: promptPickerId,
    getForm: () => draftFormRef.current,
    drafted,
    writeField: writeDraftField,
    addMessage: (text) => drafterSession.addMessage(text),
    openDrafter: () => setDrafterOpen(true),
  });
  const {
    open: promptViewOpen,
    review: promptReview,
    parked: promptDraft,
  } = promptView;

  /** Bring the first drafted field into view, after the form has drawn it. */
  const scrollToDrafted = () =>
    requestAnimationFrame(() =>
      formColumnRef.current
        ?.querySelector('[data-drafted]')
        ?.scrollIntoView?.({ block: 'center', behavior: 'smooth' }),
    );

  // Each proposal fills the form as unsaved edits; a prompt it wrote opens
  // in the prompt view, and one of the caller's picked instead turns a
  // written one down. A drafted limit shows in Advanced.
  const proposals = useAgentProposals({
    form: draftForm,
    values: draftValues,
    toolOptions: draftToolOptions,
    foldersOffered: !pickerScope.holderElsewhere,
    drafted,
    writeField: writeDraftField,
    onApplied: (proposal, raw, changed) => {
      const prompt = proposal.fields.prompt;
      if (prompt?.kind === 'new')
        promptView.showWritten({ name: prompt.name, content: prompt.content });
      else if (prompt?.kind === 'edit')
        promptView.showEdits(raw, prompt.id, prompt.edits);
      else if (prompt?.kind === 'existing') promptView.dropDraft();
      if (changed.includes('limits')) setIsAdvancedSectionExpanded(true);
      if (changed.length > 0 && buildRef.current.guided) scrollToDrafted();
      // An approval while the prompt it wrote is unused isn't the step's
      // Next: the prompt waits for Use this prompt or Keep. (One with parts
      // the server dropped is no approval.)
      const approval =
        Object.keys(proposal.fields).length === 0 &&
        proposal.dropped.length === 0;
      if (approval && promptDraft) return;
      buildRef.current.onProposal(proposal);
    },
  });
  const { proposalOf, appliedFields, undoneKind } = proposals;

  // Turns run so far (each send and retry), so a save can tell one began
  // while it was out, even after a Start over emptied the drawer.
  const turnsRef = useRef(0);
  // The gap or conversation an improve conversation started from in
  // Insights: every turn of it sends it, until Start over or Publish.
  const improveFocusRef = useRef<AgentImproveFocus>({});
  // The name the Docs gaps row it was handed over from showed (a page
  // without its site tail), for that gap's card.
  const [handoffName, setHandoffName] = useState<string | null>(null);
  // A topic's gap handed over from Docs gaps, until the agent's gap summary
  // lands to word it from.
  const [pendingGap, setPendingGap] = useState<{
    topic: string | null;
    gap_type: string;
  } | null>(null);
  const drafterSession = useDrafterSession({
    recipe: 'agent',
    getContext: () => {
      // A new request ends an open review with the choices so far.
      promptView.markSent();
      turnsRef.current += 1;
      proposals.markSent(draftFormRef.current);
      return agentDraftContext(
        agent.id || null,
        draftFormRef.current,
        buildRef.current.context(),
        promptView.draft,
        improveFocusRef.current,
        !pickerScope.holderElsewhere,
      );
    },
    onProposal: proposals.apply,
  });
  // The session as it is now, for a save that ends after a turn began.
  const drafterSessionRef = useRef(drafterSession);
  drafterSessionRef.current = drafterSession;

  // A step can't be drafted when nothing in it is the caller's to set: the
  // limits and guardrails need policy access, the topics need Insights.
  const skippedSteps = useMemo<AgentBuildStep[]>(
    () =>
      !can(agent, 'edit_policy') && !analyticsAvailability.enabled
        ? ['safety']
        : [],
    [agent, analyticsAvailability.enabled],
  );
  const stepName = (step: AgentBuildStep) =>
    t(`drafter.agent.build.steps.${step}`);
  const build = useAgentBuild({
    session: drafterSession,
    skipped: skippedSteps,
    continueText: (step) =>
      t('drafter.agent.build.continue', {
        step: stepName(step),
        interpolation: { escapeValue: false },
      }),
    // Changes to a prompt under review, or on their way to it, come first.
    hold: promptReview.review !== null || promptView.editsPending,
  });
  const buildRef = useRef(build);
  buildRef.current = build;

  const formEmpty = isAgentFormEmpty(draftForm);
  // Draft on an empty new agent builds it step by step; anything else is
  // improve mode, free-form.
  const buildable = formEmpty && !agent.id && !build.guided;
  const finishSetupText = t('drafter.agent.improve.finishSetup');
  // Improve on a saved agent reads what Insights found each time the drawer
  // opens (counts only, no model call): rows on the first screen, or why
  // there are none. Not during a guided build, which has its own screen.
  const agentGaps = useAgentGaps(
    agent.id || null,
    drafterEnabled && drafterOpen && !!agent.id && !build.guided,
  );
  const insightsShown = !!agentGaps?.available && !buildable;
  // What the panel sends: the first message on an empty new agent starts the
  // build, and Finish setup asks for limits and safety alone.
  const panelSession = {
    ...drafterSession,
    send: (text: string, options?: DrafterSendOptions) => {
      if (text === finishSetupText) build.focus('safety');
      else if (buildable && drafterSession.items.length === 0) build.start();
      promptView.setUsed(false);
      drafterSession.send(text, options);
    },
  };
  /**
   * The drawer's Start over: a new conversation, with the build and its
   * folded steps forgotten; the form keeps its values and marks.
   */
  const startDrafterOver = () => {
    drafterSession.reset();
    build.reset();
    improveFocusRef.current = {};
    setHandoffName(null);
    setPendingGap(null);
    proposals.clearRows();
    promptView.setUsed(false);
  };

  /**
   * Skip and draft: the panel marks the round Skipped, and a hidden turn
   * drafts the step with what it has, asking nothing.
   */
  const skipQuestions = () => {
    promptView.setUsed(false);
    drafterSession.send(t('drafter.prompt.skipMessage'), {
      hidden: true,
      skipQuestions: true,
    });
  };

  // Opened from Insights or Logs ("Improve the agent"): once the agent has
  // loaded and the drafter's config is known, the drawer opens in improve
  // mode and sends the gap or conversation it came from; the query that
  // carried it is dropped either way, so a reload or Back doesn't send it
  // again. A link's own text never words the message, which goes as the
  // user's: a topic's gap waits for the agent's gap summary and is worded
  // from its row (none matching sends nothing, leaving the first screen), a
  // page's or source's goes by its key, which the server reads the row by.
  const handoffReadRef = useRef(false);
  useEffect(() => {
    if (!pendingGap || !agentGaps) return;
    setPendingGap(null);
    const row = agentGaps.rows.find(
      (candidate) =>
        candidate.topic === pendingGap.topic &&
        candidate.gap_type === pendingGap.gap_type,
    );
    if (!row) return;
    improveFocusRef.current = {
      gap: { topic: row.topic, gap_type: row.gap_type },
    };
    // "Fix the docs gap in “Returns & claims”", as the panel's row read.
    drafterSessionRef.current.send(
      row.topic && row.gap_type === 'docs missing'
        ? t('drafter.agent.insights.fixDocsGap.topic', {
            where: topicName(t, row.topic),
            interpolation: { escapeValue: false },
          })
        : gapRequest(t, row),
    );
  }, [pendingGap, agentGaps, t]);
  useEffect(() => {
    if (handoffReadRef.current || !searchParams.has('improve')) return;
    if (!accessKnown || drafterConfig === null) return;
    handoffReadRef.current = true;
    const handoff = readImproveHandoff(searchParams);
    const rest = new URLSearchParams(searchParams);
    IMPROVE_PARAMS.forEach((key) => rest.delete(key));
    setSearchParams(rest, { replace: true, state: location.state });
    if (!handoff || !drafterEnabled || !agent.id || buildRef.current.guided)
      return;
    if (handoff.kind === 'gap') {
      const { group_by: groupBy, group_key: groupKey } = handoff;
      setHandoffName(handoff.where);
      if (groupBy === 'topic') {
        setPendingGap({ topic: handoff.topic, gap_type: handoff.gap_type });
      } else {
        // A Page or Source row is read by its key, not by a topic.
        improveFocusRef.current = {
          gap: {
            topic: handoff.topic,
            gap_type: handoff.gap_type,
            group_by: groupBy,
            group_key: groupKey,
          },
        };
        drafterSessionRef.current.send(
          t('drafter.agent.insights.fix', {
            gap: gapName(t, handoff.gap_type),
            interpolation: { escapeValue: false },
          }),
        );
      }
    } else {
      improveFocusRef.current = {
        conversation_id: handoff.conversation_id,
        ...(handoff.message_id ? { message_id: handoff.message_id } : {}),
      };
      drafterSessionRef.current.send(
        t('drafter.agent.insights.fromConversation'),
      );
    }
    setDrafterOpen(true);
  }, [
    searchParams,
    setSearchParams,
    location.state,
    accessKnown,
    drafterConfig,
    drafterEnabled,
    agent.id,
    t,
  ]);

  /**
   * Begin the build from a starting point: its title as the user's message
   * and its first questions at once, with no turn; the answer is the first
   * turn, and carries the starting point's id to every step.
   */
  const startFrom = (starter: DrafterStarter) => {
    build.start(starter);
    promptView.setUsed(false);
    drafterSession.ask(
      t(`drafter.starters.${starter}.title`),
      starterQuestions(starter, t),
    );
  };
  const startFromRef = useRef(startFrom);
  startFromRef.current = startFrom;

  // Opened from the New agent modal with a description or a starting point:
  // once the drafter's config is known, the drawer opens and the build
  // starts from it. The router state that carried it is dropped either way,
  // so a reload or Back doesn't start it again; with the drafter off (or a
  // form that already has values) the form simply opens as it is.
  const draftStartReadRef = useRef(false);
  useEffect(() => {
    if (draftStartReadRef.current || mode !== 'new') return;
    const start = readDraftStart(location.state);
    if (!start) return;
    if (drafterConfig === null) return;
    draftStartReadRef.current = true;
    navigate(`${location.pathname}${location.search}`, {
      replace: true,
      state: null,
    });
    if (!drafterEnabled || !formEmpty || buildRef.current.guided) return;
    setDrafterOpen(true);
    if (start.text) {
      buildRef.current.start(start.starter);
      drafterSessionRef.current.send(start.text);
    } else if (start.starter) startFromRef.current(start.starter);
  }, [
    mode,
    location.state,
    location.pathname,
    location.search,
    navigate,
    drafterConfig,
    drafterEnabled,
    formEmpty,
    t,
  ]);

  /** The step's Next: the saved prompt's turn end goes with the step. */
  const goNext = () => {
    promptView.setUsed(false);
    build.next();
  };

  // A field linked with another (the knowledge picker's sources and
  // folders) shows one mark for both, named by the field's own label.
  const draftedProps = (field: AgentDraftField) => ({
    drafted: linkedFields(field).some(drafted.isDrafted),
    onUndo: () => drafted.undo(field),
    fieldLabel: t(AGENT_FIELD_LABEL_KEYS[field]),
  });

  /** Close the drawer and bring the first drafted field into view. */
  const checkForm = () => {
    setDrafterOpen(false);
    scrollToDrafted();
  };

  const nextLabel = build.nextStep
    ? t('drafter.agent.build.next', {
        step: stepName(build.nextStep),
        interpolation: { escapeValue: false },
      })
    : t('drafter.agent.build.finish');

  // The step's Next, and Check the form first when it filled steps ahead.
  const nextActions = (
    <>
      <Button
        place="row"
        type="button"
        disabled={drafterSession.streaming}
        onClick={goNext}
      >
        {nextLabel}
      </Button>
      {build.filledAhead && (
        <Button place="row" type="button" variant="outline" onClick={checkForm}>
          {t('drafter.agent.build.checkForm')}
        </Button>
      )}
    </>
  );
  // Next waits while the prompt the drafter wrote is unused or its changes
  // are undecided (under review, or waiting for the saved text): Next would
  // drop them.
  const nextReady =
    build.ready &&
    !promptDraft &&
    !promptReview.review &&
    !promptView.editsPending;
  // On a proposal it moves to the end of the turn once Use this prompt
  // saved it.
  const nextOnProposal = nextReady && !promptView.used;

  const renderAgentProposal = (
    raw: unknown,
    latest: boolean,
    { keepFocus }: DraftPanelHelpers,
  ) => {
    const proposal = proposalOf(raw);
    if (!proposal) return null;
    const { rows, dropped } = agentProposalSummary(
      proposal,
      t,
      appliedFields(raw),
      promptView.fitting(raw),
    );
    const written = proposal.fields.prompt;
    // What a written or changed prompt does to the one it replaces first.
    const notes =
      written?.kind === 'new' || written?.kind === 'edit'
        ? [
            ...written.checks.map((code) => t(`drafter.prompt.checks.${code}`)),
            ...proposal.notes,
            t(
              written.kind === 'new'
                ? 'drafter.agent.prompt.viewHint'
                : 'drafter.agent.prompt.reviewHint',
            ),
          ]
        : proposal.notes;
    // The gaps it acts on, each with its evidence and the fields it set; the
    // Filled row then lists only what no card shows.
    const cardFields = new Set(
      proposal.gaps
        .flatMap((gap) =>
          gap.fields.flatMap((field) =>
            rows.filter((row) => row.key.startsWith(`${field}-`)),
          ),
        )
        .map((row) => row.key),
    );
    const gapCards =
      proposal.gaps.length > 0 && agent.id ? (
        <AgentGapCards
          gaps={proposal.gaps}
          agentId={agent.id}
          fieldRow={(field) =>
            rows.find((row) => row.key.startsWith(`${field}-`)) ?? null
          }
          onNavigate={leaveGuard.onNavigate()}
          shownName={handoffName}
        />
      ) : undefined;
    const review = promptReview.review;
    // The latest turn ends a review open from its own changes, or from
    // those that waited for the prompt to load.
    const reviewing = latest && review !== null;
    // Fields it changed on the form behind the prompt view.
    const showInAgent =
      latest && promptViewOpen && (appliedFields(raw) ?? []).length > 0 ? (
        <Button
          type="button"
          variant="link"
          size="inline"
          onClick={() => {
            // Not while it asks about the prompt's unsaved text.
            if (promptView.leave()) {
              revealPage();
              scrollToDrafted();
            }
          }}
        >
          {t('drafter.agent.showInAgent')}
        </Button>
      ) : null;
    return (
      <ProposalSummary
        message={proposal.message}
        cards={gapCards}
        rows={gapCards ? rows.filter((row) => !cardFields.has(row.key)) : rows}
        undone={proposals.undoneRows(raw, rows)}
        notes={notes}
        dropped={dropped}
        footnote={
          latest && !drafterSession.streaming
            ? proposals.editedSince(raw)
            : undefined
        }
        actions={
          reviewing ? (
            <>
              <PromptReviewActions
                review={review}
                actions={{
                  ...promptReview,
                  reviewOneByOne: () => {
                    revealPage();
                    promptReview.reviewOneByOne();
                  },
                }}
                keepFocus={keepFocus}
              />
              {showInAgent}
            </>
          ) : latest && nextOnProposal ? (
            <>
              {nextActions}
              {showInAgent}
            </>
          ) : (
            (showInAgent ?? undefined)
          )
        }
      />
    );
  };

  // What the drawer adds after the conversation: the saved prompt's turn
  // end (what it set, and the step's Next), or the prompt it wrote waiting
  // unsaved while the form shows (Open prompt, or keep the agent's prompt).
  const drawerAfter = promptView.used ? (
    <ProposalSummary
      rows={[
        {
          key: 'prompt',
          label: t(AGENT_FIELD_LABEL_KEYS.prompt),
          summary: pickedPromptLabel,
        },
        ...(drafted.isDrafted('starters')
          ? [
              {
                key: 'starters',
                label: t(AGENT_FIELD_LABEL_KEYS.starters),
                summary: t('drafter.agent.build.result.starters', {
                  count: cleanStarters(agent.starters).length,
                }),
              },
            ]
          : []),
      ]}
      actions={build.ready ? nextActions : undefined}
    />
  ) : promptDraft && !promptViewOpen ? (
    <ProposalSummary
      message={t('drafter.agent.prompt.parked')}
      rows={[]}
      actions={
        <>
          <Button
            place="row"
            type="button"
            onClick={() => {
              revealPage();
              promptView.reopenDraft();
            }}
          >
            {t('drafter.agent.prompt.open')}
          </Button>
          <Button
            place="row"
            type="button"
            variant="outline"
            onClick={promptView.dropDraft}
          >
            {t('drafter.agent.prompt.keep', {
              name: pickedPromptLabel,
              interpolation: { escapeValue: false },
            })}
          </Button>
        </>
      }
    />
  ) : undefined;

  // After a Stop or an error the step goes on from where it stands.
  const continueAction =
    build.guided && build.step ? (
      <Button
        place="row"
        type="button"
        onClick={() =>
          panelSession.send(
            t('drafter.agent.build.continue', {
              step: stepName(build.step!),
              interpolation: { escapeValue: false },
            }),
            { hidden: true },
          )
        }
      >
        {t('drafter.agent.build.continueStep', {
          step: stepName(build.step),
          interpolation: { escapeValue: false },
        })}
      </Button>
    ) : undefined;

  const progressLabel = build.done
    ? t('drafter.agent.build.allFilled')
    : [
        t('drafter.agent.build.progress', {
          number: build.number,
          total: build.total,
          step: build.step ? stepName(build.step) : '',
          interpolation: { escapeValue: false },
        }),
        build.filledAtOnce > 0 &&
          t('drafter.agent.build.filledAtOnce', { count: build.filledAtOnce }),
      ]
        .filter(Boolean)
        .join(' · ');
  const progress = build.guided
    ? {
        label: progressLabel,
        value: build.done
          ? 100
          : (build.finished.filter((step) => !build.skipped.includes(step))
              .length /
              build.total) *
            100,
      }
    : null;

  const stepResult = (step: AgentBuildStep) =>
    agentStepResult(step, draftForm, t, pickedPromptLabel);
  // Skipped steps the build has passed, each one line.
  const passedSkips = build.skipped.filter(
    (step) =>
      build.done ||
      (build.step &&
        AGENT_BUILD_STEPS.indexOf(step) <
          AGENT_BUILD_STEPS.indexOf(build.step)),
  );
  const foldedSteps =
    build.guided && (build.finished.length > 0 || passedSkips.length > 0) ? (
      <div className="flex flex-col" data-slot="build-finished">
        {!build.done && build.finished.length >= 3 ? (
          // Three or more steps fold into one line that opens a row each.
          <DrafterStepRow
            icon={CircleCheck}
            label={joinList(build.finished.map(stepName))}
          >
            {build.finished.map((step) => (
              <FilledRow
                key={step}
                label={stepName(step)}
                value={stepResult(step)}
              />
            ))}
          </DrafterStepRow>
        ) : (
          build.finished.map((step) => {
            const rows = proposals.stepRows(step);
            const undone = rows.filter((row) => undoneKind(row.change));
            return (
              <DrafterStepRow
                key={step}
                icon={CircleCheck}
                undone={undone.length}
                label={t('drafter.agent.build.folded', {
                  step: stepName(step),
                  result: stepResult(step),
                  interpolation: { escapeValue: false },
                })}
              >
                {rows.length > 0
                  ? rows.map((row) => (
                      <FilledRow
                        key={row.key}
                        label={row.label}
                        value={row.summary}
                        undone={undoneKind(row.change) ?? undefined}
                      />
                    ))
                  : undefined}
              </DrafterStepRow>
            );
          })
        )}
        {passedSkips.map((step) => (
          <DrafterStepRow
            key={step}
            icon={CircleMinus}
            label={t('drafter.agent.build.skipped', {
              step: stepName(step),
              interpolation: { escapeValue: false },
            })}
          />
        ))}
      </div>
    ) : undefined;

  /**
   * Bring a part of the form that keeps Publish off into view and focus its
   * field (the invalid one in a section). A drawer covering it closes first.
   */
  const goToBlocker = (blocker: PublishBlocker) => {
    const advanced = ADVANCED_BLOCKERS.includes(blocker);
    if (advanced) setIsAdvancedSectionExpanded(true);
    revealPage();
    const find = () => {
      const part = advanced
        ? document.getElementById(advancedSectionId)
        : formColumnRef.current?.querySelector(
            `[data-publish-blocker="${blocker}"]`,
          );
      return (
        part?.querySelector<HTMLElement>('[aria-invalid="true"]') ??
        part?.querySelector<HTMLElement>(FOCUSABLE) ??
        null
      );
    };
    requestAnimationFrame(() => {
      const control = find();
      control?.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
      if (!isMobile) control?.focus({ preventScroll: true });
    });
    // The sheet hands focus back to its opener once it has slid out.
    if (isMobile)
      window.setTimeout(
        () => find()?.focus({ preventScroll: true }),
        SHEET_CLOSE_MS,
      );
  };

  // The build's last line: done, or what Publish still needs. It reads the
  // form as it is now, so filling the field brings the done line back.
  const blockers = build.done ? publishBlockers : [];
  const doneLine = build.done ? (
    <div data-slot="build-done">
      {blockers.length > 0 ? (
        <Alert variant="warning">
          <AlertDescription>
            <p>
              {t('drafter.agent.build.doneBlocked', {
                missing: joinList(
                  blockers.map((blocker) =>
                    t(`drafter.agent.build.missing.${blocker}`),
                  ),
                ),
                interpolation: { escapeValue: false },
              })}{' '}
              <AlertAction onClick={() => goToBlocker(blockers[0])}>
                {t('drafter.agent.build.goTo', {
                  field: t(BLOCKER_LABEL_KEYS[blockers[0]]),
                  interpolation: { escapeValue: false },
                })}
              </AlertAction>
            </p>
          </AlertDescription>
        </Alert>
      ) : (
        <p className="text-sm wrap-break-word whitespace-pre-wrap">
          {t('drafter.agent.build.done')}
        </p>
      )}
    </div>
  ) : null;
  // Done, the session starts empty: the done line stands in for the intro.
  const doneOnly = build.done && drafterSession.items.length === 0;

  // A phone's sheet covers the form: when a turn ends on a proposal the
  // sheet steps aside (once per proposal), and a step's Next waits in the
  // strip.
  const steppedAsideRef = useRef<number | null>(null);
  useEffect(() => {
    const last = drafterSession.items.at(-1);
    if (
      !isMobile ||
      drafterSession.streaming ||
      last?.kind !== 'proposal' ||
      steppedAsideRef.current === last.id
    )
      return;
    steppedAsideRef.current = last.id;
    const changed = appliedFields(last.proposal);
    // A prompt it wrote is in the view, which the sheet would cover.
    const wrote = proposalOf(last.proposal)?.fields.prompt?.kind === 'new';
    if (wrote || (build.guided ? build.ready : (changed?.length ?? 0) > 0))
      setDrafterOpen(false);
  }, [
    drafterSession.streaming,
    drafterSession.items,
    isMobile,
    build.guided,
    build.ready,
  ]);
  // The strip waits as the desktop Next does.
  const showStepStrip =
    isMobile && !drafterOpen && nextReady && !drafterSession.streaming;

  /**
   * Save the agent as a draft, or publish it (Save on a published agent).
   * Edits made while the save is out stay unsaved; publishing also ends
   * the drafting session and starts the preview's chat over.
   */
  const saveAgent = async (status: 'draft' | 'published') => {
    const publish = status === 'published';
    if (savingRef.current || (publish ? !isPublishable : isDraftBlocked))
      return;
    const saving = savePayload;
    // Drafted values that go with the save lose their marks; a draft that
    // lands while it is out keeps its.
    const savedValues = draftValues;
    const turnsAtSave = turnsRef.current;
    const failedText = t(
      publish
        ? 'agents.form.errors.publishFailed'
        : 'agents.form.errors.saveDraftFailed',
    );
    const formData = new FormData();
    formData.append('name', agent.name);
    formData.append('description', agent.description);
    formData.append('starters', JSON.stringify(cleanStarters(agent.starters)));

    appendSourceFields(formData);

    formData.append('chunks', agent.chunks);
    formData.append('retriever', agent.retriever);
    formData.append('prompt_id', agent.prompt_id);
    formData.append('agent_type', agent.agent_type);
    formData.append('status', status);
    // What the server stores, kept as the saved config below: an allowlist
    // change saves onto it and must not send the pre-save approvals back.
    const savedConfig = unattendedApprovalsConfigToSave(
      turnLimitsConfigToSave(configToSave(agent.config), agent.agent_type),
      agent.agent_type,
      approvalsWorkspace,
    );
    formData.append('config', JSON.stringify(savedConfig));
    // The hidden limits that went as null stay null on the form after it.
    const clearedLimits = hiddenInvalidTurnLimits(
      configToSave(agent.config),
      agent.agent_type,
    );

    // Always send the limited mode fields
    if (agent.limited_token_mode && agent.token_limit) {
      formData.append('limited_token_mode', 'True');
      formData.append('token_limit', agent.token_limit.toString());
    } else {
      formData.append('limited_token_mode', 'False');
      formData.append('token_limit', '0');
    }

    if (agent.limited_request_mode && agent.request_limit) {
      formData.append('limited_request_mode', 'True');
      formData.append('request_limit', agent.request_limit.toString());
    } else {
      formData.append('limited_request_mode', 'False');
      formData.append('request_limit', '0');
    }

    formData.append(
      'allow_system_prompt_override',
      agent.allow_system_prompt_override ? 'True' : 'False',
    );

    if (avatar.file) formData.append('image', avatar.file);

    if (agent.tools && agent.tools.length > 0)
      formData.append('tools', JSON.stringify(agent.tools));
    else formData.append('tools', '[]');

    if (agent.json_schema) {
      formData.append('json_schema', JSON.stringify(agent.json_schema));
    }

    if (agent.models?.length || initialAgentRef.current?.models?.length) {
      formData.append('models', JSON.stringify(agent.models ?? []));
    }
    if (agent.default_model_id || initialAgentRef.current?.default_model_id) {
      formData.append('default_model_id', agent.default_model_id ?? '');
    }

    if (effectiveMode === 'new' && validatedFolderId) {
      formData.append('folder_id', validatedFolderId);
    }

    const setLoading = publish ? setPublishLoading : setDraftLoading;
    try {
      savingRef.current = true;
      setLoading(true);
      setSubmitError(null);
      setRefusedModelIds([]);
      const result = await sendAgent(formData, failedText);
      if (result.status === 'cancelled') return;
      if (result.status === 'failed') {
        setSubmitError(result.message);
        setRefusedModelIds(customModelRefusedIds(result.body));
        return;
      }
      const data = await result.response.json();

      const saved = {
        id: data.id || agent.id,
        image: data.image || agent.image,
        // The stamp the next save sends.
        updated_at: data.updated_at ?? agent.updated_at,
        ...(publish ? { key: data.key || agent.key, status } : {}),
      };
      // Edits made while the save was out stay, a cleared limit's too.
      setAgent((prev) => {
        const cleared = clearedLimits.filter((key) =>
          Object.is(prev.config?.[key], agent.config?.[key]),
        );
        if (cleared.length === 0) return { ...prev, ...saved };
        const nulls = Object.fromEntries(cleared.map((key) => [key, null]));
        return { ...prev, ...saved, config: { ...prev.config, ...nulls } };
      });
      initialAgentRef.current = { ...agent, ...saved, config: savedConfig };
      // What was sent is saved: the avatar went with it.
      markSaved({
        ...saving,
        config: {
          ...saving.config,
          ...Object.fromEntries(clearedLimits.map((key) => [key, null])),
        },
      });
      if (avatar.file) clearAvatar();
      drafted.clear(savedValues);
      // What is on the agent now is what the tool picker keeps rows for.
      setAttachedTools(selectedTools);

      if (!publish) {
        if (effectiveMode === 'new') setEffectiveMode('draft');
        return;
      }
      // Publishing ends a drafting session, unless a turn began while it
      // was out, or a prompt it wrote still waits (parked: Publish sent the
      // agent's own prompt, not that one): that conversation and what it
      // drafted stay, so the prompt can still be opened, used or turned down.
      const session = drafterSessionRef.current;
      if (
        !session.streaming &&
        turnsRef.current === turnsAtSave &&
        !promptDraft
      ) {
        session.reset();
        build.reset();
        // The gap or conversation it was improving went with it.
        improveFocusRef.current = {};
        setHandoffName(null);
        proposals.clearRows();
        promptView.forget();
      }
      // The saved agent is what the preview talks to; start its chat over.
      dispatch(resetPreview());

      if (effectiveMode === 'new' || effectiveMode === 'draft') {
        setEffectiveMode('edit');
        setAgentDetails('ACTIVE');
      }
    } catch (error) {
      console.error(
        publish ? 'Error publishing agent:' : 'Error saving draft:',
        error,
      );
      setSubmitError(failedText);
    } finally {
      savingRef.current = false;
      setLoading(false);
    }
  };

  const validateAndSetJsonSchema = (text: string) => {
    setJsonSchemaText(text);
    if (text.trim() === '') {
      setAgent({ ...agent, json_schema: undefined });
      setJsonSchemaValid(true);
      return;
    }
    try {
      const parsed = JSON.parse(text);
      setAgent({ ...agent, json_schema: parsed });
      setJsonSchemaValid(true);
    } catch {
      setJsonSchemaValid(false);
    }
  };

  // The caller's tools as the picker offers them, with what draws their rows;
  // resolves to the tools.
  const loadTools = useCallback(async (): Promise<UserToolType[]> => {
    const [toolsResponse, connectionsResult, catalogResult] = await Promise.all(
      [
        userService.getUserTools(token),
        connectorsService
          .listConnections(token)
          .catch(() => ({ connections: [] })),
        // Names a teammate's connected tool, whose connection the caller
        // never sees.
        connectorsService.getCatalog(token).catch(() => ({ connectors: [] })),
      ],
    );
    const ownConnections = (connectionsResult?.connections ??
      []) as Connection[];
    const catalog = (catalogResult?.connectors ?? []) as ConnectorDefinition[];
    if (!toolsResponse.ok) throw new Error('Failed to fetch tools');
    const data = await toolsResponse.json();
    // Hide workflow-only builtins (e.g. read_document) from the classic
    // agent picker; they belong to the workflow-node picker only.
    const visibleTools = (data.tools as UserToolType[]).filter(
      isAgentPickerToolVisible,
    );
    setRawUserTools(visibleTools);
    setToolContext({ connections: ownConnections, catalog });
    return visibleTools;
  }, [token]);

  useEffect(() => {
    loadTools().catch(() => undefined);
  }, [loadTools, toolsReloadKey]);

  // A tool made from the picker's Add tool goes on the agent.
  const attachCreated = useAttachAddedTools(loadTools);
  const handleToolsCreated = (toolIds: string[]) =>
    attachCreated(toolIds, (created) =>
      setSelectedTools((prev) => [
        ...prev,
        ...created
          .filter((tool) => !prev.some((item) => item.id === tool.id))
          .map((tool) => ({
            id: tool.id,
            name: tool.name,
            display_name: getToolDisplayName(tool),
          })),
      ]),
    );

  useEffect(() => {
    let cancelled = false;
    const getModels = async () => {
      const response = await modelService.getModels(token);
      if (!response.ok) throw new Error('Failed to fetch models');
      const data = await response.json();
      if (cancelled) return;
      const transformed = modelService.transformModels(withHiddenModels(data));
      const id = transformed.find(
        (model) => model.id === data.default_model_id,
      )?.id;
      setAvailableModels(transformed);
      setModelsLoaded(true);
      setSystemDefaultModelId(id ?? '');

      if (mode === 'new' && id) {
        const defaults = { models: [id], default_model_id: id };
        setAgent((prev) =>
          prev.models?.length || prev.default_model_id
            ? prev
            : { ...prev, ...defaults },
        );
        markSaved((base) =>
          base.models.length || base.default_model_id
            ? base
            : { ...base, ...defaults },
        );
      }
    };
    void getModels().catch(() => {
      if (!cancelled) setModelsLoaded(false);
    });
    return () => {
      cancelled = true;
    };
  }, [token, mode, markSaved]);

  // The folder_id from the URL files a new agent there. It is dropped only
  // when the loaded tree shows the folder missing; while the tree loads, or
  // when it can't be read, the id is sent as it is and the server checks it,
  // so a save meanwhile doesn't land at the root.
  useEffect(() => {
    if (!folderIdFromUrl) {
      setValidatedFolderId(null);
      return;
    }
    if (!agentFolders.loaded) {
      if (!agentFolders.loading && !agentFolders.failed)
        dispatch(loadFolders({ type: 'agent', token }));
      setValidatedFolderId(folderIdFromUrl);
      return;
    }
    const folderExists = agentFolders.items.some(
      (f) => f.id === folderIdFromUrl,
    );
    setValidatedFolderId(folderExists ? folderIdFromUrl : null);
  }, [folderIdFromUrl, agentFolders, token, dispatch]);

  // A new agent starts from the guardrails an admin set for new agents
  // (Admin › Defaults), unless the form already has some. The server copies
  // the same defaults in at creation, so this shows what the agent gets.
  useEffect(() => {
    if (mode !== 'new') return;
    let cancelled = false;
    userService
      .getAgentDefaults(token)
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (cancelled || !data?.guardrails) return;
        setAgent((prev) =>
          prev.config?.guardrails
            ? prev
            : {
                ...prev,
                config: { ...(prev.config ?? {}), guardrails: data.guardrails },
              },
        );
        // Where a new agent starts, not an edit.
        markSaved((base) =>
          base.config.guardrails
            ? base
            : {
                ...base,
                config: { ...base.config, guardrails: data.guardrails },
              },
        );
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, [mode, token, markSaved]);

  useEffect(() => {
    if ((mode === 'edit' || mode === 'draft') && agentId) {
      const getAgent = async () => {
        const response = await userService.getAgent(agentId, token);
        if (!response.ok) {
          navigate(agentsListPath());
          throw new Error('Failed to fetch agent');
        }
        const data = await response.json();
        // A workflow belongs in its own editor: this form offers no workflow
        // type, so saving here would turn it into a classic agent.
        if (mode === 'edit' && isWorkflowAgent(data)) {
          navigate(agentEditPath(agentId, true), { replace: true });
          return;
        }

        const agentSourceIds = selectedSourceIdsFromAgent(data);
        setSelectedSourceIds(new Set(agentSourceIds));
        const agentFolderIds: string[] = Array.isArray(data.folders)
          ? data.folders
          : [];
        setSelectedFolderIds(agentFolderIds);

        if (data.tool_details) {
          setSelectedTools(data.tool_details);
          setAttachedTools(data.tool_details);
        }
        if (data.status === 'draft') setEffectiveMode('draft');
        if (data.json_schema) {
          const jsonText = JSON.stringify(data.json_schema, null, 2);
          setJsonSchemaText(jsonText);
          setJsonSchemaValid(true);
        }
        // Backfill required fields so older agents (created before
        // agent_type / prompt_id / models existed) don't fail
        // ``isPublishable`` and leave Save permanently disabled.
        // Normalise exactly as the source and model effects below will, or the
        // form compares unequal to this snapshot and reports unsaved changes
        // before the user has touched anything.
        const agentModels: string[] = data.models || [];
        const normalized = {
          ...data,
          agent_type: data.agent_type || 'classic',
          prompt_id: data.prompt_id || 'default',
          retriever: agentSourceIds.length === 0 ? 'classic' : '',
          chunks: data.chunks || '6',
          // The picked tools, as the tools effect below writes them: the
          // server's order, with deleted tools left out.
          tools: data.tool_details
            ? toolIdsOf(data.tool_details)
            : data.tools || [],
          ...serializeAgentSources(agentSourceIds, sourceDocs),
          folders: agentFolderIds,
          models: agentModels,
          default_model_id: data.default_model_id ?? '',
          config: data.config || {},
          // The switches stay controlled when an older agent lacks these.
          limited_token_mode: Boolean(data.limited_token_mode),
          limited_request_mode: Boolean(data.limited_request_mode),
          allow_system_prompt_override: Boolean(
            data.allow_system_prompt_override,
          ),
        };
        setAgent(normalized);
        initialAgentRef.current = normalized;
        markSaved(
          agentSavePayload(
            normalized,
            data.json_schema ? JSON.stringify(data.json_schema, null, 2) : '',
          ),
        );
      };
      getAgent();
    }
  }, [agentId, mode, token]);

  useEffect(() => {
    const { source, sources } = serializeAgentSources(
      selectedSourceIds,
      sourceDocs,
    );
    setAgent((prev) => ({
      ...prev,
      source,
      sources,
      // A source-less agent keeps the default retriever name so its runtime
      // config stays valid; real sources carry their own retriever.
      retriever: selectedSourceIds.size === 0 ? 'classic' : '',
    }));
  }, [selectedSourceIds]);

  useEffect(() => {
    setAgent((prev) => ({ ...prev, folders: selectedFolderIds }));
  }, [selectedFolderIds]);

  useEffect(() => {
    setAgent((prev) => ({ ...prev, tools: toolIdsOf(selectedTools) }));
  }, [selectedTools]);

  useEffect(() => {
    // Editing a published agent: the preview talks to the saved version, so
    // Redux keeps that snapshot (the preview reads its model from it).
    const saved = effectiveMode === 'edit' ? initialAgentRef.current : null;
    if (saved) dispatch(setSelectedAgent(saved));
    else if (isPublishable) dispatch(setSelectedAgent(agent));
  }, [agent, dispatch, effectiveMode, jsonSchemaText]);

  // The builder's own exits (a picker's Go to link, Upload's Browse
  // connectors) ask first while the form has unsaved changes.
  // The prompt view's unsaved text counts too.
  const leaveGuard = useLeaveGuard(
    hasChanges || promptDraft !== null || promptView.dirty,
  );
  // Restore exactly the save payload, preserving server-owned access and identity.
  const discardChanges = () => {
    if (!baseline || savingRef.current) return;
    const { json_schema, ...fields } = baseline;
    setAgent((prev) => ({
      ...prev,
      ...fields,
      token_limit: fields.token_limit ?? undefined,
      request_limit: fields.request_limit ?? undefined,
      json_schema: initialAgentRef.current?.json_schema,
    }));
    setJsonSchemaText(json_schema);
    setJsonSchemaValid(true);
    // The Knowledge picker owns the selections the next request will send.
    setSelectedSourceIds(new Set(selectedSourceIdsFromAgent(fields)));
    setSelectedFolderIds(fields.folders);
    setSelectedTools(attachedTools);
    clearAvatar();
    if (promptDraft) promptView.dropDraft();
    setSubmitError(null);
    setRefusedModelIds([]);
    takeovers.forEach(undoTakeover);
    dispatch(resetPreview());
  };
  // A broken connection signs in again in place, or on its connector page,
  // which is an exit like any other.
  const signInAgain = useSignInAgain({
    onConnected: () => {
      setToolsReloadKey((key) => key + 1);
      setDetailsReloadKey((key) => key + 1);
    },
    onNavigate: leaveGuard.leaveTo,
  });

  const isPublished = agent.status === 'published';
  // What the caller's role allows on this agent (`allowed_actions` from the
  // API). A new agent carries no access fields, so it reads as the owner's.
  const canEditPolicy = can(agent, 'edit_policy');
  // A new agent is the workspace's: in a team its outside policy says who
  // publishes it.
  const mayPublish = canPublish(agent, workspaceRole, outsidePolicy);
  // Save on a published agent is an edit; on a draft or a new agent the main
  // button publishes it.
  const canSubmit = effectiveMode === 'edit' ? can(agent, 'edit') : mayPublish;
  // Someone who may save but not publish (a team's Editor) gets Save draft as
  // the main button instead, since the server would refuse Publish.
  const draftIsMain =
    !canSubmit && modeConfig[effectiveMode].showSaveDraft && can(agent, 'edit');
  const agentDisplayName =
    agent.name?.trim() || t('agents.pageHeader.fallbackName');

  // A drafted limit marks the row it switched on, or both rows when it
  // turned limits off.
  const limitRowDrafted = (row: 'request' | 'token') =>
    drafted.isDrafted('limits') &&
    (row === 'request'
      ? !!agent.limited_request_mode || !agent.limited_token_mode
      : !!agent.limited_token_mode || !agent.limited_request_mode);

  // The drawer's greeting: the build's plan on an empty new agent; on a
  // filled one what to change, and who a saved change reaches.
  const drafterIntro = buildable
    ? t('drafter.agent.build.intro')
    : t(
        isPublished
          ? 'drafter.agent.improve.introPublished'
          : agent.shared || agent.ownership === 'team'
            ? 'drafter.agent.improve.introShared'
            : 'drafter.agent.improve.intro',
        { name: agentDisplayName, interpolation: { escapeValue: false } },
      );
  const drafterSuggestions = (
    buildable
      ? // The featured templates: each sends its title and begins the build
        // from its id, so every step gets that kind of agent's brief.
        FEATURED_STARTERS.map(({ key, Icon }) => {
          const text = t(`drafter.starters.${key}.title`);
          return {
            key,
            Icon,
            text,
            description: t(`drafter.starters.${key}.description`),
            onSelect: () => startFrom(key),
          };
        })
      : // What the agent lacks first, then what fits it; Finish setup is
        // offered until limits and safety were ever set.
        improveSuggestions(draftForm, {
          safety: isSafetyUnset(draftForm) && !skippedSteps.includes('safety'),
          promptDraft: !!promptView.draft,
        }).map((key) => ({
          key,
          Icon: IMPROVE_ICONS[key],
          text:
            key === 'safety'
              ? finishSetupText
              : t(`drafter.agent.improve.${key}`),
        }))
  ).map(({ Icon, ...suggestion }) => ({
    ...suggestion,
    icon: <Icon className={suggestionIconClass} aria-hidden="true" />,
  }));

  /** Start an improve from Insights: from one gap, or from none of them. */
  const improveFrom = (focus: AgentImproveFocus, text: string) => {
    improveFocusRef.current = focus;
    panelSession.send(text);
  };
  const findMoreText = t('drafter.agent.insights.findMore');
  // With Insights to read, the first screen leads with its gaps (at most
  // three, worded from the data alone) and "Find what else to fix", then
  // the rows from the agent's setup under their own heading.
  const drafterSuggestionGroups: DraftSuggestionGroup[] | undefined =
    insightsShown && agentGaps
      ? [
          {
            key: 'insights',
            title: t('drafter.agent.insights.heading'),
            count: t('drafter.agent.insights.window', {
              count: agentGaps.days || 30,
            }),
            rows: [
              ...agentGaps.rows
                .slice(0, MAX_GAP_ROWS)
                .map((row, index): DraftSuggestion => ({
                  key: `gap-${index}`,
                  icon: (
                    <MessageCircleWarning
                      className={suggestionIconClass}
                      aria-hidden="true"
                    />
                  ),
                  text: gapTitle(t, row),
                  description: gapLine(t, row),
                  onSelect: () =>
                    improveFrom(
                      { gap: { topic: row.topic, gap_type: row.gap_type } },
                      gapRequest(t, row),
                    ),
                })),
              {
                key: 'findMore',
                icon: (
                  <ScanSearch
                    className={suggestionIconClass}
                    aria-hidden="true"
                  />
                ),
                text: findMoreText,
                description: t('drafter.agent.insights.findMoreDescription'),
                onSelect: () => improveFrom({}, findMoreText),
              },
            ],
          },
          ...(drafterSuggestions.length > 0
            ? [
                {
                  key: 'setup',
                  title: t('drafter.agent.insights.setupHeading'),
                  rows: drafterSuggestions,
                },
              ]
            : []),
        ]
      : undefined;

  // Why the first screen goes by the setup alone, once: Insights off for
  // this agent (with the way to turn it on, for a role that may), or too few
  // analyzed answers yet. Off on the whole instance says nothing.
  const gapsReason =
    !buildable && agentGaps && !agentGaps.available ? agentGaps.reason : null;
  const turnOnInsights = () => {
    if (promptViewOpen && !promptView.leave()) return;
    revealPage();
    setInsightsOpenSignal((signal) => signal + 1);
  };
  // Under the featured rows, while there are more templates than those.
  const browseTemplates = HAS_MORE_STARTERS ? (
    <Button
      type="button"
      variant="link"
      size="inline"
      className="self-start"
      onClick={() => setTemplatesOpen(true)}
    >
      {t('drafter.templates.browse')}
      <ArrowRight />
    </Button>
  ) : undefined;
  const drafterNotice =
    gapsReason === 'agent_off' ? (
      <Alert variant="info" role="note" data-slot="drafter-insights-note">
        <AlertDescription>
          <p>
            {t('drafter.agent.insights.agentOff')}
            {canSubmit && (
              <>
                {' '}
                <AlertAction onClick={turnOnInsights}>
                  {t('drafter.agent.insights.turnOn')}
                </AlertAction>
              </>
            )}
          </p>
        </AlertDescription>
      </Alert>
    ) : gapsReason === 'not_enough' && agentGaps ? (
      <Alert variant="info" role="note" data-slot="drafter-insights-note">
        <AlertDescription>
          <p>
            {t('drafter.agent.insights.notEnough', {
              needed: agentGaps.needed,
              days: agentGaps.days || 30,
              conversations: agentGaps.conversations,
            })}
          </p>
        </AlertDescription>
      </Alert>
    ) : undefined;

  // Page-level actions live in the ⋯ at the end of the toolbar row. Until the agent is
  // published the preview can only say "Publish to preview", so Preview is a
  // menu item then and a toolbar button after.
  // An agent this form created: the server added the admin's default
  // guardrails under what was sent, which the form may never have had (their
  // read failed, or landed after the save). An allowlist change replaces the
  // stored config whole, so it saves onto the server's copy.
  const readCreatedConfig = useCallback(async () => {
    const response = await userService.getAgent(agent.id ?? '', token);
    if (!response.ok) throw new Error('Failed to fetch agent');
    return ((await response.json()) as Agent).config;
  }, [agent.id, token]);

  // Save draft and Preview lead the ⋯, so the row keeps Discard,
  // the wand and the main button at every width (PATTERNS.md › Agent pages).
  const agentMenu = useAgentMenu({
    agent,
    lead: [
      ...(modeConfig[effectiveMode].showSaveDraft &&
      can(agent, 'edit') &&
      !draftIsMain
        ? [
            {
              label: t('agents.form.buttons.saveDraft'),
              icon: ACTIONS.saveDraft.icon,
              disabled: isDraftBlocked || publishLoading || draftLoading,
              onClick: () => void saveAgent('draft'),
            },
          ]
        : []),
      {
        label: t('agents.form.sections.preview'),
        icon: ACTIONS.preview.icon,
        onClick: () => setPreviewOpen(true),
      },
    ],
    shareable: modeConfig[effectiveMode].showAccessDetails,
    openAccessDetails: (apiWrites) => {
      setDetailsOnApiWrites(apiWrites);
      setAgentDetails('ACTIVE');
    },
    onDeleted: navigateBackToAgents,
  });

  // The drawer's entry, on the toolbar and on the prompt view's crumb row:
  // Build where the drawer builds (a new agent's empty form, or its build
  // while open), Resume only while a build waits behind the closed drawer.
  const resumable = build.guided && !build.done && !drafterOpen;
  const wandProps = {
    mode: resumable
      ? ('resume' as const)
      : (formEmpty && !agent.id) || (build.guided && !build.done)
        ? ('draft' as const)
        : ('improve' as const),
    label: resumable
      ? t('drafter.agent.build.resumeLabel', {
          number: build.number,
          total: build.total,
        })
      : undefined,
    open: drafterOpen,
    compactOnPhone: true,
  };

  const headerActions: BarItem[] = [];
  if (hasChanges || promptDraft)
    headerActions.push({
      look: 'quiet',
      icon: ACTIONS.discard.icon,
      tint: 'destructive',
      label: t('actions.discard'),
      disabled: publishLoading || draftLoading,
      onClick: discardChanges,
    });
  if (drafterEnabled)
    headerActions.push({
      render: (form, { measuring }) => (
        <WandButton
          {...wandProps}
          compactOnPhone={false}
          compact={form === 'icon'}
          measuring={measuring}
          onClick={() => setDrafterOpen((open) => !open)}
        />
      ),
    });
  if (canSubmit)
    headerActions.push({
      look: 'main',
      label: modeConfig[effectiveMode].buttonText,
      disabled:
        !isPublishable ||
        draftLoading ||
        (effectiveMode === 'edit' && !hasChanges),
      loading: publishLoading,
      onClick: () => void saveAgent('published'),
    });
  if (draftIsMain)
    headerActions.push({
      look: 'main',
      label: t('agents.form.buttons.saveDraft'),
      disabled: isDraftBlocked || publishLoading,
      loading: draftLoading,
      onClick: () => void saveAgent('draft'),
    });

  return (
    // The drafter's docked panel sits beside the page's scroller, not in it.
    <div className="relative flex h-full overflow-hidden">
      <div ref={pageRef} className="h-full min-w-0 flex-1">
        <SectionShell
          title={effectiveMode === 'new' ? t('agents.newAgent') : undefined}
        >
          {signInAgain.modals}
          {leaveGuard.dialog}
          {promptView.render({
            parentLabel: agent.name?.trim() || t('agents.newAgent'),
            streaming: drafterSession.streaming,
            wand: drafterEnabled
              ? {
                  props: wandProps,
                  toggle: () => setDrafterOpen((open) => !open),
                }
              : null,
          })}
          {/* Hidden, not unmounted, under the prompt view: the form keeps
          every unsaved part of itself. */}
          <div className={promptViewOpen ? 'hidden' : 'contents'}>
            <AgentPageToolbar
              intro={agent.id ? undefined : t('agents.form.byline.new')}
              name={agentDisplayName}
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
              meta={
                effectiveMode === 'edit' ? (
                  <LastUsedMeta lastUsedAt={agent.last_used_at} />
                ) : undefined
              }
              bar={{
                items: headerActions,
                menu: agentMenu.options,
                menuLabel: t('agents.form.buttons.moreActions'),
              }}
            >
              {submitError && (
                <Alert variant="destructive" className="mb-6">
                  <AlertDescription>{submitError}</AlertDescription>
                </Alert>
              )}
            </AgentPageToolbar>
            <div ref={formColumnRef} className="flex flex-col gap-5">
              <Card variant="subtle" padding="lg" className="gap-5">
                <SectionHeader title={t('agents.form.sections.basics')} />
                {/* Phone: the avatar beside Name, Description across the row.
              From sm: the avatar spans both rows beside the fields. */}
                <div className="grid grid-cols-[auto_1fr] items-center gap-x-4 gap-y-5 sm:items-start">
                  <FileUpload
                    key={avatar.key}
                    showPreview
                    size="tile"
                    currentImage={agent.image || undefined}
                    onUpload={handleUpload}
                    onRemove={clearAvatar}
                    uploadText={t('agents.form.labels.avatar')}
                    className="sm:row-span-2"
                  />
                  <div className="contents" data-publish-blocker="name">
                    <DraftedField {...draftedProps('name')}>
                      <FormField
                        labelSurface="background"
                        label={t('agents.form.labels.name')}
                      >
                        <Input
                          type="text"
                          value={agent.name}
                          placeholder={t('agents.form.placeholders.agentName')}
                          onChange={(e) => {
                            const name = e.target.value;
                            setAgent((prev) => ({ ...prev, name }));
                          }}
                        />
                      </FormField>
                    </DraftedField>
                  </div>
                  <div className="contents" data-publish-blocker="description">
                    <DraftedField
                      {...draftedProps('description')}
                      className="col-span-2 sm:col-span-1 sm:col-start-2"
                    >
                      <FormField
                        labelSurface="background"
                        label={t('agents.form.labels.description')}
                      >
                        <Textarea
                          className="h-32 sm:h-24"
                          placeholder={t(
                            'agents.form.placeholders.describeAgent',
                          )}
                          value={agent.description}
                          onChange={(e) => {
                            const description = e.target.value;
                            setAgent((prev) => ({ ...prev, description }));
                          }}
                        />
                      </FormField>
                    </DraftedField>
                  </div>
                </div>
              </Card>
              <Card variant="subtle" padding="lg" className="gap-5">
                <SectionHeader title={t('agents.form.sections.knowledge')} />
                <div className="grid grid-cols-1 gap-x-4 gap-y-5 sm:grid-cols-2">
                  <DraftedField {...draftedProps('sources')}>
                    <FormField
                      id={sourcesPickerId}
                      labelSurface="background"
                      label={t('agents.form.labels.sources')}
                      hint={knowledgeHint}
                    >
                      <KnowledgePicker
                        open={isSourcePopupOpen}
                        onOpenChange={setIsSourcePopupOpen}
                        docs={pickerDocs}
                        holderFolder={holderFolder}
                        foldersOffered={!pickerScope.holderElsewhere}
                        pick={{
                          sources: Array.from(selectedSourceIds),
                          folders: selectedFolderIds,
                        }}
                        onPickChange={(next) => {
                          setSelectedSourceIds(new Set(next.sources));
                          setSelectedFolderIds(next.folders);
                        }}
                        unlistedFolder={(id) => {
                          const folder = knowledgeFolders.find(
                            (item) => item.id === id,
                          );
                          return folder
                            ? unlistedFolderRow(t, folder)
                            : { label: t('folders.picker.deletedFolder') };
                        }}
                        connections={toolContext.connections}
                        unlistedLabel={resolveSourceLabel}
                        unlistedLine={sourceAddedBy}
                        addedBy={sourceAddedBy}
                        onNavigate={leaveGuard.onNavigate()}
                        onUploaded={handleUploadedSource}
                        onBrowseConnectors={() =>
                          leaveGuard.leaveTo(
                            '/settings/connectors?capability=sync',
                          )
                        }
                        onLeaveTo={leaveGuard.leaveTo}
                        trigger={
                          <PickerButton
                            place="form"
                            type="button"
                            role="combobox"
                            id={sourcesPickerId}
                            ref={sourceAnchorButtonRef}
                            data-placeholder={
                              knowledgeCount > 0 ? undefined : ''
                            }
                            className="w-full justify-start text-left"
                          >
                            {/* A lone folder reads as the folder: its icon and name. */}
                            {loneFolder && (
                              <FolderIcon className="text-muted-foreground size-4" />
                            )}
                            <span
                              className="truncate"
                              title={[
                                ...folderNames,
                                ...selectedSourceNames,
                              ].join(', ')}
                            >
                              {sourceTriggerLabel}
                            </span>
                          </PickerButton>
                        }
                      />
                    </FormField>
                  </DraftedField>
                  <DraftedField {...draftedProps('tools')}>
                    <FormField
                      id={toolsPickerId}
                      labelSurface="background"
                      label={t('agents.form.sections.tools')}
                      hint={visualsHint}
                    >
                      <ToolsPicker
                        open={isToolsPopupOpen}
                        onOpenChange={setIsToolsPopupOpen}
                        tools={pickerTools}
                        holderFolder={holderFolder}
                        filter={offersTool}
                        // What was on the agent when it loaded or last saved: the
                        // owner's private tools don't come back in the caller's list.
                        attached={attachedTools}
                        attachedLine={t('agents.form.toolsPopup.attachedHint')}
                        selectedIds={selectedTools.map((tool) => tool.id)}
                        onToggle={(id) => {
                          if (selectedTools.some((tool) => tool.id === id)) {
                            setSelectedTools(
                              selectedTools.filter((tool) => tool.id !== id),
                            );
                            return;
                          }
                          const attached = attachedTools.find(
                            (tool) => tool.id === id,
                          );
                          const raw = rawUserTools.find(
                            (tool) => tool.id === id,
                          );
                          if (!attached && !raw) return;
                          setSelectedTools([
                            ...selectedTools,
                            attached ?? {
                              id,
                              name: raw!.name,
                              display_name: getToolDisplayName(raw!),
                            },
                          ]);
                        }}
                        connections={toolContext.connections}
                        catalog={toolContext.catalog}
                        addedBy={toolAddedBy}
                        onReconnect={(connection, mcpToolId) =>
                          signInAgain.reconnect(connection, mcpToolId)
                        }
                        onNavigate={leaveGuard.onNavigate()}
                        onReloadTools={() =>
                          setToolsReloadKey((key) => key + 1)
                        }
                        onToolsCreated={(toolIds) =>
                          void handleToolsCreated(toolIds)
                        }
                        onLeaveTo={leaveGuard.leaveTo}
                        trigger={
                          <PickerButton
                            place="form"
                            type="button"
                            role="combobox"
                            id={toolsPickerId}
                            ref={toolAnchorButtonRef}
                            data-placeholder={
                              selectedTools.length > 0 ? undefined : ''
                            }
                            className="w-full justify-start text-left"
                          >
                            <span className="truncate">
                              {selectedTools.length > 0
                                ? selectedTools
                                    .map((tool) => getToolDisplayName(tool))
                                    .filter(Boolean)
                                    .join(', ')
                                : t('agents.form.placeholders.selectTools')}
                            </span>
                          </PickerButton>
                        }
                      />
                    </FormField>
                  </DraftedField>
                  <div className="flex flex-col">
                    <div className="contents" data-publish-blocker="prompt">
                      <DraftedField {...draftedProps('prompt')}>
                        <PromptPicker
                          id={promptPickerId}
                          label={t('agents.form.sections.prompt')}
                          prompts={pickerPrompts}
                          value={agent.prompt_id || 'default'}
                          valueLabel={pickedPromptLabel}
                          onChange={(id) =>
                            id !== null &&
                            setAgent((prev) => ({ ...prev, prompt_id: id }))
                          }
                          preferredFolder={holderFolder}
                          onOpenPrompt={promptView.openPicker}
                          onAddPrompt={promptView.addPicker}
                          onNavigate={leaveGuard.onNavigate}
                        />
                      </DraftedField>
                    </div>
                    {/* The mark of the prompt running with an editor's
                  access is a hint, seen without opening the picker. */}
                    {promptAddedBy && (
                      <p className="text-muted-foreground mt-1.5 text-xs">
                        {promptAddedBy}
                      </p>
                    )}
                  </div>
                  <ResourceStatusNotice
                    agent={agent}
                    readerId={readerId}
                    stopped={stoppedResources}
                    resolveName={resolveSponsoredName}
                    takeovers={takeovers}
                    onTakeOver={(item) => void takeOverResource(item)}
                    onUndoTakeover={undoTakeover}
                    onRemove={removeResource}
                    onReconnect={reconnectResource}
                  />
                </div>
              </Card>
              <Card variant="subtle" padding="lg" className="gap-5">
                <SectionHeader title={t('agents.form.sections.model')} />
                <div className="grid grid-cols-1 gap-x-4 gap-y-5 sm:grid-cols-2">
                  <div className="contents" data-publish-blocker="agentType">
                    <DraftedField {...draftedProps('agent_type')}>
                      <FormField
                        labelSurface="background"
                        label={t('agents.form.sections.agentType')}
                      >
                        <Select
                          value={agent.agent_type || ''}
                          onValueChange={(value) =>
                            setAgent((prev) => ({ ...prev, agent_type: value }))
                          }
                        >
                          <SelectTrigger className="w-full" size="field">
                            <SelectValue
                              placeholder={t(
                                'agents.form.placeholders.selectType',
                              )}
                            />
                          </SelectTrigger>
                          <SelectContent>
                            {agentTypes.map((type) => (
                              <SelectItem key={type.value} value={type.value}>
                                {type.label}
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                      </FormField>
                    </DraftedField>
                  </div>
                  <FormField
                    id={modelsPickerId}
                    labelSurface="background"
                    label={t('agents.form.sections.models')}
                    error={
                      modelsToRemove.length > 0 ? (
                        <>
                          {refusedModelsLine ||
                            t('agents.form.modelsPopup.unavailable')}{' '}
                          <Button
                            type="button"
                            variant="link"
                            size="text"
                            onClick={removeUnavailableModels}
                          >
                            {t('agents.form.refusedModels.remove')}
                          </Button>
                        </>
                      ) : undefined
                    }
                  >
                    <MultiSelectPopover
                      open={isModelsPopupOpen}
                      onOpenChange={setIsModelsPopupOpen}
                      title={t('agents.form.modelsPopup.title')}
                      items={(() => {
                        // A saved hidden model stays listed, so it can be
                        // unticked and ticked again.
                        const groups = pickableModels([
                          ...selectedModelIds,
                          ...(baseline?.models ?? []),
                          baseline?.default_model_id,
                        ]);
                        const items = (models: Model[], group: string) =>
                          models.map((model): MultiSelectPopoverItem => ({
                            id: model.id,
                            label: model.display_name,
                            group,
                          }));
                        return [
                          ...items(
                            groups.builtin,
                            t('settings.customModels.modelsGroup.builtin'),
                          ),
                          ...items(
                            groups.team,
                            t('settings.customModels.team.pickerGroup'),
                          ),
                          ...items(
                            groups.user,
                            t('settings.customModels.modelsGroup.user'),
                          ),
                        ];
                      })()}
                      selectedIds={Array.from(selectedModelIds)}
                      onToggle={(id) => {
                        const next = new Set(selectedModelIds);
                        if (next.has(id)) next.delete(id);
                        else next.add(id);
                        updateSelectedModels(
                          next,
                          next.has(id) ? id : undefined,
                        );
                      }}
                      searchPlaceholder={t(
                        'agents.form.modelsPopup.searchPlaceholder',
                      )}
                      emptyMessage={t(
                        'agents.form.modelsPopup.noOptionsMessage',
                      )}
                      trigger={
                        <PickerButton
                          place="form"
                          type="button"
                          role="combobox"
                          id={modelsPickerId}
                          ref={modelAnchorButtonRef}
                          data-placeholder={
                            selectedModelIds.size > 0 ? undefined : ''
                          }
                          className="w-full justify-start text-left"
                        >
                          <span className="truncate">
                            {selectedModelIds.size > 0
                              ? [...selectedModelIds].map(modelLabel).join(', ')
                              : t('agents.form.placeholders.selectModels')}
                          </span>
                        </PickerButton>
                      }
                    />
                  </FormField>
                  {selectedModelIds.size > 0 && (
                    <div
                      className="contents"
                      data-publish-blocker="defaultModel"
                    >
                      <FormField
                        labelSurface="background"
                        label={t('agents.form.labels.defaultModel')}
                        required
                        error={
                          needsDefaultModel
                            ? t('agents.form.modelsPopup.defaultRequired')
                            : undefined
                        }
                      >
                        <Select
                          value={
                            defaultPlaceholder
                              ? ''
                              : agent.default_model_id || ''
                          }
                          onValueChange={(value) =>
                            setAgent({ ...agent, default_model_id: value })
                          }
                        >
                          <SelectTrigger className="w-full" size="field">
                            <SelectValue
                              placeholder={
                                defaultPlaceholder ??
                                t('agents.form.placeholders.selectDefaultModel')
                              }
                            />
                          </SelectTrigger>
                          <SelectContent>
                            {availableModels
                              .filter((m) => selectedModelIds.has(m.id))
                              .map((m) => (
                                <SelectItem key={m.id} value={m.id}>
                                  {m.display_name}
                                </SelectItem>
                              ))}
                          </SelectContent>
                        </Select>
                      </FormField>
                    </div>
                  )}
                </div>
              </Card>
              <Card variant="subtle" padding="lg" className="gap-5">
                <SectionHeader
                  title={t('agents.form.sections.starters')}
                  description={t('agents.form.starters.description')}
                />
                <DraftedField {...draftedProps('starters')}>
                  <StartersFields
                    starters={agent.starters ?? []}
                    onChange={(starters) =>
                      setAgent((prev) => ({ ...prev, starters }))
                    }
                  />
                </DraftedField>
              </Card>
              <Card variant="subtle" padding="lg" className="gap-5">
                {/* The heading wraps the toggle: a button's children are
              presentational, so a heading inside it is lost to screen readers.
              The card's gap-5 sits inside the body, so it folds away with it. */}
                <div>
                  <h2>
                    <CollapsibleTrigger
                      look="section"
                      open={isAdvancedSectionExpanded}
                      onOpenChange={setIsAdvancedSectionExpanded}
                      controls={advancedSectionId}
                    >
                      {t('agents.form.sections.advanced')}
                    </CollapsibleTrigger>
                  </h2>
                  <Collapsible
                    open={isAdvancedSectionExpanded}
                    id={advancedSectionId}
                  >
                    <div className="pt-5">
                      <FormField
                        labelSurface="background"
                        label={t('agents.form.advanced.jsonSchema')}
                        hint={t('agents.form.advanced.jsonSchemaDescription')}
                      >
                        <Textarea
                          value={jsonSchemaText}
                          onChange={(e) =>
                            validateAndSetJsonSchema(e.target.value)
                          }
                          placeholder={`{
"type": "object",
"properties": {
  "name": {"type": "string"},
  "email": {"type": "string"}
},
"required": ["name", "email"],
"additionalProperties": false
}`}
                          rows={9}
                          className="font-mono"
                        />
                      </FormField>
                      {jsonSchemaText.trim() !== '' && (
                        <StatusTag
                          level={jsonSchemaValid ? 'success' : 'danger'}
                          label={
                            jsonSchemaValid
                              ? t('agents.form.advanced.validJson')
                              : t('agents.form.advanced.invalidJson')
                          }
                        />
                      )}
                      <SettingRows className="mt-6">
                        <ContextLimitRows
                          contextLimit={agent.config?.context_window_limit}
                          historyLimit={agent.config?.history_token_limit}
                          window={modelWindow}
                          disabled={!canEditPolicy}
                          onContextLimitChange={(limit) =>
                            setAgent((prev) => ({
                              ...prev,
                              config: {
                                ...(prev.config ?? {}),
                                context_window_limit: limit,
                              },
                            }))
                          }
                          onHistoryLimitChange={(limit) =>
                            setAgent((prev) => ({
                              ...prev,
                              config: {
                                ...(prev.config ?? {}),
                                history_token_limit: limit,
                              },
                            }))
                          }
                        />
                        {turnLimitsShown && (
                          <TurnLimitRows
                            values={{
                              max_tool_rounds: agent.config?.max_tool_rounds,
                              turn_deadline_seconds:
                                agent.config?.turn_deadline_seconds,
                              max_search_calls: agent.config?.max_search_calls,
                            }}
                            defaults={turnLimitDefaults}
                            disabled={!canEditPolicy}
                            onChange={(key, limit) =>
                              setAgent((prev) => ({
                                ...prev,
                                config: {
                                  ...(prev.config ?? {}),
                                  [key]: limit,
                                },
                              }))
                            }
                          />
                        )}
                        {/* The model that searches, for a turn that runs in
                            tool rounds, as the limits above. */}
                        {turnLimitsShown && (
                          <SearchModelRow
                            value={searchModelId}
                            groups={pickableModels([
                              searchModelId,
                              baseline?.config.search_model,
                            ])}
                            missingLabel={searchModelMissingLabel}
                            disabled={!canEditPolicy}
                            onChange={setSearchModel}
                          />
                        )}
                        <DraftedSettingRow
                          label={t('agents.form.advanced.tokenLimiting')}
                          description={t(
                            'agents.form.advanced.tokenLimitingDescription',
                          )}
                          htmlFor={tokenLimitSwitchId}
                          drafted={limitRowDrafted('token')}
                          onUndo={() => drafted.undo('limits')}
                          // The row's badge marks the switch and the number
                          // together, and undoes both.
                          after={
                            <Input
                              type="number"
                              min="0"
                              value={agent.token_limit || ''}
                              onChange={(e) =>
                                setAgent({
                                  ...agent,
                                  token_limit: e.target.value
                                    ? parseInt(e.target.value)
                                    : undefined,
                                })
                              }
                              disabled={
                                !agent.limited_token_mode || !canEditPolicy
                              }
                              placeholder={t(
                                'agents.form.placeholders.enterTokenLimit',
                              )}
                              aria-label={t('agents.form.advanced.tokenLimit')}
                            />
                          }
                        >
                          <Switch
                            id={tokenLimitSwitchId}
                            checked={agent.limited_token_mode}
                            disabled={!canEditPolicy}
                            onCheckedChange={(checked) => {
                              setAgent({
                                ...agent,
                                limited_token_mode: checked,
                                limited_request_mode: checked
                                  ? false
                                  : agent.limited_request_mode,
                              });
                            }}
                          />
                        </DraftedSettingRow>
                        <DraftedSettingRow
                          label={t('agents.form.advanced.requestLimiting')}
                          description={t(
                            'agents.form.advanced.requestLimitingDescription',
                          )}
                          htmlFor={requestLimitSwitchId}
                          drafted={limitRowDrafted('request')}
                          onUndo={() => drafted.undo('limits')}
                          // The row's badge marks the switch and the number
                          // together, and undoes both.
                          after={
                            <Input
                              type="number"
                              min="0"
                              value={agent.request_limit || ''}
                              onChange={(e) =>
                                setAgent({
                                  ...agent,
                                  request_limit: e.target.value
                                    ? parseInt(e.target.value)
                                    : undefined,
                                })
                              }
                              disabled={
                                !agent.limited_request_mode || !canEditPolicy
                              }
                              placeholder={t(
                                'agents.form.placeholders.enterRequestLimit',
                              )}
                              aria-label={t(
                                'agents.form.advanced.requestLimit',
                              )}
                            />
                          }
                        >
                          <Switch
                            id={requestLimitSwitchId}
                            checked={agent.limited_request_mode}
                            disabled={!canEditPolicy}
                            onCheckedChange={(checked) => {
                              setAgent({
                                ...agent,
                                limited_request_mode: checked,
                                limited_token_mode: checked
                                  ? false
                                  : agent.limited_token_mode,
                              });
                            }}
                          />
                        </DraftedSettingRow>
                        <AllowedOriginsSetting
                          config={agent.config}
                          disabled={!canEditPolicy}
                          onChange={(origins) =>
                            setAgent({
                              ...agent,
                              config: { ...(agent.config ?? {}), ...origins },
                            })
                          }
                        />
                        <SettingRow
                          label={t('agents.form.advanced.systemPromptOverride')}
                          description={t(
                            'agents.form.advanced.systemPromptOverrideDescription',
                          )}
                          htmlFor={promptOverrideSwitchId}
                        >
                          <Switch
                            id={promptOverrideSwitchId}
                            checked={agent.allow_system_prompt_override}
                            onCheckedChange={(checked) =>
                              setAgent({
                                ...agent,
                                allow_system_prompt_override: checked,
                              })
                            }
                          />
                        </SettingRow>
                        {offersUnattendedApprovals(agent.agent_type) && (
                          <UnattendedApprovalsRow
                            value={agent.config?.unattended_approvals}
                            workspace={approvalsWorkspace}
                            disabled={!canEditPolicy}
                            onChange={(next) =>
                              setAgent((prev) => ({
                                ...prev,
                                config: {
                                  ...(prev.config ?? {}),
                                  unattended_approvals: next,
                                },
                              }))
                            }
                          />
                        )}
                      </SettingRows>
                    </div>
                  </Collapsible>
                </div>
              </Card>
              <div className="contents" data-publish-blocker="guardrails">
                <GuardrailsSection
                  value={agent.config?.guardrails}
                  token={token}
                  // Guardrails are policy (`edit_policy`): editors and the owner
                  // change them; anyone else sees them read-only.
                  disabled={!canEditPolicy}
                  drafted={drafted.isDrafted('guardrails')}
                  onUndo={() => drafted.undo('guardrails')}
                  onChange={(guardrails) =>
                    setAgent({
                      ...agent,
                      config: { ...(agent.config ?? {}), guardrails },
                    })
                  }
                />
              </div>
              <AnalyticsSection
                value={agent.config?.analytics}
                token={token}
                savedEnabled={
                  analyticsOf(initialAgentRef.current?.config?.analytics)
                    .enabled
                }
                agentId={agent.id || undefined}
                available={analyticsAvailability.enabled}
                maxTopics={analyticsAvailability.maxTopics}
                maxOverlapping={analyticsAvailability.maxOverlapping}
                // Not policy: anyone who can save the agent changes it.
                disabled={!canSubmit}
                drafted={drafted.isDrafted('analytics')}
                onUndo={() => drafted.undo('analytics')}
                openSignal={insightsOpenSignal}
                onChange={(analytics) =>
                  setAgent((prev) => ({
                    ...prev,
                    config: { ...(prev.config ?? {}), analytics },
                  }))
                }
              />
              {/* Room for the phone's step strip under the last section. */}
              {showStepStrip && <div aria-hidden="true" className="h-20" />}
            </div>
            {showStepStrip && build.step && (
              <BuildStepStrip
                title={t('drafter.agent.build.check', {
                  step: stepName(build.step),
                  interpolation: { escapeValue: false },
                })}
                line={progressLabel}
                nextLabel={
                  build.nextStep
                    ? t('drafter.agent.build.nextShort')
                    : t('drafter.agent.build.finish')
                }
                onOpen={() => setDrafterOpen(true)}
                // In the open sheet the turn shows it runs, and its
                // questions, an error or the done message land in view; a
                // turn that ends on a proposal steps aside again.
                onNext={() => {
                  setDrafterOpen(true);
                  goNext();
                }}
              />
            )}
          </div>
          {promptView.dialog}
          {sponsoredSave.modal}
          {agentMenu.modals}
          <AgentDetailsModal
            agent={agent}
            mode={effectiveMode}
            modalState={agentDetails}
            setModalState={(state) => {
              setAgentDetails(state);
              if (state === 'INACTIVE') setDetailsOnApiWrites(false);
            }}
            openApiWrites={detailsOnApiWrites}
            onKeyRegenerated={(key) => setAgent((prev) => ({ ...prev, key }))}
            onConfigChange={(config, updatedAt) => {
              // The allowlist is saved already: record it on the saved snapshot
              // too, and keep any unsaved form edits to the rest of the config.
              // The save moved the stamp the next save sends.
              if (initialAgentRef.current)
                initialAgentRef.current = {
                  ...initialAgentRef.current,
                  config,
                  updated_at: updatedAt ?? initialAgentRef.current.updated_at,
                };
              markSaved((base) => ({
                ...base,
                config: {
                  ...base.config,
                  api_write_allowlist: config.api_write_allowlist,
                },
              }));
              setAgent((prev) => ({
                ...prev,
                updated_at: updatedAt ?? prev.updated_at,
                config: {
                  ...(prev.config ?? {}),
                  api_write_allowlist: config.api_write_allowlist,
                },
              }));
            }}
            getSavedConfig={
              mode === 'new'
                ? readCreatedConfig
                : () => initialAgentRef.current?.config ?? agent.config
            }
          />
          <AgentPreviewSheet
            open={previewOpen}
            onOpenChange={setPreviewOpen}
            title={t('agents.form.sections.preview')}
            description={`${agentDisplayName} · ${
              isPublished
                ? t('agents.form.preview.savedVersion')
                : t('agents.card.draft')
            }`}
            running={previewStatus === 'loading'}
            actions={
              isPublished ? (
                <Button
                  place="row"
                  type="button"
                  variant="ghost-muted"
                  onClick={() => dispatch(resetPreview())}
                >
                  <SquarePen />
                  {t('newChat')}
                </Button>
              ) : undefined
            }
          >
            {isPublished ? (
              <div className="flex min-h-0 flex-1 flex-col">
                {effectiveMode === 'edit' && hasChanges && (
                  <div className="px-4 pt-4">
                    <Alert variant="info" role="note">
                      <AlertDescription>
                        {t('agents.form.preview.unsavedChanges')}
                      </AlertDescription>
                    </Alert>
                  </div>
                )}
                <div className="relative min-h-0 flex-1">
                  <AgentPreview />
                </div>
              </div>
            ) : (
              <div className="flex flex-1 items-center justify-center px-6">
                <EmptyState
                  size="sm"
                  illustration="none"
                  title={t('agents.form.preview.publishTitle')}
                  description={t('agents.form.preview.publishDescription')}
                  action={
                    mayPublish ? (
                      <Button
                        place="row"
                        type="button"
                        disabled={!isPublishable}
                        loading={publishLoading}
                        onClick={() => void saveAgent('published')}
                      >
                        {t('agents.form.buttons.publish')}
                      </Button>
                    ) : undefined
                  }
                />
              </div>
            )}
          </AgentPreviewSheet>
        </SectionShell>
      </div>
      {drafterEnabled && (
        <DraftPanel
          open={drafterOpen}
          onOpenChange={setDrafterOpen}
          session={panelSession}
          onStartOver={startDrafterOver}
          onSkipQuestions={skipQuestions}
          modelName={drafterConfig?.model?.display_name ?? null}
          announceProposal={proposals.announce}
          intro={doneOnly ? '' : drafterIntro}
          placeholder={
            buildable
              ? t('drafter.agent.build.describePlaceholder')
              : promptViewOpen
                ? t('drafter.agent.prompt.changePlaceholder')
                : build.guided && !build.done
                  ? t('drafter.agent.build.changePlaceholder')
                  : undefined
          }
          progress={progress}
          before={
            foldedSteps || doneLine ? (
              <>
                {foldedSteps}
                {doneLine}
              </>
            ) : undefined
          }
          suggestions={doneOnly ? [] : drafterSuggestions}
          suggestionGroups={doneOnly ? undefined : drafterSuggestionGroups}
          notice={
            doneOnly ? undefined : buildable ? browseTemplates : drafterNotice
          }
          reads={insightsShown ? 'insights' : undefined}
          insightsDays={agentGaps?.days || undefined}
          renderProposal={renderAgentProposal}
          continueAction={continueAction}
          after={drawerAfter}
          onNavigate={leaveGuard.onNavigate()}
        />
      )}
      {HAS_MORE_STARTERS && (
        <Modal
          open={templatesOpen}
          onOpenChange={setTemplatesOpen}
          size="xl"
          title={t('drafter.templates.title')}
          description={t('drafter.templates.description', {
            count: DRAFTER_STARTERS.length,
            formatted: formatCount(DRAFTER_STARTERS.length),
          })}
        >
          <TemplatePicker
            asks
            onPick={(starter) => {
              setTemplatesOpen(false);
              startFrom(starter);
            }}
          />
        </Modal>
      )}
    </div>
  );
}
