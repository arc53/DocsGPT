import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import { Alert, AlertDescription } from '@/components/ui/alert';
import { Avatar } from '@/components/ui/avatar';
import { Card } from '@/components/ui/card';
import { Combobox, type ComboboxOption } from '@/components/ui/combobox';
import { EmptyState } from '@/components/ui/empty-state';
import { SectionHeader } from '@/components/ui/section-header';

import userService from '../../../api/services/userService';
import { useSourceFolderTree } from '../../../components/folders/useKnowledgeFolderPicker';
import {
  type ItemWorkspace,
  usePickerScope,
} from '../../../components/pickerScope';
import ConfirmationModal from '../../../modals/ConfirmationModal';
import type { Prompt } from '../../../models/misc';
import type { Model } from '../../../models/types';
import {
  selectAgents,
  selectPrompts,
  selectSourceDocs,
  selectToken,
  setAgents,
} from '../../../preferences/preferenceSlice';
import { isWorkflowNodeToolVisible } from '../../../utils/toolUtils';
import { captureWorkspace } from '../../../workspace/requestWorkspace';
import type { WorkspaceState } from '../../../workspace/workspaceSlice';
import type { Agent } from '../../types';
import {
  type AgentCopy,
  agentPromptId,
  agentSourceIds,
  canStartFrom,
  isBlankAgentStep,
  stepConfigFromAgent,
} from '../copyFromAgent';
import { NO_ESCAPE, type UserTool } from '../workflowHelpers';

type StartFromAgentProps = {
  /** The step's config. */
  config: Record<string, unknown>;
  /** The node menu's Copy from agent… asked for the picker. */
  requested: boolean;
  onRequestedChange: (requested: boolean) => void;
  /** The tools the step's Tools picker offers. */
  availableTools: UserTool[];
  /** The models a step can run, hidden ones included: a copy keeps the agent's. */
  availableModels: Model[];
  /** Where the workflow lives: agents of another workspace aren't offered. */
  holderWorkspace?: ItemWorkspace;
  /**
   * Put the copy on the step: the config fields, and the JSON schema as
   * its field shows it (empty for none).
   */
  onCopy: (patch: Record<string, unknown>, schemaText: string) => void;
};

const NO_PROMPTS: Prompt[] = [];

// The agent's own type names its row; an agent saved without one is Classic.
const LABELLED_AGENT_TYPES = new Set([
  'classic',
  'react',
  'agentic',
  'research',
]);

/**
 * "Start from an agent" on an AI Agent step: a box at the top of a new
 * step's panel (or of any step's, from its menu's Copy from agent…) with a
 * picker of the caller's agents. Picking one copies its prompt (by
 * reference), knowledge, tools, agent type, model and JSON schema onto the
 * step, as values: changing the agent later doesn't change the step. A step
 * that has settings asks before they are replaced, and what couldn't be
 * copied (a prompt or items the caller can't use here) is said after.
 */
