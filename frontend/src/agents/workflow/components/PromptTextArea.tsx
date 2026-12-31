import { Braces, Plus } from 'lucide-react';
import {
  type ComponentProps,
  type ReactNode,
  useCallback,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Edge, Node } from 'reactflow';

import { Button } from '@/components/ui/button';
import {
  Command,
  CommandEmpty,
  CommandGroup,
  CommandInput,
  CommandItem,
  CommandList,
} from '@/components/ui/command';
import { FormField, useFormFieldControl } from '@/components/ui/form-field';
import { cn, fieldFrame } from '@/lib/utils';
import {
  Popover,
  PopoverAnchor,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';

import {
  ASK_PERSON_RECORD_KEYS,
  normalizeAskPersonConfig,
} from '../askPersonConfig';

export interface WorkflowVariable {
  label: string;
  templatePath: string;
  section: string;
  // True when the variable resolves to artifact reference(s) at run time
  // (uploaded input_documents, code-node outputs) rather than plain LLM/state
  // TEXT. Only artifact-bearing variables may be picked as node Documents;
  // selecting a text output there makes the engine append the literal variable
  // name and the node hard-fails. Heuristic keyed on the producing node type.
  producesArtifact?: boolean;
}

/** The section of the variables every prompt gets (System variables). */
const GLOBAL_CONTEXT_SECTION = 'Global context';

const GLOBAL_CONTEXT_VARIABLES: WorkflowVariable[] = [
  {
    label: 'source.content',
    templatePath: 'source.content',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'source.summaries',
    templatePath: 'source.summaries',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'source.documents',
    templatePath: 'source.documents',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'source.count',
    templatePath: 'source.count',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.date',
    templatePath: 'system.date',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.time',
    templatePath: 'system.time',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.local_date',
    templatePath: 'system.local_date',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.local_time',
    templatePath: 'system.local_time',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.timezone',
    templatePath: 'system.timezone',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.timestamp',
    templatePath: 'system.timestamp',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.request_id',
    templatePath: 'system.request_id',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'system.user_id',
    templatePath: 'system.user_id',
    section: GLOBAL_CONTEXT_SECTION,
  },
  {
    label: 'artifacts.artifact(id)',
    templatePath: 'artifacts.artifact(id)',
    section: GLOBAL_CONTEXT_SECTION,
  },
];

const GLOBAL_CONTEXT_PATHS = new Set(
  GLOBAL_CONTEXT_VARIABLES.map((variable) => variable.templatePath),
);

/**
 * Whether a variable is one every prompt gets (System variables), told by
 * its path: a step's outputs are named by the step's title, which can read
 * as their section.
 *
 * Args:
 *   variable: A variable from `extractUpstreamVariables`.
 *
 * Returns:
 *   True for a built-in global variable.
 */
export function isGlobalContextVariable(variable: WorkflowVariable): boolean {
  return GLOBAL_CONTEXT_PATHS.has(variable.templatePath);
}

function toAgentTemplatePath(variableName: string): string {
  const trimmed = variableName.trim();
  if (!trimmed) return 'agent';

  if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(trimmed)) {
    return `agent.${trimmed}`;
  }

  const escaped = trimmed.replace(/\\/g, '\\\\').replace(/'/g, "\\'");
  return `agent['${escaped}']`;
}

function getUpstreamNodeIds(nodeId: string, edges: Edge[]): Set<string> {
  const upstream = new Set<string>();
  const queue = [nodeId];

  while (queue.length > 0) {
    const current = queue.shift()!;
    for (const edge of edges) {
      if (edge.target === current && !upstream.has(edge.source)) {
        upstream.add(edge.source);
        queue.push(edge.source);
      }
    }
  }

  return upstream;
}

export function extractUpstreamVariables(
  nodes: Node[],
  edges: Edge[],
  selectedNodeId: string,
): WorkflowVariable[] {
  const variables: WorkflowVariable[] = [
    {
      label: 'agent.query',
      templatePath: 'agent.query',
      section: 'Workflow input',
    },
    {
      label: 'agent.chat_history',
      templatePath: 'agent.chat_history',
      section: 'Workflow input',
    },
    {
      label: 'agent.input_documents',
      templatePath: 'agent.input_documents',
      section: 'Workflow input',
      // Uploaded documents are artifact references.
      producesArtifact: true,
    },
    ...GLOBAL_CONTEXT_VARIABLES,
  ];
  const seen = new Set(variables.map((variable) => variable.templatePath));
  const upstreamIds = getUpstreamNodeIds(selectedNodeId, edges);
  // A node inside a loop also sees everything before the loop, and the item.
  const loop = nodes.find(
    (node) =>
      node.id === nodes.find((n) => n.id === selectedNodeId)?.parentNode,
  );
  if (loop) {
    getUpstreamNodeIds(loop.id, edges).forEach((id) => upstreamIds.add(id));
    const itemVariable =
      String(loop.data?.config?.item_variable || '').trim() || 'item';
    const templatePath = toAgentTemplatePath(itemVariable);
    seen.add(templatePath);
    variables.push({
      label: templatePath,
      templatePath,
      section: loop.data.title || loop.data.label || 'Loop',
    });
  }

  const pushNodeOutput = (
    node: Node,
    outputName: string,
    sectionFallback: string,
    producesArtifact: boolean,
  ) => {
    const templatePath = toAgentTemplatePath(outputName);
    if (seen.has(templatePath)) return;
    seen.add(templatePath);
    variables.push({
      label: templatePath,
      templatePath,
      section: node.data.title || node.data.label || sectionFallback,
      producesArtifact,
    });
  };

  for (const node of nodes) {
    if (!upstreamIds.has(node.id)) continue;

    if (node.type === 'loop') {
      pushNodeOutput(node, `node_${node.id}_output`, 'Loop', false);
      const outputVariable = String(
        node.data?.config?.output_variable || '',
      ).trim();
      if (outputVariable) pushNodeOutput(node, outputVariable, 'Loop', false);
    }

    if (node.type === 'agent' || node.type === 'code') {
      // Agent and code nodes both expose `node_<id>_output` and an optional
      // `output_variable`, but only code-node outputs resolve to artifact
      // references in the engine — agent outputs are LLM TEXT. So both feed the
      // prompt-variable popover, while only code outputs are offered as
      // Documents (see toDocumentVariableOptions / producesArtifact).
      const producesArtifact = node.type === 'code';
      const sectionFallback = node.type === 'code' ? 'Code' : 'Agent';
      pushNodeOutput(
        node,
        `node_${node.id}_output`,
        sectionFallback,
        producesArtifact,
      );

      const outputVariable = String(
        node.data?.config?.output_variable || '',
      ).trim();
      if (outputVariable) {
        pushNodeOutput(node, outputVariable, sectionFallback, producesArtifact);
      }
    }

    if (node.type === 'condition' && node.data?.config?.mode === 'ai') {
      // The decision: `{ reason, branch }`.
      pushNodeOutput(node, `node_${node.id}_output`, 'AI decision', false);
      const outputVariable = String(
        node.data?.config?.output_variable || '',
      ).trim();
      if (outputVariable) {
        pushNodeOutput(node, outputVariable, 'AI decision', false);
      }
    }

    if (node.type === 'ask_person') {
      // The answer is a record: offer it whole, then its answer, comment,
      // who answered and each field.
      const config = normalizeAskPersonConfig(node.data?.config);
      const outputVariable = config.output_variable.trim();
      const saved = outputVariable || `node_${node.id}_output`;
      pushNodeOutput(node, `node_${node.id}_output`, 'Ask a Person', false);
      if (outputVariable)
        pushNodeOutput(node, outputVariable, 'Ask a Person', false);
      const parts = [
        ...ASK_PERSON_RECORD_KEYS,
        ...config.fields.map((field) => field.key).filter(Boolean),
      ];
      parts.forEach((part) => {
        const templatePath = `${toAgentTemplatePath(saved)}.${part}`;
        if (seen.has(templatePath)) return;
        seen.add(templatePath);
        variables.push({
          label: templatePath,
          templatePath,
          section: node.data.title || node.data.label || 'Ask a Person',
        });
      });
    }

    if (node.type === 'state') {
      const operations = node.data?.config?.operations;
      if (!Array.isArray(operations)) continue;

      for (const operation of operations) {
        const targetVariable = String(operation?.target_variable || '').trim();
        if (!targetVariable) continue;

        const templatePath = toAgentTemplatePath(targetVariable);
        if (seen.has(templatePath)) continue;

        seen.add(templatePath);
        variables.push({
          label: templatePath,
          templatePath,
          section: node.data.title || node.data.label || 'Set State',
        });
      }
    }
  }

  return variables;
}

// Built-in section names (and the unnamed-node fallbacks) shown translated;
// a node's own title is a value and shows as written.
const SECTION_LABEL_KEYS: Record<string, string> = {
  [GLOBAL_CONTEXT_SECTION]: 'agents.workflow.variables.globalContext',
  'Workflow input': 'agents.workflow.variables.workflowInput',
  Agent: 'agents.workflow.nodes.agent',
  Code: 'agents.workflow.nodes.code',
  Loop: 'agents.workflow.nodes.loop',
  'Ask a Person': 'agents.workflow.nodes.askPerson',
  'Set State': 'agents.workflow.nodes.setState',
  'AI decision': 'agents.workflow.nodes.aiDecision',
};

/**
 * A variable section's heading: a built-in one translated, a node's own
 * title as written.
 *
 * Args:
 *   t: The translate function.
 *   section: The variable's `section`.
 *
 * Returns:
 *   The heading to show.
 */
export function variableSectionLabel(
  t: (key: string) => string,
  section: string,
): string {
  return SECTION_LABEL_KEYS[section] ? t(SECTION_LABEL_KEYS[section]) : section;
}

function groupBySection(
  vars: WorkflowVariable[],
): Map<string, WorkflowVariable[]> {
  const groups = new Map<string, WorkflowVariable[]>();
  for (const v of vars) {
    const list = groups.get(v.section) ?? [];
    list.push(v);
    groups.set(v.section, list);
  }
  return groups;
}

/**
 * The bare textarea, wired to the FormField around it (its hint's
 * aria-describedby) like ui/Textarea; outside one its props pass as-is.
 */
function FieldTextarea(props: ComponentProps<'textarea'>) {
  return <textarea {...useFormFieldControl(props)} />;
}

function HighlightedOverlay({ text }: { text: string }) {
  const parts = text.split(/(\{\{[^}]*\}\})/g);
  return (
    <>
      {parts.map((part, i) =>
        /^\{\{[^}]*\}\}$/.test(part) ? (
          <span key={i} className="text-primary font-medium">
            {part}
          </span>
        ) : (
          <span key={i} className="text-foreground">
            {part}
          </span>
        ),
      )}
    </>
  );
}

