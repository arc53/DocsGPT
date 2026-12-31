import { ACTIONS } from '@/components/ui/actions';
import {
  type MouseEvent,
  type MutableRefObject,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';
import { type Edge, type Node } from 'reactflow';

import { Alert, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { Collapsible, CollapsibleTrigger } from '@/components/ui/collapsible';
import { FormField } from '@/components/ui/form-field';
import { Input } from '@/components/ui/input';
import { MultiSelectTrigger } from '@/components/ui/multi-select';
import { SectionHeader } from '@/components/ui/section-header';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { SettingRow, SettingRows } from '@/components/ui/setting-row';
import { Switch } from '@/components/ui/switch';
import { Textarea } from '@/components/ui/textarea';

import {
  loadConnectors,
  selectConnections,
  selectConnectorCatalog,
} from '../../../connectors/connectorsSlice';
import type { Prompt } from '../../../models/misc';
import {
  selectPrompts,
  selectSourceDocs,
  selectToken,
} from '../../../preferences/preferenceSlice';
import { PromptPicker } from '../../../prompts/PromptPicker';
import { PRESET_PROMPT_IDS } from '../../../prompts/promptAccess';
import type { PickerPrompt } from '../../../prompts/promptPickerGroups';
import { PromptView } from '../../../prompts/PromptView';
import { templateBroken } from '../../../prompts/promptTemplate';
import { usePromptView } from '../../../prompts/usePromptView';
import { usedByLabels } from '../../../settings/UsedByAgents';
import { selectCanCreateHere } from '../../../settings/workspaceAccess';
import { agentUseCount, usageWithout } from '../../../utils/resourceUsage';
import type { AppDispatch } from '../../../store';
import {
  type FolderRefDetail,
  pickedFolderLabel,
  pickedFolders,
  pickedFoldersHint,
  stoppedFolderLines,
  unlistedFolderRow,
} from '../../../components/folders/pickedFolders';
import { useSourceFolderTree } from '../../../components/folders/useKnowledgeFolderPicker';
import {
  holderFolderOf,
  type ItemWorkspace,
  usePickerScope,
} from '../../../components/pickerScope';
import type { Connection } from '../../../connectors/types';
import type { LeaveTo } from '../../../hooks/useLeaveGuard';
import KnowledgePicker from '../../components/KnowledgePicker';
import ToolsPicker from '../../components/ToolsPicker';
import { useAttachAddedTools } from '../../hooks/useAttachAddedTools';
import {
  type ApprovalToolInfo,
  toolNeedsApproval,
} from '../../schedules/toolApproval';
import {
  getToolDisplayName,
  isWorkflowNodeToolVisible,
} from '../../../utils/toolUtils';
import { isUuid } from '../../../utils/wireGuards';
import type { RetryConfig } from '../../types/workflow';
import NodeDocumentsControl from '../components/NodeDocumentsControl';
import NodeRetryControl from '../components/NodeRetryControl';
import PromptTextArea, {
  extractUpstreamVariables,
  isGlobalContextVariable,
  variableSectionLabel,
} from '../components/PromptTextArea';
import StreamOutputField from '../components/StreamOutputField';
import {
  DEFAULT_FILE_PASSING,
  FILE_PASSING_OPTIONS,
  FilePassing,
  normalizeFilePassing,
} from '../documentConfig';
import {
  DEFAULT_STREAM_OUTPUT,
  normalizeStreamOutput,
} from '../streamOutputConfig';
import { effectiveRetry } from '../retryConfig';
import { promptNameMap, stepPromptLabel } from '../stepPrompt';
import { NO_ESCAPE, schemaErrorText, type UserTool } from '../workflowHelpers';
import { type NodePanelBodyProps } from './types';
import { useStepPromptView } from './useStepPromptView';

import { groupModels, offeredModels } from '../../../models/modelGroups';
import type { Model } from '../../../models/types';

interface AgentPanelProps extends NodePanelBodyProps {
  nodes: Node[];
  edges: Edge[];
  availableModels: Model[];
  /** The custom models are the workflow owner's (a team editor's picker). */
  modelsFromOwner?: boolean;
  availableTools: UserTool[];
  /**
   * Names of the tools and sources the workflow's nodes reference, whoever
   * owns them: a selected one missing from the caller's own options (the
   * owner's private tool) still gets an option, so it can be removed.
   */
  attachedTools?: { id: string; label: string; name?: string }[];
  attachedSources?: { id: string; label: string }[];
  /**
   * The knowledge folders the workflow's nodes reference
   * (`ref_details.folders`): a teammate's or a deleted one still gets a
   * remove-only row.
   */
  attachedFolders?: FolderRefDetail[];
  /** Upstream file variables the agent can read. */
  documentOptions: { value: string; label: string }[];
  /** The structured-output schema as typed. */
  jsonSchemaText: string;
  /** The schema's validation fragment, or null. */
  jsonSchemaError: string | null;
  /** False when the picked model can't return structured output. */
  modelSupportsStructuredOutput: boolean;
  onJsonSchemaChange: (text: string) => void;
  /** The workflow's retry defaults, which an unset retry field inherits. */
  retryDefaults?: RetryConfig | null;
  /**
   * Reloads the builder's tool list and returns it, so a tool added from the
   * Tools picker's footer can go on the node.
   */
  onReloadTools: () => Promise<UserTool[]>;
  /**
   * A picker footer's Go to link, after the picker closes: the builder
   * prevents it and asks first while the workflow has unsaved changes.
   */
  onNavigateAway?: (event: MouseEvent<HTMLAnchorElement>) => void;
  /**
   * Leaves for a page from a dialog opened here (Add tool's Browse all, the
   * API tool editor, Try it in chat): the builder asks first while the
   * workflow has unsaved changes.
   */
  onLeaveTo?: LeaveTo;
  /** Signs a broken connection behind the caller's tools in again. */
  onReconnect?: (connection: Connection, mcpToolId?: string) => void;
  /**
   * Where the workflow lives: its pickers list nothing of another
   * workspace's (until the page follows it there). Left out for a new one.
   */
  holderWorkspace?: ItemWorkspace;
  /** The workflow's folder: the pickers list what is filed there first. */
  holderFolderId?: string | null;
  /**
   * Names of the prompts the workflow's steps run (`ref_details.prompts`):
   * a teammate's one the caller's list doesn't hold still reads by name.
   */
  attachedPrompts?: { id: string; label: string }[];
  /** "Added by …" for a prompt that runs with an editor's access, else null. */
  promptAddedBy?: (promptId: string) => string | null;
  /**
   * The step's prompt view opened or closed: the panel widens for it and
   * its title field steps aside.
   */
  onPromptViewChange?: (open: boolean) => void;
  /**
   * The step's prompt view holds unsaved text, or no longer does. The text
   * isn't in the graph, so the builder's own exits (its header, a reload)
   * ask for it this way.
   */
  onPromptDirtyChange?: (dirty: boolean) => void;
  /**
   * Filled while the panel shows: the builder calls it before it closes the
   * panel or opens another node, and it calls `then` once the step's prompt
   * view is left (at once, or after unsaved text has its answer).
   */
  leaveRef?: MutableRefObject<NodeLeave | null>;
  /**
   * The open workflow's agent id (none while it is unsaved): a saved
   * prompt's warning names only what else uses it.
   */
  agentId?: string;
}

/** Leaves the step's prompt view, then goes on to `then`; never when the user stays. */
export type NodeLeave = (then: () => void) => void;

/** A picked id added when missing, removed when present. */
const toggled = (ids: string[], id: string): string[] =>
  ids.includes(id) ? ids.filter((item) => item !== id) : [...ids, id];

const SCHEMA_PLACEHOLDER = `{
  "type": "object",
  "properties": {
    "summary": { "type": "string" }
  },
  "required": ["summary"]
}`;

/**
 * Whether any advanced setting (documents, file passing, structured output,
 * retries) differs from its default, so the disclosure opens on its own.
 *
 * Args:
 *   config: The agent node's config.
 *   jsonSchemaText: The schema as typed.
 *   jsonSchemaError: The schema's validation fragment, or null.
 *
 * Returns:
 *   True when the advanced settings should start open.
 */
export function hasAdvancedAgentSettings(
  config: Record<string, unknown> | undefined,
  jsonSchemaText: string,
  jsonSchemaError: string | null,
): boolean {
  const inputDocuments = config?.input_documents;
  return (
    (Array.isArray(inputDocuments) && inputDocuments.length > 0) ||
    normalizeFilePassing(config?.file_passing) !== DEFAULT_FILE_PASSING ||
    normalizeStreamOutput(config?.stream_output) !== DEFAULT_STREAM_OUTPUT ||
    (config?.json_schema !== undefined && config?.json_schema !== null) ||
    jsonSchemaText.trim() !== '' ||
    Boolean(jsonSchemaError) ||
    (config?.retry !== undefined && config?.retry !== null)
  );
}

const NO_PROMPTS: Prompt[] = [];

/**
 * Settings for an AI Agent node, laid out like the agent form: Knowledge and
 * behaviour (knowledge, tools, the prompt), Model, then the step's own Input
 * and output (the message it sends, its output), with documents, file
 * passing, structured output and retries under an Advanced settings
 * disclosure. The prompt is a saved one from the Prompts page or the step's
 * own text ("Write a prompt for this agent"), which Save as prompt turns into
 * a saved one; either opens in the prompt view, in place of the settings.
 */
export default function AgentPanel({
  node,
  onUpdate,
  nodes,
  edges,
  availableModels,
  modelsFromOwner = false,
  availableTools,
  attachedTools = [],
  attachedSources = [],
  attachedFolders = [],
  documentOptions,
  jsonSchemaText,
  jsonSchemaError,
  modelSupportsStructuredOutput,
  onJsonSchemaChange,
  retryDefaults = null,
  onReloadTools,
  onNavigateAway,
  onLeaveTo,
  onReconnect,
  holderWorkspace,
  holderFolderId = null,
  attachedPrompts = [],
  promptAddedBy,
  onPromptViewChange,
  onPromptDirtyChange,
  leaveRef,
  agentId,
}: AgentPanelProps) {
  const { t } = useTranslation();
  const streamId = useId();
  const advancedId = useId();
  const config = node.data.config || {};
  const [advancedOpen, setAdvancedOpen] = useState(() =>
    hasAdvancedAgentSettings(config, jsonSchemaText, jsonSchemaError),
  );

  const updateConfig = (patch: Record<string, unknown>) =>
    onUpdate({ config: { ...(node.data.config || {}), ...patch } });

  const dispatch = useDispatch<AppDispatch>();
  const token = useSelector(selectToken);
  const storedDocs = useSelector(selectSourceDocs);
  const connections = useSelector(selectConnections);
  const catalog = useSelector(selectConnectorCatalog);
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [toolsOpen, setToolsOpen] = useState(false);
  // A node saves its sources by id, so a source without one can't be picked.
  const sourceDocs = useMemo(
    () => (storedDocs ?? []).filter((doc) => Boolean(doc.id)),
    [storedDocs],
  );
  const pickedSources: string[] = config.sources || [];
  const pickedFolderIds: string[] = Array.isArray(config.folders)
    ? config.folders
    : [];
  const { tree: folderTree } = useSourceFolderTree();
  // What the pickers list: the current workspace's items only, the
  // workflow's folder first.
  const pickerScope = usePickerScope(holderWorkspace);
  const pickerDocs = useMemo(
    () => pickerScope.scope(sourceDocs),
    [pickerScope, sourceDocs],
  );
  const pickerTools = useMemo(
    () => pickerScope.scope(availableTools),
    [pickerScope, availableTools],
  );
  const holderFolder = pickerScope.holderElsewhere
    ? null
    : holderFolderOf(t, folderTree, holderFolderId, 'workflow');
  const nodeFolders = useMemo(
    () =>
      pickedFolders(folderTree, sourceDocs, pickedFolderIds, attachedFolders),
    [folderTree, sourceDocs, pickedFolderIds, attachedFolders],
  );
  const pickedTools: string[] = config.tools || [];

  // An upload finishes after its dialog closes, maybe after the node did:
  // its source goes on this node only while the panel still shows it.
  const latest = useRef({ node, onUpdate });
  const mounted = useRef(false);
  useEffect(() => {
    latest.current = { node, onUpdate };
  });
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const attachUploadedSource = (nodeId: string, sourceId?: string) => {
    if (!sourceId || !mounted.current) return;
    const { node: current, onUpdate: update } = latest.current;
    if (current.id !== nodeId) return;
    const currentConfig = current.data.config || {};
    const sources: string[] = currentConfig.sources || [];
    if (sources.includes(sourceId)) return;
    update({ config: { ...currentConfig, sources: [...sources, sourceId] } });
  };
  // A tool made from the Tools footer's Add tool goes on the node it was
  // added from, once the reloaded list holds it, while the panel shows it.
  const attachCreated = useAttachAddedTools(onReloadTools);
  const attachToolsCreated = (nodeId: string, toolIds: string[]) =>
    attachCreated(toolIds, (created) => {
      const { node: current, onUpdate: update } = latest.current;
      if (current.id !== nodeId) return;
      const currentConfig = current.data.config || {};
      const nodeTools: string[] = currentConfig.tools || [];
      const added = created
        .map((tool) => tool.id)
        .filter((id) => !nodeTools.includes(id));
      if (added.length === 0) return;
      update({ config: { ...currentConfig, tools: [...nodeTools, ...added] } });
    });

  // The rows name the caller's connections and the catalog's services.
  const openPicker = (setOpen: (open: boolean) => void) => (next: boolean) => {
    setOpen(next);
    if (next) dispatch(loadConnectors({ token }));
  };

  const modelGroups = groupModels(
    offeredModels(availableModels, [config.model_id]),
  );
  const modelMissing =
    !!config.model_id &&
    !availableModels.some((model) => model.id === config.model_id);
  // The open workspace's list says nothing about the custom models of a
  // workflow that lives in another one, unless the owner's came with it.
  const modelUnlisted =
    modelMissing &&
    pickerScope.holderElsewhere &&
    !modelsFromOwner &&
    isUuid(config.model_id);
  const modelUnavailable = modelMissing && !modelUnlisted;
  const modelSelection =
    config.model_id === null
      ? 'inherit'
      : config.model_id && !modelMissing
        ? `model:${config.model_id}`
        : '';
  const builtinModels = modelGroups.builtin;
  // Custom models are the person's own: none for a workflow that lives in
  // another workspace than the list.
  const userModels = pickerScope.holderElsewhere ? [] : modelGroups.user;
  // A team's models from the list are the workspace's; the owner's
  // (`modelsFromOwner`) are the workflow's team's wherever it is shown.
  const teamModels =
    pickerScope.holderElsewhere && !modelsFromOwner ? [] : modelGroups.team;
  const schemaInvalid = jsonSchemaText.trim() !== '' && jsonSchemaError;
  // Marks a row only in the list; its chip keeps the plain name.
  const attachedDescription = t('agents.form.sponsors.addedByOther');
  // The attached tools picked on this node the caller can't list.
  const attachedOnNode = useMemo(
    () =>
      attachedTools
        .filter((tool) => pickedTools.includes(tool.id))
        .map((tool) => ({
          id: tool.id,
          name: tool.name ?? '',
          display_name: tool.label,
        })),
    [attachedTools, pickedTools],
  );

  // The trigger's chips, in the order they were picked.
  const sourceName = (id: string) =>
    sourceDocs.find((doc) => doc.id === id)?.name ||
    attachedSources.find((item) => item.id === id)?.label ||
    id;
  const toolName = (id: string) => {
    const tool = availableTools.find((item) => item.id === id);
    return (
      (tool && getToolDisplayName(tool)) ||
      attachedTools.find((item) => item.id === id)?.label ||
      id
    );
  };
  // A step can't wait for an approval yet: the run stops when it calls an
  // action that asks first, so say so before it runs.
  const gatedToolNames = pickedTools
    .map((id) => availableTools.find((item) => item.id === id))
    .filter(
      (tool): tool is UserTool =>
        Boolean(tool) && toolNeedsApproval(tool as ApprovalToolInfo),
    )
    .map((tool) => getToolDisplayName(tool));

  // The step's prompt: a saved one (`prompt_id`), or its own text.
  const prompts = useSelector(selectPrompts) ?? NO_PROMPTS;
  const canCreatePrompt = useSelector(selectCanCreateHere);
  const pickerPrompts = useMemo(
    () => pickerScope.scope(prompts as PickerPrompt[]),
    [pickerScope, prompts],
  );
  const promptPickerId = useId();
  const promptId =
    typeof config.prompt_id === 'string' && config.prompt_id
      ? config.prompt_id
      : null;
  const stepText =
    typeof config.system_prompt === 'string' ? config.system_prompt : '';
  const stepTitle =
    node.data.title || node.data.label || t('agents.workflow.builder.aiAgent');
  // A new prompt is the current workspace's, so none for a workflow that
  // lives in another, or for a role that can't create there.
  const canAddPrompt = canCreatePrompt && !pickerScope.holderElsewhere;
  const promptView = usePromptView({
    prompts,
    returnFocusId: promptPickerId,
    folderId: pickerScope.holderElsewhere ? null : holderFolderId,
    getPickedId: () => latest.current.node.data.config?.prompt_id ?? null,
    // A new prompt (Add prompt, Save as prompt, a copy kept after a
    // conflict over the picked one) goes on the step.
    onSaved: ({ id, created }) => {
      if (!created || !mounted.current) return;
      const { node: current, onUpdate: update } = latest.current;
      update({ config: { ...(current.data.config || {}), prompt_id: id } });
    },
  });
  // The view was opened by Save as prompt (its crumb says so), not by the
  // picker's Add prompt or a prompt's Edit.
  const [savingAs, setSavingAs] = useState(false);
  const openPromptView = (prompt: Prompt) => {
    setSavingAs(false);
    promptView.openPrompt(prompt);
  };
  // The step's own text opens in the prompt view too; its leave dialog
  // names the step.
  const ownPrompt = useStepPromptView({
    text: stepText,
    name: stepTitle,
    onSave: (text) => {
      const { node: current, onUpdate: update } = latest.current;
      update({
        config: { ...(current.data.config || {}), system_prompt: text },
      });
    },
    returnFocusId: promptPickerId,
  });
  const promptViewOpen = promptView.open || ownPrompt.open;
  const promptViewDirty = promptView.dirty || ownPrompt.dirty;
  const reportView = useRef(onPromptViewChange);
  const reportDirty = useRef(onPromptDirtyChange);
  useEffect(() => {
    reportView.current = onPromptViewChange;
    reportDirty.current = onPromptDirtyChange;
  });
  useEffect(() => {
    reportView.current?.(promptViewOpen);
  }, [promptViewOpen]);
  useEffect(() => {
    reportDirty.current?.(promptViewDirty);
  }, [promptViewDirty]);
  useEffect(
    () => () => {
      reportView.current?.(false);
      reportDirty.current?.(false);
    },
    [],
  );
  // Closing the panel or opening another node leaves the prompt view the
  // way its crumb does: unsaved text asks first.
  const latestView = useRef({ saved: promptView, own: ownPrompt });
  useEffect(() => {
    latestView.current = { saved: promptView, own: ownPrompt };
  });
  useEffect(() => {
    if (!leaveRef) return;
    leaveRef.current = (then) => {
      const { saved, own } = latestView.current;
      if (own.open) own.leave(then);
      else if (saved.open) saved.leave(false, then);
      else then();
    };
    return () => {
      leaveRef.current = null;
    };
  }, [leaveRef]);

  // A prompt the caller's list doesn't hold (a teammate's, the owner's
  // private one) reads by its name from the workflow and stays remove-only.
  const preset = promptId !== null && PRESET_PROMPT_IDS.includes(promptId);
  const promptUnlisted =
    promptId !== null &&
    !preset &&
    !pickerPrompts.some((prompt) => prompt.id === promptId);
  // Named as the canvas card names it.
  const promptValueLabel =
    promptId === null
      ? undefined
      : stepPromptLabel(t, promptId, promptNameMap(prompts, attachedPrompts));
  const promptAddedByLine =
    promptId === null
      ? null
      : (promptAddedBy?.(promptId) ??
        (promptUnlisted ? attachedDescription : null));

  if (ownPrompt.open) {
    const draft = ownPrompt.draft;
    // The step's variables (the workflow's input, the steps before it); the
    // global ones are the System variables menu's.
    const workflowVariables = extractUpstreamVariables(nodes, edges, node.id)
      .filter((variable) => !isGlobalContextVariable(variable))
      .map((variable) => ({
        label: variable.label,
        value: variable.templatePath,
        group: variableSectionLabel(t, variable.section),
      }));
    return (
      <>
        <PromptView
          ref={ownPrompt.viewRef}
          parent={{ label: stepTitle, onClick: () => ownPrompt.leave() }}
          label={t('agents.workflow.builder.promptOwnTitle')}
          byline={t('agents.workflow.builder.promptWriteHereDescription')}
          actions={
            <>
              {canAddPrompt && draft.trim() && (
                <Button
                  place="chrome"
                  type="button"
                  variant="outline"
                  // Held on a broken template, as Save is.
                  disabled={templateBroken(draft)}
                  onClick={() => {
                    // The text goes on the step first, so leaving the new
                    // prompt unsaved loses nothing.
                    ownPrompt.save();
                    setSavingAs(true);
                    promptView.addPrompt({ name: stepTitle, content: draft });
                  }}
                >
                  <ACTIONS.saveAsPrompt.icon />
                  {t('agents.workflow.builder.saveAsPrompt')}
                </Button>
              )}
              <Button
                place="chrome"
                type="button"
                disabled={!ownPrompt.canSave}
                onClick={ownPrompt.save}
              >
                {t('modals.prompts.save')}
              </Button>
            </>
          }
          idPrefix={`${node.id}-own-prompt`}
          name=""
          setName={() => undefined}
          withName={false}
          content={draft}
          setContent={ownPrompt.setDraft}
          variables={[
            {
              label: t('agents.workflow.variables.workflowVariables'),
              options: workflowVariables,
            },
          ]}
        />
        {ownPrompt.renderDialog()}
      </>
    );
  }

  if (promptView.open) {
    const target = promptView.detail.target;
    const opened =
      target?.kind === 'edit'
        ? (prompts.find((prompt) => prompt.id === target.prompt.id) ??
          target.prompt)
        : null;
    // Editing here edits the shared prompt: say who else it reaches. The
    // open workflow is left out: the change is made for it.
    const elsewhere = usageWithout(opened?.used_by, agentId);
    const shared =
      opened !== null &&
      !promptView.detail.readOnly &&
      agentUseCount(elsewhere) > 0;
    return (
      <>
        {promptView.render({
          parentLabel: stepTitle,
          label:
            savingAs && target?.kind === 'new'
              ? t('agents.workflow.builder.saveAsPrompt')
              : undefined,
          showUsedBy: !shared,
          idPrefix: `${node.id}-prompt`,
          warning: shared ? (
            <Alert variant="warning">
              <AlertDescription>
                {t('agents.workflow.builder.promptChangesApply', {
                  ...NO_ESCAPE,
                  usage: usedByLabels(t, elsewhere).short,
                })}
              </AlertDescription>
            </Alert>
          ) : null,
        })}
        {promptView.renderDialog()}
      </>
    );
  }

  return (
    <div className="flex flex-col gap-6">
      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.form.sections.knowledge')}
        />
        <FormField
          label={t('agents.workflow.builder.sources')}
          labelSurface="background"
          hint={
            nodeFolders.length > 0
              ? [
                  pickedFoldersHint(t, nodeFolders),
                  ...stoppedFolderLines(t, nodeFolders),
                ]
                  .filter(Boolean)
                  .join(' ')
              : undefined
          }
        >
          {/* The panel is docked beside the canvas, not a dialog, so the
              popover needs no modal (on a phone it is its own sheet). */}
          <KnowledgePicker
            open={sourcesOpen}
            onOpenChange={openPicker(setSourcesOpen)}
            docs={pickerDocs}
            holderFolder={holderFolder}
            foldersOffered={!pickerScope.holderElsewhere}
            pick={{ sources: pickedSources, folders: pickedFolderIds }}
            onPickChange={(next) =>
              updateConfig({ sources: next.sources, folders: next.folders })
            }
            unlistedFolder={(id) => {
              const folder = nodeFolders.find((item) => item.id === id);
              return folder
                ? unlistedFolderRow(t, folder)
                : { label: t('folders.picker.deletedFolder') };
            }}
            connections={connections}
            unlistedLabel={(id) =>
              attachedSources.find((item) => item.id === id)?.label || id
            }
            unlistedLine={() => attachedDescription}
            onNavigate={(event) => onNavigateAway?.(event)}
            onUploaded={(sourceId) => attachUploadedSource(node.id, sourceId)}
            onBrowseConnectors={
              onLeaveTo
                ? () => onLeaveTo('/settings/connectors?capability=sync')
                : undefined
            }
            onLeaveTo={onLeaveTo}
            trigger={
              <MultiSelectTrigger
                labels={[
                  ...nodeFolders.map((folder) => pickedFolderLabel(t, folder)),
                  ...pickedSources.map(sourceName),
                ]}
                placeholder={t('agents.form.placeholders.selectSources')}
              />
            }
          />
        </FormField>
        <FormField
          label={t('agents.form.sections.tools')}
          labelSurface="background"
        >
          <ToolsPicker
            open={toolsOpen}
            onOpenChange={openPicker(setToolsOpen)}
            tools={pickerTools}
            holderFolder={holderFolder}
            filter={isWorkflowNodeToolVisible}
            attached={attachedOnNode}
            attachedLine={attachedDescription}
            selectedIds={pickedTools}
            onToggle={(id) => updateConfig({ tools: toggled(pickedTools, id) })}
            connections={connections}
            catalog={catalog}
            onReconnect={onReconnect}
            onNavigate={(event) => onNavigateAway?.(event)}
            onReloadTools={() => void onReloadTools().catch(() => undefined)}
            onToolsCreated={(toolIds) =>
              void attachToolsCreated(node.id, toolIds)
            }
            onLeaveTo={onLeaveTo}
            trigger={
              <MultiSelectTrigger
                labels={pickedTools.map(toolName)}
                placeholder={t('agents.form.placeholders.selectTools')}
              />
            }
          />
        </FormField>
        {gatedToolNames.length > 0 && (
          <Alert variant="warning">
            <AlertDescription>
              {t('agents.workflow.builder.approvalToolWarning', {
                ...NO_ESCAPE,
                tools: gatedToolNames.join(', '),
              })}
            </AlertDescription>
          </Alert>
        )}
        <div className="flex flex-col gap-2">
          <PromptPicker
            id={promptPickerId}
            label={t('agents.form.sections.prompt')}
            titled={false}
            prompts={pickerPrompts}
            value={promptId}
            valueLabel={promptValueLabel}
            unlistedLine={
              promptUnlisted ? (promptAddedByLine ?? undefined) : undefined
            }
            // The first row (the step's own text) opens it to write.
            onChange={(id) => {
              if (id !== null) {
                updateConfig({ prompt_id: id });
                return;
              }
              if (promptId !== null) updateConfig({ prompt_id: null });
              ownPrompt.openView();
            }}
            leadingOption={{
              label: t('agents.workflow.builder.promptWriteHere'),
              description: t(
                'agents.workflow.builder.promptWriteHereDescription',
              ),
              selectedLabel: t('agents.workflow.builder.promptWritten'),
              onOpen: ownPrompt.openView,
              openLabel: t('agents.workflow.builder.promptOwnEdit'),
            }}
            preferredFolder={holderFolder}
            onOpenPrompt={openPromptView}
            onAddPrompt={
              canAddPrompt
                ? () => {
                    setSavingAs(false);
                    promptView.addPrompt();
                  }
                : undefined
            }
            onNavigate={(close) => (event) => {
              close?.();
              onNavigateAway?.(event);
            }}
          />
          {/* Who added a prompt that runs with their access, seen without
              opening the picker, as on the agent form. */}
          {promptAddedByLine && (
            <p className="text-muted-foreground text-xs">{promptAddedByLine}</p>
          )}
        </div>
      </section>

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.form.sections.model')}
        />
        <div className="flex flex-col gap-5">
          <FormField
            label={t('agents.form.sections.agentType')}
            labelSurface="background"
          >
            <Select
              value={config.agent_type || 'classic'}
              onValueChange={(value) => updateConfig({ agent_type: value })}
            >
              <SelectTrigger size="field" className="w-full">
                <SelectValue
                  placeholder={t(
                    'agents.workflow.builder.agentTypePlaceholder',
                  )}
                />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="classic">
                  {t('agents.form.agentTypes.classic')}
                </SelectItem>
                <SelectItem value="research">
                  {t('agents.form.agentTypes.research')}
                </SelectItem>
              </SelectContent>
            </Select>
          </FormField>
          <FormField
            label={t('agents.form.sections.model')}
            labelSurface="background"
            error={
              modelUnavailable
                ? t('agents.workflow.builder.modelUnavailable')
                : undefined
            }
          >
            <Select
              value={modelSelection}
              onValueChange={(value) => {
                if (value === 'inherit') {
                  updateConfig({ model_id: null, llm_name: undefined });
                  return;
                }
                const id = value.slice('model:'.length);
                updateConfig({
                  model_id: id,
                  llm_name:
                    availableModels.find((m) => m.id === id)?.provider || '',
                });
              }}
            >
              <SelectTrigger size="field" className="w-full">
                <SelectValue
                  placeholder={
                    modelUnlisted
                      ? t('agents.form.refusedModels.unlisted', { count: 1 })
                      : modelUnavailable
                        ? config.model_id === 'docsgpt-local'
                          ? t('conversation.models.hostedDocsGPT')
                          : t('agents.form.modelsPopup.unavailableLabel')
                        : t('agents.workflow.builder.modelPlaceholder')
                  }
                />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="inherit">
                  {t('modals.importAgent.inheritModel')}
                </SelectItem>
                {builtinModels.length > 0 && (
                  <SelectGroup>
                    <SelectLabel>
                      {t('settings.customModels.modelsGroup.builtin')}
                    </SelectLabel>
                    {builtinModels.map((model) => (
                      <SelectItem key={model.id} value={`model:${model.id}`}>
                        {model.display_name}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                )}
                {teamModels.length > 0 && (
                  <SelectGroup>
                    <SelectLabel>
                      {t('settings.customModels.team.pickerGroup')}
                    </SelectLabel>
                    {teamModels.map((model) => (
                      <SelectItem key={model.id} value={`model:${model.id}`}>
                        {model.display_name}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                )}
                {userModels.length > 0 && (
                  <SelectGroup>
                    <SelectLabel>
                      {modelsFromOwner
                        ? t('settings.customModels.modelsGroup.owner')
                        : t('settings.customModels.modelsGroup.user')}
                    </SelectLabel>
                    {userModels.map((model) => (
                      <SelectItem key={model.id} value={`model:${model.id}`}>
                        {model.display_name}
                      </SelectItem>
                    ))}
                  </SelectGroup>
                )}
              </SelectContent>
            </Select>
          </FormField>
        </div>
      </section>

      <section className="flex flex-col gap-5">
        <SectionHeader
          as="h3"
          size="xs"
          title={t('agents.workflow.builder.inputOutput')}
        />
        <PromptTextArea
          label={t('agents.workflow.builder.message')}
          labelSurface="background"
          hint={t('agents.workflow.builder.messageHint')}
          value={config.prompt_template || ''}
          onChange={(val) => updateConfig({ prompt_template: val })}
          nodes={nodes}
          edges={edges}
          selectedNodeId={node.id}
          grow
          placeholder={t('agents.workflow.builder.promptTemplatePlaceholder', {
            ...NO_ESCAPE,
            example: '{{ agent.variable }}',
          })}
        />
        <FormField
          label={t('agents.workflow.builder.outputVariable')}
          labelSurface="background"
        >
          <Input
            type="text"
            value={config.output_variable || ''}
            onChange={(e) => updateConfig({ output_variable: e.target.value })}
            placeholder={t('agents.workflow.builder.outputVariablePlaceholder')}
          />
        </FormField>
        <SettingRows>
          <SettingRow
            label={t('agents.workflow.builder.streamToUser')}
            description={t('agents.workflow.builder.streamToUserDescription')}
            htmlFor={streamId}
          >
            <Switch
              id={streamId}
              checked={config.stream_to_user ?? true}
              onCheckedChange={(checked) =>
                updateConfig({ stream_to_user: checked })
              }
            />
          </SettingRow>
        </SettingRows>
      </section>

      {/* The 20px gap sits inside the body, so it folds away with it. */}
      <div className="flex flex-col">
        <CollapsibleTrigger
          open={advancedOpen}
          onOpenChange={setAdvancedOpen}
          controls={advancedId}
        >
          {t('agents.workflow.builder.advancedSettings')}
        </CollapsibleTrigger>
        <Collapsible open={advancedOpen} id={advancedId}>
          <div className="flex flex-col gap-5 pt-5">
            <NodeDocumentsControl
              key={`${node.id}-documents`}
              value={config.input_documents ?? []}
              onChange={(nextInputDocuments) =>
                updateConfig({ input_documents: nextInputDocuments })
              }
              options={documentOptions}
              label={t('agents.workflow.builder.documents')}
              helpText={t('agents.workflow.builder.documentsHint')}
            />
            <FormField
              label={t('agents.workflow.builder.filePassing')}
              hint={t('agents.workflow.builder.filePassingHint')}
              labelSurface="background"
            >
              <Select
                value={normalizeFilePassing(config.file_passing)}
                onValueChange={(value) =>
                  updateConfig({ file_passing: value as FilePassing })
                }
              >
                <SelectTrigger size="field" className="w-full">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {FILE_PASSING_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                      {t(`agents.workflow.filePassing.${option.value}`, {
                        defaultValue: option.label,
                      })}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
            <StreamOutputField
              value={config.stream_output}
              onChange={(value) => updateConfig({ stream_output: value })}
            />
            <FormField
              label={t('agents.workflow.builder.structuredOutput')}
              labelSurface="background"
              hint={
                [
                  !modelSupportsStructuredOutput
                    ? t('agents.workflow.builder.modelNoStructuredOutput')
                    : null,
                  jsonSchemaText.trim() !== '' && !jsonSchemaError
                    ? t('agents.workflow.builder.validSchema')
                    : null,
                ]
                  .filter(Boolean)
                  .join(' ') || undefined
              }
              error={
                schemaInvalid
                  ? t('agents.workflow.builder.invalidSchema', {
                      ...NO_ESCAPE,
                      error: schemaErrorText(t, jsonSchemaError),
                    })
                  : undefined
              }
            >
              <Textarea
                value={jsonSchemaText}
                onChange={(e) => onJsonSchemaChange(e.target.value)}
                className="font-mono"
                rows={4}
                placeholder={SCHEMA_PLACEHOLDER}
              />
            </FormField>
            <NodeRetryControl
              key={`${node.id}-retry`}
              value={config.retry}
              onChange={(retry) => updateConfig({ retry })}
              inherited={effectiveRetry(undefined, retryDefaults)}
              showOn
            />
          </div>
        </Collapsible>
      </div>
    </div>
  );
}
