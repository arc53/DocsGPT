import React from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import userService from '../api/services/userService';
import ViewOnlyNotice from '../components/ViewOnlyNotice';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { SectionHeader } from '../components/ui/section-header';
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { Textarea } from '../components/ui/textarea';
import { DraftedField } from '../drafter/DraftedBadge';
import { PromptEditReview } from '../drafter/PromptEditReview';
import type { PromptDecision, PromptReview } from '../drafter/usePromptDrafter';
import { selectToken } from '../preferences/preferenceSlice';
import { UserToolType } from '../settings/types';
import { PromptChecksHint } from './PromptChecksHint';
import { templateBroken } from './promptTemplate';

const variablePattern = /(\{\{\s*[^{}]+\s*\}\}|\{(?!\{)[^{}]+\})/g;

const highlightPromptVariables = (text: string): React.ReactNode[] => {
  if (!text) {
    return ['\u200B'];
  }
  variablePattern.lastIndex = 0;
  const parts: React.ReactNode[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = variablePattern.exec(text)) !== null) {
    const precedingText = text.slice(lastIndex, match.index);
    if (precedingText) {
      parts.push(precedingText);
    }
    parts.push(
      <span key={key++} className="prompt-variable-highlight">
        {match[0]}
      </span>,
    );
    lastIndex = match.index + match[0].length;
  }

  const remainingText = text.slice(lastIndex);
  if (remainingText) {
    parts.push(remainingText);
  }

  return parts.length > 0 ? parts : ['\u200B'];
};

const systemVariableOptionDefinitions = [
  {
    labelKey: 'modals.prompts.systemVariableOptions.sourceContent',
    value: 'source.content',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.sourceSummaries',
    value: 'source.summaries',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.sourceDocuments',
    value: 'source.documents',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.sourceCount',
    value: 'source.count',
  },
  {
    // The built-in prompts' Citations section: a template prompt cites
    // with [n] once it has this (docs: Agents › Prompts › Citations).
    labelKey: 'modals.prompts.systemVariableOptions.citationRules',
    value: 'source.citation_rules',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemDate',
    value: 'system.date',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemTime',
    value: 'system.time',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemLocalDate',
    value: 'system.local_date',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemLocalTime',
    value: 'system.local_time',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemTimezone',
    value: 'system.timezone',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemTimestamp',
    value: 'system.timestamp',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemRequestId',
    value: 'system.request_id',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.systemUserId',
    value: 'system.user_id',
  },
  {
    labelKey: 'modals.prompts.systemVariableOptions.artifactsLookup',
    value: 'artifacts.artifact(id)',
  },
];

const buildSystemVariableOptions = (translate: (key: string) => string) =>
  systemVariableOptionDefinitions.map(({ value, labelKey }) => ({
    value,
    label: translate(labelKey),
  }));

/** A variable to insert; `group` heads the run of options it starts. */
export type PromptVariableOption = {
  label: string;
  value: string;
  group?: string;
};

/** A variable menu of the host's, before System and Tool variables. */
export type PromptVariableMenu = {
  label: string;
  options: PromptVariableOption[];
};

/** The options in runs of one group each, in order; ungrouped ones too. */
const groupRuns = (options: PromptVariableOption[]) =>
  options.reduce<{ group?: string; options: PromptVariableOption[] }[]>(
    (runs, option) => {
      const last = runs[runs.length - 1];
      if (last && last.group === option.group) last.options.push(option);
      else runs.push({ group: option.group, options: [option] });
      return runs;
    },
    [],
  );

type VariableMenuProps = {
  options: PromptVariableOption[];
  label: string;
  textareaId: string;
  content: string;
  setContent: (content: string) => void;
  disabled?: boolean;
};