function VariableListWithSearch({
  variables,
  onSelect,
  commandRef,
}: {
  variables: WorkflowVariable[];
  onSelect: (templatePath: string) => void;
  /** The Command root, so the textarea can forward arrow keys and Enter. */
  commandRef?: React.Ref<HTMLDivElement>;
}) {
  const { t } = useTranslation();
  const [search, setSearch] = useState('');

  // Our own substring match (label or path), in the list's order; cmdk's
  // fuzzy filter would also re-sort the rows.
  const filtered = useMemo(
    () =>
      variables.filter((v) =>
        `${v.label} ${v.templatePath}`
          .toLowerCase()
          .includes(search.toLowerCase()),
      ),
    [variables, search],
  );

  const grouped = useMemo(() => groupBySection(filtered), [filtered]);

  return (
    <Command ref={commandRef} shouldFilter={false}>
      <CommandInput
        value={search}
        onValueChange={setSearch}
        placeholder={t('agents.workflow.variables.searchPlaceholder')}
      />
      <CommandList className="max-h-48">
        <CommandEmpty>{t('agents.workflow.variables.empty')}</CommandEmpty>
        {Array.from(grouped.entries()).map(([section, vars]) => (
          <CommandGroup
            key={section}
            heading={variableSectionLabel(t, section)}
          >
            {vars.map((v) => (
              <CommandItem
                key={`${section}-${v.templatePath}`}
                value={`${section}-${v.templatePath}`}
                // Keep focus where it is (the textarea, for the "{{" menu).
                onMouseDown={(e) => e.preventDefault()}
                onSelect={() => onSelect(v.templatePath)}
              >
                <Braces className="text-primary" />
                <span className="truncate font-medium">{v.label}</span>
              </CommandItem>
            ))}
          </CommandGroup>
        ))}
      </CommandList>
    </Command>
  );
}