export default function StartFromAgent({
  config,
  requested,
  onRequestedChange,
  availableTools,
  availableModels,
  holderWorkspace,
  onCopy,
}: StartFromAgentProps) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const agents = useSelector(selectAgents);
  const prompts = useSelector(selectPrompts) ?? NO_PROMPTS;
  const storedDocs = useSelector(selectSourceDocs);
  const { tree: folderTree } = useSourceFolderTree();
  const pickerScope = usePickerScope(holderWorkspace);

  const blank = isBlankAgentStep(config);
  const shown = blank || requested;
  const [open, setOpen] = useState(false);
  const [pending, setPending] = useState<{
    agent: Agent;
    copy: AgentCopy;
  } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const boxRef = useRef<HTMLDivElement>(null);

  // The menu's Copy from agent… opens the picker where the box is.
  useEffect(() => {
    if (!requested) return;
    setOpen(true);
    boxRef.current?.scrollIntoView?.({ block: 'nearest' });
  }, [requested]);

  // The list is read once, by whichever page needs it first. A failed read
  // says so under the picker, with Retry, rather than "no agents". Both the
  // read and its failure hold for one workspace: after a switch the new
  // workspace's list loads.
  const epoch = useSelector(
    (state: { workspace: WorkspaceState }) => state.workspace.epoch,
  );
  const loading = useRef<number | null>(null);
  const [failedEpoch, setFailedEpoch] = useState<number | null>(null);
  const loadFailed = failedEpoch === epoch;
  useEffect(() => {
    if (!shown || agents !== null || loading.current === epoch || loadFailed)
      return;
    loading.current = epoch;
    const workspace = captureWorkspace();
    userService
      .getAgents(token)
      .then((response: Response) => {
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        return response.json();
      })
      .then((data: unknown) => {
        if (!workspace.isCurrent()) return;
        if (!Array.isArray(data)) throw new Error('Unexpected agents response');
        dispatch(setAgents(data as Agent[]));
      })
      .catch((error: unknown) => {
        console.error(error);
        if (workspace.isCurrent()) setFailedEpoch(epoch);
      })
      .finally(() => {
        if (loading.current === epoch) loading.current = null;
      });
  }, [shown, agents, token, dispatch, epoch, loadFailed]);
  // Another page may read the list after a failure here; then it shows.
  const agentsLoading = agents === null && !loadFailed;
  const agentsFailed = agents === null && loadFailed;

  // What the step's own pickers offer the caller.
  const pickerPrompts = useMemo(
    () => pickerScope.scope(prompts),
    [pickerScope, prompts],
  );
  const lists = useMemo(
    () => ({
      promptIds: new Set(pickerPrompts.map((prompt) => prompt.id)),
      sourceIds: new Set(
        pickerScope
          .scope(storedDocs ?? [])
          .map((doc) => doc.id)
          .filter((id): id is string => Boolean(id)),
      ),
      folderIds: new Set(
        pickerScope.holderElsewhere ? [] : [...folderTree.byId.keys()],
      ),
      toolIds: new Set(
        pickerScope
          .scope(availableTools)
          .filter(isWorkflowNodeToolVisible)
          .map((tool) => tool.id),
      ),
      models: availableModels,
    }),
    [
      pickerPrompts,
      pickerScope,
      storedDocs,
      folderTree,
      availableTools,
      availableModels,
    ],
  );

  const offered = useMemo(
    () => pickerScope.scope(agents ?? []).filter(canStartFrom),
    [pickerScope, agents],
  );
  // Each row names the agent's own type, then what it would copy: prompt,
  // knowledge and tools.
  const options: ComboboxOption[] = offered.map((agent) => {
    const promptId = agentPromptId(agent);
    const promptName = prompts.find((prompt) => prompt.id === promptId)?.name;
    const knowledge =
      agentSourceIds(agent).length + (agent.folders?.length ?? 0);
    const tools = agent.tools?.length ?? 0;
    return {
      value: agent.id as string,
      label: agent.name,
      description: [
        t(
          `agents.form.agentTypes.${
            LABELLED_AGENT_TYPES.has(agent.agent_type)
              ? agent.agent_type
              : 'classic'
          }`,
        ),
        promptName,
        knowledge > 0
          ? t('agents.workflow.builder.fromAgent.sources', {
              count: knowledge,
            })
          : null,
        tools > 0
          ? t('agents.workflow.builder.fromAgent.tools', { count: tools })
          : null,
      ]
        .filter(Boolean)
        .join(' · '),
      leading: (
        <Avatar
          src={agent.image}
          alt=""
          size="xs"
          shape="circle"
          imgClassName="size-6 object-contain"
        />
      ),
    };
  });

  const apply = (agent: Agent, copy: AgentCopy) => {
    onCopy(copy.patch, copy.schemaText);
    const lines = [
      copy.promptKept
        ? t('agents.workflow.builder.fromAgent.promptKept', {
            ...NO_ESCAPE,
            name: agent.name,
          })
        : null,
      copy.leftOut > 0
        ? t('agents.workflow.builder.fromAgent.leftOut', {
            ...NO_ESCAPE,
            name: agent.name,
            count: copy.leftOut,
          })
        : null,
    ].filter(Boolean);
    setNotice(lines.length > 0 ? lines.join(' ') : null);
  };

  const pick = (agentId: string) => {
    const agent = offered.find((item) => item.id === agentId);
    if (!agent) return;
    onRequestedChange(false);
    const copy = stepConfigFromAgent(agent, lists);
    if (blank) apply(agent, copy);
    else setPending({ agent, copy });
  };

  return (
    <>
      {shown && (
        <Card
          ref={boxRef}
          variant="subtle"
          padding="default"
          data-slot="start-from-agent"
        >
          <SectionHeader
            as="h3"
            size="xs"
            title={t('agents.workflow.builder.fromAgent.title')}
            description={t('agents.workflow.builder.fromAgent.description')}
          />
          <Combobox
            mode="add"
            aria-label={t('agents.workflow.builder.fromAgent.title')}
            options={options}
            onValueChange={pick}
            placeholder={t('agents.workflow.builder.fromAgent.placeholder')}
            searchPlaceholder={t('agents.workflow.builder.fromAgent.search')}
            emptyText={
              agentsLoading
                ? t('loading')
                : t('agents.workflow.builder.fromAgent.empty')
            }
            open={open}
            onOpenChange={(next) => {
              setOpen(next);
              // Closed without a pick: the box goes back to how the step is.
              if (!next && requested) onRequestedChange(false);
            }}
            mobileSheet
          />
          {agentsFailed && (
            <EmptyState
              size="xs"
              tone="destructive"
              illustration="none"
              title={t('agents.workflow.builder.fromAgent.loadError')}
              onRetry={() => setFailedEpoch(null)}
            />
          )}
        </Card>
      )}
      {notice && (
        <Alert variant="warning" onClose={() => setNotice(null)}>
          <AlertDescription>{notice}</AlertDescription>
        </Alert>
      )}
      <ConfirmationModal
        message={t('agents.workflow.builder.fromAgent.confirmTitle', {
          ...NO_ESCAPE,
          name: pending?.agent.name ?? '',
        })}
        description={t('agents.workflow.builder.fromAgent.confirmDescription')}
        modalState={pending ? 'ACTIVE' : 'INACTIVE'}
        setModalState={(state) => {
          if (state !== 'ACTIVE') setPending(null);
        }}
        submitLabel={t('agents.workflow.builder.fromAgent.confirmSubmit')}
        handleSubmit={() => {
          if (pending) apply(pending.agent, pending.copy);
          setPending(null);
        }}
        handleCancel={() => setPending(null)}
      />
    </>
  );
}