function VariableMenu({
  options,
  label,
  textareaId,
  content,
  setContent,
  disabled = false,
}: VariableMenuProps) {
  const handleSelect = (value: string) => {
    const textarea = document.getElementById(textareaId) as HTMLTextAreaElement;
    if (!textarea) return;
    const cursorPosition = textarea.selectionStart;
    const textBefore = content.slice(0, cursorPosition);
    const textAfter = content.slice(cursorPosition);

    // Add leading space if needed
    const needsSpace =
      cursorPosition > 0 && content.charAt(cursorPosition - 1) !== ' ';

    const newText =
      textBefore + (needsSpace ? ' ' : '') + `{{ ${value} }}` + textAfter;
    setContent(newText);

    setTimeout(() => {
      textarea.focus();
      const insertedLen = value.length + 6 + (needsSpace ? 1 : 0);
      textarea.setSelectionRange(
        cursorPosition + insertedLen,
        cursorPosition + insertedLen,
      );
    }, 0);
  };

  // An insert menu on a Select that never keeps a value: the placeholder
  // stands in for the label, and every pick inserts and resets to "".
  return (
    <Select value="" onValueChange={handleSelect} disabled={disabled}>
      <SelectTrigger
        // Sized to the label; a phone stacks the two menus full width.
        className="w-full sm:w-fit"
      >
        <SelectValue placeholder={label} />
      </SelectTrigger>
      {/* As wide as its longest option and opening leftward from the
          trigger's right end, so a long tool action never runs off the
          dialog; capped so it scrolls instead of filling the window. */}
      <SelectContent align="end" fit capped>
        {groupRuns(options).map((run, index) =>
          run.group ? (
            <SelectGroup key={`${run.group}-${index}`}>
              <SelectLabel>{run.group}</SelectLabel>
              {run.options.map((opt) => (
                <SelectItem key={opt.value} value={opt.value}>
                  {opt.label}
                </SelectItem>
              ))}
            </SelectGroup>
          ) : (
            run.options.map((opt) => (
              <SelectItem key={opt.value} value={opt.value}>
                {opt.label}
              </SelectItem>
            ))
          ),
        )}
      </SelectContent>
    </Select>
  );
}

type PromptTextareaProps = {
  id: string;
  value: string;
  onChange: (event: React.ChangeEvent<HTMLTextAreaElement>) => void;
  readOnly?: boolean;
};

function PromptTextarea({
  id,
  value,
  onChange,
  readOnly = false,
}: PromptTextareaProps) {
  const [scrollOffsets, setScrollOffsets] = React.useState({ top: 0, left: 0 });
  const highlightedValue = React.useMemo(
    () => highlightPromptVariables(value),
    [value],
  );

  const handleScroll = (event: React.UIEvent<HTMLTextAreaElement>) => {
    const { scrollTop, scrollLeft } = event.currentTarget;
    setScrollOffsets({
      top: scrollTop,
      left: scrollLeft,
    });
  };

  // One relative box holding the highlight overlay and the Textarea, so it
  // can be a FormField's single child; the FormField label comes later in
  // the DOM, so at the Textarea's z-10 it still paints on top.
  return (
    <div className="relative w-full">
      <div
        className="bg-background pointer-events-none absolute inset-0 z-0 overflow-hidden rounded-2xl border border-transparent px-4 py-3"
        aria-hidden="true"
      >
        <div
          className="min-h-full translate-x-(--scroll-x) translate-y-(--scroll-y) text-base wrap-break-word whitespace-pre-wrap text-transparent md:text-sm"
          style={
            {
              '--scroll-x': `${-scrollOffsets.left}px`,
              '--scroll-y': `${-scrollOffsets.top}px`,
            } as React.CSSProperties
          }
        >
          {highlightedValue}
        </div>
      </div>
      {/* Capped to the window height so the variable menus below it stay in
          view on a short laptop screen; the page scrolls past that. */}
      <Textarea
        id={id}
        size="lg"
        resize="none"
        className="relative z-10 h-48 max-h-[35dvh] md:h-64 lg:h-80"
        value={value}
        onChange={onChange}
        onScroll={handleScroll}
        readOnly={readOnly}
      />
    </div>
  );
}