// Keys the "{{" menu takes while focus stays in the textarea.
const MENU_KEYS = new Set(['ArrowDown', 'ArrowUp', 'Home', 'End', 'Enter']);

interface PromptTextAreaProps {
  value: string;
  onChange: (value: string) => void;
  nodes: Node[];
  edges: Edge[];
  selectedNodeId: string;
  placeholder?: string;
  rows?: number;
  label?: string;
  /** Surface behind the field, for the floating label's notch. */
  labelSurface?: 'card' | 'background' | 'muted';
  /** The field's name when it has no `label` (a picker above names it). */
  ariaLabel?: string;
  /** A muted line under the field (with a `label`). */
  hint?: string;
  /** Grow with the text from `rows` up, then scroll (max-h-96). */
  grow?: boolean;
  /** Beside Add context, at the row's end ("Save as prompt"). */
  actions?: ReactNode;
}

export default function PromptTextArea({
  value,
  onChange,
  nodes,
  edges,
  selectedNodeId,
  placeholder,
  rows = 4,
  label,
  labelSurface = 'card',
  ariaLabel,
  hint,
  grow = false,
  actions,
}: PromptTextAreaProps) {
  const { t } = useTranslation();
  const textareaId = useId();
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const overlayRef = useRef<HTMLDivElement>(null);
  const [showDropdown, setShowDropdown] = useState(false);
  const [filterText, setFilterText] = useState('');
  const [cursorInsertPos, setCursorInsertPos] = useState<number | null>(null);
  const [contextOpen, setContextOpen] = useState(false);
  const mentionCommandRef = useRef<HTMLDivElement>(null);

  // Grow with the text: `rows` sets the floor, max-h-96 the ceiling.
  useLayoutEffect(() => {
    const textarea = textareaRef.current;
    if (!grow || !textarea) return;
    textarea.style.height = 'auto';
    if (textarea.scrollHeight > 0)
      textarea.style.height = `${textarea.scrollHeight}px`;
  }, [grow, value]);

  const variables = useMemo(
    () => extractUpstreamVariables(nodes, edges, selectedNodeId),
    [nodes, edges, selectedNodeId],
  );
  const filtered = useMemo(
    () =>
      variables.filter((v) =>
        `${v.label} ${v.templatePath}`
          .toLowerCase()
          .includes(filterText.toLowerCase()),
      ),
    [variables, filterText],
  );

  const menuOpen = showDropdown && filtered.length > 0;

  const checkForTrigger = useCallback(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;

    const cursorPos = textarea.selectionStart;
    const textBeforeCursor = value.slice(0, cursorPos);
    const triggerMatch = textBeforeCursor.match(
      /\{\{\s*([A-Za-z0-9_.[\]'"]*)$/,
    );

    if (triggerMatch) {
      setFilterText(triggerMatch[1].trim());
      setCursorInsertPos(cursorPos);
      setShowDropdown(true);
    } else {
      setShowDropdown(false);
    }
  }, [value]);

  const insertVariable = useCallback(
    (templatePath: string) => {
      if (cursorInsertPos === null) return;

      const textBeforeCursor = value.slice(0, cursorInsertPos);
      const triggerMatch = textBeforeCursor.match(
        /\{\{\s*([A-Za-z0-9_.[\]'"]*)$/,
      );
      if (!triggerMatch) return;

      const startPos = cursorInsertPos - triggerMatch[0].length;
      const insertion = `{{ ${templatePath} }}`;
      const newValue =
        value.slice(0, startPos) + insertion + value.slice(cursorInsertPos);

      onChange(newValue);
      setShowDropdown(false);

      requestAnimationFrame(() => {
        const newCursorPos = startPos + insertion.length;
        textareaRef.current?.setSelectionRange(newCursorPos, newCursorPos);
        textareaRef.current?.focus();
      });
    },
    [value, cursorInsertPos, onChange],
  );

  const insertVariableFromButton = useCallback(
    (templatePath: string) => {
      const textarea = textareaRef.current;
      const cursorPos = textarea?.selectionStart ?? value.length;
      const insertion = `{{ ${templatePath} }}`;
      const newValue =
        value.slice(0, cursorPos) + insertion + value.slice(cursorPos);

      onChange(newValue);
      setContextOpen(false);

      requestAnimationFrame(() => {
        const newCursorPos = cursorPos + insertion.length;
        textareaRef.current?.setSelectionRange(newCursorPos, newCursorPos);
        textareaRef.current?.focus();
      });
    },
    [value, onChange],
  );

  // The mention menu opens under the field and leaves focus in the textarea,
  // so typing keeps filtering it.
  const field = (
    <PopoverAnchor asChild>
      {/* Textarea's frame (radius, border, fill and ring) drawn around both
          layers, focus-within; the textarea inside draws none of its own. */}
      <div
        className={cn(
          fieldFrame,
          'focus-within:border-ring focus-within:ring-ring/50 relative rounded-md bg-transparent focus-within:ring-3',
        )}
      >
        <div
          ref={overlayRef}
          aria-hidden
          className="pointer-events-none absolute inset-0 overflow-hidden rounded-md border border-transparent px-3 py-2 text-sm wrap-break-word whitespace-pre-wrap"
        >
          {value ? (
            <HighlightedOverlay text={value} />
          ) : (
            // Under a floating label the example waits for focus, like
            // ui/Textarea, so it doesn't collide with the resting label.
            <span
              className={
                label
                  ? 'text-muted-foreground invisible group-focus-within/float:visible'
                  : 'text-muted-foreground'
              }
            >
              {placeholder}
            </span>
          )}
        </div>

        <FieldTextarea
          id={textareaId}
          ref={textareaRef}
          value={value}
          onChange={(e) => {
            onChange(e.target.value);
            setTimeout(checkForTrigger, 0);
          }}
          onKeyUp={checkForTrigger}
          onKeyDown={(e) => {
            if (!menuOpen) return;
            if (e.key === 'Escape') {
              e.preventDefault();
              e.stopPropagation();
              setShowDropdown(false);
            } else if (MENU_KEYS.has(e.key) && !e.nativeEvent.isComposing) {
              // Walk and pick in the menu; cmdk listens on its root.
              e.preventDefault();
              mentionCommandRef.current?.dispatchEvent(
                new KeyboardEvent('keydown', { key: e.key, bubbles: true }),
              );
            }
          }}
          onScroll={() => {
            if (overlayRef.current && textareaRef.current) {
              overlayRef.current.scrollTop = textareaRef.current.scrollTop;
            }
          }}
          // The same padding as the overlay, so both scroll as far and the
          // drawn text stays on the caret's line at the end of a long message.
          className={cn(
            'caret-foreground relative w-full rounded-md bg-transparent px-3 py-2 text-sm text-transparent outline-none',
            grow && 'max-h-96 resize-none',
          )}
          rows={rows}
          aria-label={label ? undefined : ariaLabel}
          placeholder={placeholder}
          spellCheck={false}
        />
      </div>
    </PopoverAnchor>
  );

  // A standalone link under the field: nothing sits inside it.
  const addContext = (
    <Popover open={contextOpen} onOpenChange={setContextOpen}>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="link"
          size="inline"
          className="self-start"
        >
          <Plus className="size-4" />
          {t('agents.workflow.variables.addContext')}
        </Button>
      </PopoverTrigger>
      <PopoverContent
        align="start"
        className="w-60 p-0"
        onOpenAutoFocus={(e) => e.preventDefault()}
      >
        <VariableListWithSearch
          variables={variables}
          onSelect={insertVariableFromButton}
        />
      </PopoverContent>
    </Popover>
  );

  return (
    <Popover
      open={menuOpen}
      onOpenChange={(open) => {
        if (!open) setShowDropdown(false);
      }}
    >
      <div className="flex flex-col gap-1.5">
        {label ? (
          <FormField
            label={label}
            id={textareaId}
            labelSurface={labelSurface}
            hint={hint}
          >
            {field}
          </FormField>
        ) : (
          field
        )}
        {actions ? (
          <div className="flex flex-wrap items-center justify-between gap-2">
            {addContext}
            {actions}
          </div>
        ) : (
          addContext
        )}
      </div>
      <PopoverContent
        align="start"
        className="w-64 p-0"
        onOpenAutoFocus={(e) => e.preventDefault()}
        onInteractOutside={(e) => {
          if (textareaRef.current?.contains(e.target as HTMLElement)) {
            e.preventDefault();
          }
        }}
      >
        <VariableListWithSearch
          variables={filtered}
          onSelect={insertVariable}
          commandRef={mentionCommandRef}
        />
      </PopoverContent>
    </Popover>
  );
}
