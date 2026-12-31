import { GitBranch, Sparkles } from 'lucide-react';
import { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { Handle, NodeProps, Position } from 'reactflow';

import { cn } from '@/lib/utils';

import { ConditionCase, type ConditionMode } from '../../types/workflow';
import { nodeToneClass } from '../nodeTones';
import { handleTop, nodeHeight, ROW_HEIGHT } from './branchRows';

type ConditionNodeData = {
  label?: string;
  title?: string;
  config?: {
    mode?: ConditionMode;
    cases?: ConditionCase[];
  };
};

const ConditionNode = ({ data, selected }: NodeProps<ConditionNodeData>) => {
  const { t } = useTranslation();
  const title =
    data.title || data.label || t('agents.workflow.nodes.condition');
  const cases = data.config?.cases || [];
  // The cases and Else; drawn at least two rows tall.
  const height = nodeHeight(cases.length + 1, 2);
  const isAi = data.config?.mode === 'ai';
  const Icon = isAi ? Sparkles : GitBranch;
  const subtitle = isAi
    ? t('agents.workflow.nodes.aiDecision')
    : data.config?.mode === 'advanced'
      ? t('agents.workflow.builder.modeAdvanced')
      : t('agents.workflow.builder.modeSimple');

  return (
    <div
      className={cn(
        'bg-card relative rounded-2xl border shadow-md transition',
        selected
          ? 'border-primary ring-ring/50 ring-3'
          : 'border-border hover:shadow-lg',
      )}
      style={{ minWidth: 180, maxWidth: 220, height }}
    >
      <Handle
        type="target"
        position={Position.Left}
        isConnectable
        className="hover:bg-primary/90! border-card! bg-muted-foreground! top-1/2! -left-1! h-3! w-3! rounded-full! border-2! transition-colors!"
      />

      <div className="flex items-center gap-3 px-3 py-2">
        <div
          className={cn(
            'flex size-9 shrink-0 items-center justify-center rounded-full',
            nodeToneClass('condition'),
          )}
        >
          <Icon className="size-3.5" />
        </div>
        <div className="min-w-0 flex-1 pr-2">
          <div
            className="text-foreground truncate text-sm font-semibold"
            title={title}
          >
            {title}
          </div>
          <div
            className="text-muted-foreground truncate text-xs"
            title={subtitle}
          >
            {subtitle}
          </div>
        </div>
      </div>

      <div className="flex flex-col px-3">
        {cases.map((c, i) => (
          <div
            key={c.sourceHandle}
            className="flex items-center gap-1"
            style={{ height: ROW_HEIGHT }}
          >
            <span className="text-muted-foreground shrink-0 text-xs font-medium">
              {isAi
                ? t('agents.workflow.nodes.branch', { index: i + 1 })
                : i === 0
                  ? t('agents.workflow.nodes.if')
                  : t('agents.workflow.nodes.elseIf')}
            </span>
            {c.name && (
              <span
                className="text-muted-foreground truncate text-xs"
                title={c.name}
              >
                {c.name}
              </span>
            )}
          </div>
        ))}
        <div className="flex items-center gap-1" style={{ height: ROW_HEIGHT }}>
          <span className="text-muted-foreground text-xs font-medium">
            {t('agents.workflow.nodes.else')}
          </span>
        </div>
      </div>

      {cases.map((c, i) => (
        <Handle
          key={c.sourceHandle}
          type="source"
          position={Position.Right}
          id={c.sourceHandle}
          isConnectable
          style={{ top: handleTop(i) }}
          className="hover:bg-primary/90! border-card! bg-warning! -right-1! h-3! w-3! rounded-full! border-2! transition-colors"
        />
      ))}
      <Handle
        type="source"
        position={Position.Right}
        id="else"
        isConnectable
        style={{ top: handleTop(cases.length) }}
        className="hover:bg-primary/90! border-card! bg-muted-foreground! -right-1! h-3! w-3! rounded-full! border-2! transition-colors!"
      />
    </div>
  );
};

export default memo(ConditionNode);