// Custom hook for fetching tool variables
const useToolVariables = () => {
  const token = useSelector(selectToken);
  const [toolVariables, setToolVariables] = React.useState<
    { label: string; value: string }[]
  >([]);

  React.useEffect(() => {
    const fetchToolVariables = async () => {
      try {
        const response = await userService.getUserTools(token);
        const data = await response.json();

        if (data.success && data.tools) {
          const filteredActions: { label: string; value: string }[] = [];

          data.tools.forEach((tool: UserToolType) => {
            // What a prompt can run by itself: an active tool without a
            // connected account, and its actions that read and don't ask first.
            // It never runs an MCP server, not even one with no connection.
            if (
              tool.actions &&
              tool.status &&
              !tool.connection_id &&
              tool.name !== 'mcp_tool'
            ) {
              tool.actions.forEach((action: any) => {
                if (
                  action.active &&
                  action.access === 'read' &&
                  !action.require_approval
                ) {
                  // No model fills an argument here, so each required one needs
                  // a value (memory_view lists the whole memory without one).
                  const canUseAction =
                    action.name === 'memory_view' ||
                    (action.parameters?.required ?? []).every(
                      (name: string) => {
                        const param = action.parameters.properties?.[name];
                        return [
                          param?.value,
                          tool.config?.[name],
                          param?.default,
                        ].some((value) => value != null && value !== '');
                      },
                    );

                  if (canUseAction) {
                    const toolIdentifier = tool.id ?? tool.name;
                    if (!toolIdentifier) {
                      return;
                    }
                    filteredActions.push({
                      label: `${action.name} (${tool.displayName || tool.name})`,
                      value: `tools['${toolIdentifier}'].${action.name}`,
                    });
                  }
                }
              });
            }
          });

          setToolVariables(filteredActions);
        }
      } catch (error) {
        console.error('Error fetching tool variables:', error);
      }
    };

    fetchToolVariables();
  }, [token]);

  return toolVariables;
};

/** A field's Drafted mark and its undo. */
export type DraftedSlot = {
  drafted: boolean;
  onUndo: () => void;
};

export type PromptEditorProps = {
  /** Prefixes the text field's id, which the variable menus insert into. */
  idPrefix: string;
  name: string;
  setName: (name: string) => void;
  /**
   * Off for text with no name of its own (a workflow step's prompt): the
   * text stands alone.
   */
  withName?: boolean;
  /** The host's variable menus, before System and Tool variables. */
  variables?: PromptVariableMenu[];
  content: string;
  setContent: (content: string) => void;
  /** The name is disabled and the text read-only; no variable menus. */
  isReadOnly?: boolean;
  /** A shared prompt the caller's role can't change (not a built-in one). */
  showViewOnlyNotice?: boolean;
  /** An improve proposal under review, shown in place of the text and the menus. */
  review?: PromptReview | null;
  /** Accept or reject one of the review's changes; null takes a choice back. */
  onDecide?: (id: string, decision: PromptDecision | null) => void;
  draftedName?: DraftedSlot;
  draftedContent?: DraftedSlot;
  /** Under the name field, in red ("Name already exists"). */
  nameError?: string;
  /**
   * A draft or a save is running: the name and text are read-only, and the
   * variable menus and the Drafted undos are off, since the draft's changes
   * are made for (and the save sends) the text as it stood.
   */
  locked?: boolean;
  /**
   * The checks hint's "Review the whole prompt with DocsGPT": opens the
   * drafter's drawer and sends Review it. Give it only while the drafter is
   * on; without it the hint has no link.
   */
  onReview?: () => void;
  /**
   * A phone's way back to the drafter's sheet, which steps aside while you
   * choose: a link under the review's changes.
   */
  onBackToDrafter?: () => void;
};

