import {
  BookOpen,
  Bot,
  FileText,
  Flag,
  type LucideIcon,
  PencilLine,
  Play,
  StickyNote,
  TriangleAlert,
  Wrench,
} from 'lucide-react';
import { memo, useContext } from 'react';
import { useTranslation } from 'react-i18next';

import { cn } from '@/lib/utils';

import {
  liveResourceCount,
  WorkflowDeletedResourcesContext,
} from '../nodeResources';
import { nodeToneClass } from '../nodeTones';
import { stepPromptLabel, WorkflowPromptNamesContext } from '../stepPrompt';
import { useModelDisplayName } from '../WorkflowModelsContext';
import AskPersonNode from './AskPersonNode';
import { BaseNode } from './BaseNode';
import OutputVariableLine from './OutputVariableLine';
import CodeNode from './CodeNode';
import ConditionNode from './ConditionNode';
import LoopNode from './LoopNode';
import SetStateNode from './SetStateNode';

export const StartNode = memo(function StartNode({
  selected,
}: {
  selected: boolean;
}) {
  const { t } = useTranslation();
  return (
    <BaseNode
      title={t('agents.workflow.nodes.start')}
      type="start"
      selected={selected}
      handles={{ target: false, source: true }}
      icon={<Play className="size-4" />}
    >
      <div className="text-muted-foreground text-xs">
        {t('agents.workflow.nodes.startHint')}
      </div>
    </BaseNode>
  );
});

export const EndNode = memo(function EndNode({
  selected,
}: {
  selected: boolean;
}) {
  const { t } = useTranslation();
  return (
    <BaseNode
      title={t('agents.workflow.nodes.end')}
      type="end"
      selected={selected}
      handles={{ target: true, source: false }}
      icon={<Flag className="size-4" />}
    >
      <div className="text-muted-foreground text-xs">
        {t('agents.workflow.nodes.endHint')}
      </div>
    </BaseNode>
  );
});

export const AgentNode = memo(function AgentNode({
  data,
  selected,
}: {
  data: {
    title?: string;
    label?: string;
    config?: {
      agent_type?: string;
      model_id?: string | null;
      prompt_id?: string | null;
      system_prompt?: string | null;
      prompt_template?: string;
      output_variable?: string;
      sources?: string[];
      folders?: string[];
      tools?: string[];
    };
  };
  selected: boolean;
}) {
  const { t } = useTranslation();
  const title = data.title || data.label || t('agents.workflow.nodes.agent');
  const config = data.config || {};
  const selectedName = useModelDisplayName(config.model_id ?? undefined);
  const modelName =
    config.model_id === null
      ? t('modals.importAgent.inheritModel')
      : selectedName;
  const promptNames = useContext(WorkflowPromptNamesContext);
  const deleted = useContext(WorkflowDeletedResourcesContext);
  // What tells two steps apart: the saved prompt's name, or that the step
  // writes its own (a graph saved without the key runs the default text;
  // a null one, which the API keeps, runs nothing), named as the panel's
  // picker names it. A step with neither can't be published, so the card
  // says so.
  const ownText = config.system_prompt;
  const prompt = config.prompt_id
    ? {
        label: stepPromptLabel(t, config.prompt_id, promptNames),
        Icon: FileText,
      }
    : ownText === undefined || (typeof ownText === 'string' && ownText.trim())
      ? {
          label: t('agents.workflow.builder.promptWritten'),
          Icon: PencilLine,
        }
      : {
          label: t('agents.workflow.nodes.noPrompt'),
          Icon: TriangleAlert,
          iconClass: 'text-warning',
        };
  // A deleted tool or source stays on the step until it is taken off, but
  // doesn't run, so it isn't counted.
  const knowledge =
    liveResourceCount(config.sources, deleted.source) +
    (config.folders?.length ?? 0);
  const tools = liveResourceCount(config.tools, deleted.tool);
  return (
    <BaseNode
      title={title}
      type="agent"
      selected={selected}
      icon={<Bot className="size-4" />}
    >
      <div className="flex flex-col gap-1">
        <div
          data-slot="agent-node-line"
          className="flex min-w-0 items-center gap-1"
          title={prompt.label}
        >
          <prompt.Icon
            className={cn('size-3 shrink-0', prompt.iconClass)}
            aria-hidden="true"
          />
          <span className="truncate">{prompt.label}</span>
        </div>
        {(modelName || knowledge > 0 || tools > 0) && (
          <div
            data-slot="agent-node-line"
            className="flex min-w-0 items-center gap-2"
          >
            {modelName && (
              <span className="truncate" title={modelName}>
                {modelName}
              </span>
            )}
            {knowledge > 0 && (
              <NodeCount
                slot="agent-node-knowledge"
                icon={BookOpen}
                count={knowledge}
                label={t('agents.workflow.nodes.knowledgeCount', {
                  count: knowledge,
                })}
              />
            )}
            {tools > 0 && (
              <NodeCount
                slot="agent-node-tools"
                icon={Wrench}
                count={tools}
                label={t('agents.workflow.nodes.toolsCount', { count: tools })}
              />
            )}
          </div>
        )}
        {config.output_variable && (
          <OutputVariableLine variable={config.output_variable} />
        )}
      </div>
    </BaseNode>
  );
});

/**
 * A count on a node's meta line: an icon and the number, named in full for
 * the tooltip and screen readers ("2 tools").
 */
function NodeCount({
  slot,
  icon: Icon,
  count,
  label,
}: {
  slot: string;
  icon: LucideIcon;
  count: number;
  label: string;
}) {
  return (
    <span
      data-slot={slot}
      className="inline-flex shrink-0 items-center gap-0.5"
      title={label}
    >
      <Icon className="size-3" aria-hidden="true" />
      <span aria-hidden="true">{count}</span>
      <span className="sr-only">{label}</span>
    </span>
  );
}

export const NoteNode = memo(function NoteNode({
  data,
  selected,
}: {
  data: { title?: string; label?: string; content?: string };
  selected: boolean;
}) {
  const { t } = useTranslation();
  const title = data.title || data.label || t('agents.workflow.nodes.note');
  const maxContentLength = 120;
  const displayContent =
    data.content && data.content.length > maxContentLength
      ? `${data.content.substring(0, maxContentLength)}...`
      : data.content;

  return (
    <div
      className={cn(
        // Opaque tint: the card colour underneath, the warning wash painted
        // over it as a flat gradient, so the canvas grid doesn't show through.
        'bg-card from-warning/10 to-warning/10 max-w-[250px] rounded-3xl border bg-linear-to-b px-5 py-3 shadow-md transition',
        selected
          ? 'border-warning ring-warning/50 ring-3'
          : 'border-warning/50 hover:shadow-lg',
      )}
    >
      <div className="flex items-start gap-3">
        <div
          className={cn(
            'flex size-10 shrink-0 items-center justify-center rounded-full',
            nodeToneClass('note'),
          )}
        >
          <StickyNote className="size-4.5" />
        </div>
        <div className="min-w-0 flex-1">
          <div
            className="text-foreground truncate text-sm font-semibold"
            title={title}
          >
            {title}
          </div>
          {displayContent && (
            <div
              className="text-muted-foreground mt-1 text-xs wrap-break-word italic"
              title={data.content}
            >
              {displayContent}
            </div>
          )}
        </div>
      </div>
    </div>
  );
});

export { SetStateNode };
export { ConditionNode };
export { CodeNode };
export { LoopNode };
export { AskPersonNode };
