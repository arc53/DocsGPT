import { UserCheck } from 'lucide-react';
import { memo, useContext } from 'react';
import { useTranslation } from 'react-i18next';
import { Handle, NodeProps, Position } from 'reactflow';

import { cn } from '@/lib/utils';

import {
  askPersonMeta,
  NO_ANSWER_HANDLE,
  normalizeAskPersonConfig,
} from '../askPersonConfig';
import { AskPersonWorkspaceContext } from '../AskPersonWorkspaceContext';
import { nodeToneClass } from '../nodeTones';

type AskPersonNodeData = {
  label?: string;
  title?: string;
  config?: unknown;
};

// The If / Else node's rows, so the two read as one family; wider (270px)
// because a request's title is longer than a branch's.
const NODE_WIDTH = 270;
const ROW_HEIGHT = 18;
const HEADER_HEIGHT = 52;
const PADDING_BOTTOM = 8;

const handleTop = (index: number): string =>
  `${HEADER_HEIGHT + ROW_HEIGHT * index + ROW_HEIGHT / 2}px`;

/**
 * An Ask a Person step on the canvas: the warning tile, the title, who is
 * asked and how long it waits, then one row and one handle per answer and a
 * muted No answer, the way If / Else draws its branches.
 */
const AskPersonNode = ({ data, selected }: NodeProps<AskPersonNodeData>) => {
  const { t } = useTranslation();
  const { personal } = useContext(AskPersonWorkspaceContext);
  const title =
    data.title || data.label || t('agents.workflow.nodes.askPerson');
  const config = normalizeAskPersonConfig(data.config);
  const meta = askPersonMeta(t, config, personal);
  const height =
    HEADER_HEIGHT + (config.answers.length + 1) * ROW_HEIGHT + PADDING_BOTTOM;

  return (
    <div
      className={cn(
        'bg-card relative rounded-2xl border shadow-md transition',
        selected
          ? 'border-primary ring-ring/50 ring-3'
          : 'border-border hover:shadow-lg',
      )}
      style={{ width: NODE_WIDTH, height }}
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
            nodeToneClass('ask_person'),
          )}
        >
          <UserCheck className="size-4" />
        </div>
        <div className="min-w-0 flex-1 pr-2">
          <div
            className="text-foreground truncate text-sm font-semibold"
            title={title}
          >
            {title}
          </div>
          <div className="text-muted-foreground truncate text-xs" title={meta}>
            {meta}
          </div>
        </div>
      </div>

      <div className="flex flex-col px-3">
        {config.answers.map((answer) => (
          <div
            key={answer.sourceHandle}
            className="flex min-w-0 items-center gap-1"
            style={{ height: ROW_HEIGHT }}
          >
            <span
              className="text-warning truncate text-xs font-medium"
              title={answer.label}
            >
              {answer.label}
            </span>
          </div>
        ))}
        <div className="flex items-center gap-1" style={{ height: ROW_HEIGHT }}>
          <span className="text-muted-foreground text-xs font-medium">
            {t('agents.workflow.askPerson.noAnswer')}
          </span>
        </div>
      </div>

      {config.answers.map((answer, index) => (
        <Handle
          key={answer.sourceHandle}
          type="source"
          position={Position.Right}
          id={answer.sourceHandle}
          isConnectable
          style={{ top: handleTop(index) }}
          className="hover:bg-primary/90! border-card! bg-warning! -right-1! h-3! w-3! rounded-full! border-2! transition-colors"
        />
      ))}
      <Handle
        type="source"
        position={Position.Right}
        id={NO_ANSWER_HANDLE}
        isConnectable
        style={{ top: handleTop(config.answers.length) }}
        className="hover:bg-primary/90! border-card! bg-muted-foreground! -right-1! h-3! w-3! rounded-full! border-2! transition-colors!"
      />
    </div>
  );
};

export default memo(AskPersonNode);