/**
 * A prompt's name and text with the variable menus, on the page's
 * background (the prompt view's editor); a host may leave the name out
 * (`withName`) and lead the menus with its own (`variables`). The text highlights its `{{ }}`
 * variables, and the System and Tool variables menus insert one at the
 * cursor; a template that won't parse says so under the text (its Save is
 * off: usePromptDetail's `canSave`). The drafter's parts: the Drafted marks with undo, an improve
 * proposal's review in place of the text (its per-change Accept and Reject
 * inline), and `locked` while a draft (or a save) runs. Under the text, the checks that
 * need no model (PromptChecksHint) are a folded hint, with a way to the
 * drafter's review when the host gives one. A prompt to view has the name
 * disabled, the text read-only, no menus and no hint.
 */
export function PromptEditor({
  idPrefix,
  name,
  setName,
  content,
  setContent,
  withName = true,
  variables = [],
  isReadOnly = false,
  showViewOnlyNotice = false,
  review,
  onDecide,
  draftedName,
  draftedContent,
  nameError,
  locked = false,
  onReview,
  onBackToDrafter,
}: PromptEditorProps) {
  const { t } = useTranslation();
  const systemVariableOptions = React.useMemo(
    () => buildSystemVariableOptions(t),
    [t],
  );
  const toolVariables = useToolVariables();
  const textareaId = `${idPrefix}-prompt-content`;

  return (
    <div>
      <div className="flex flex-col gap-5">
        {showViewOnlyNotice && <ViewOnlyNotice />}
        {withName && (
          <DraftedField
            drafted={draftedName?.drafted ?? false}
            onUndo={draftedName?.onUndo ?? (() => undefined)}
            undoDisabled={locked}
            fieldLabel={t('modals.prompts.promptName')}
          >
            <FormField
              label={t('modals.prompts.promptName')}
              error={nameError}
              labelSurface="background"
            >
              <Input
                type="text"
                value={name}
                onChange={(e) => setName(e.target.value)}
                disabled={isReadOnly}
                readOnly={locked}
              />
            </FormField>
          </DraftedField>
        )}

        {review && onDecide ? (
          <PromptEditReview
            review={review}
            onDecide={onDecide}
            onBack={onBackToDrafter}
          />
        ) : (
          <div className="flex flex-col gap-1.5">
            <DraftedField
              drafted={draftedContent?.drafted ?? false}
              onUndo={draftedContent?.onUndo ?? (() => undefined)}
              undoDisabled={locked}
              fieldLabel={t('modals.prompts.promptText')}
            >
              <FormField
                label={t('modals.prompts.promptText')}
                labelSurface="background"
                error={
                  templateBroken(content)
                    ? t('modals.prompts.templateBroken')
                    : undefined
                }
              >
                <PromptTextarea
                  id={textareaId}
                  value={content}
                  onChange={(e) => setContent(e.target.value)}
                  readOnly={isReadOnly || locked}
                />
              </FormField>
            </DraftedField>
            <PromptChecksHint
              content={content}
              enabled={!isReadOnly}
              onReview={locked ? undefined : onReview}
            />
          </div>
        )}
      </div>

      {!isReadOnly && !(review && onDecide) && (
        <div className="mt-6 flex flex-col items-start justify-between gap-4 sm:flex-row sm:items-center sm:gap-4">
          <SectionHeader
            as="h3"
            size="xs"
            title={t('modals.prompts.variablesLabel')}
            description={t('modals.prompts.variablesDescription')}
          />

          <div className="flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:items-center sm:gap-3">
            {variables.map((menu) => (
              <VariableMenu
                key={menu.label}
                options={menu.options}
                label={menu.label}
                textareaId={textareaId}
                content={content}
                setContent={setContent}
                disabled={locked}
              />
            ))}
            <VariableMenu
              options={systemVariableOptions}
              label={t('modals.prompts.systemVariablesDropdownLabel')}
              textareaId={textareaId}
              content={content}
              setContent={setContent}
              disabled={locked}
            />

            {/* A workflow step's prompt runs no tools: they'd render empty. */}
            {withName && (
              <VariableMenu
                options={toolVariables}
                label={t('modals.prompts.toolVariables')}
                textareaId={textareaId}
                content={content}
                setContent={setContent}
                disabled={locked}
              />
            )}
          </div>
        </div>
      )}
    </div>
  );
}
