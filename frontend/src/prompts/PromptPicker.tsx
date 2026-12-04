import { Eye, Pencil } from 'lucide-react';
import {
  type ComponentProps,
  type MouseEvent,
  type ReactNode,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Button } from '@/components/ui/button';
import { Card } from '@/components/ui/card';
import {
  Combobox,
  type ComboboxGroup,
  type ComboboxOption,
} from '@/components/ui/combobox';
import { FormField } from '@/components/ui/form-field';
import { MetaLine } from '@/components/ui/meta-line';

import PickerFooter from '../components/PickerFooter';
import type { HolderFolder } from '../components/pickerScope';
import { usePickerKindFilter } from '../hooks/usePickerKindFilter';
import type { Prompt } from '../models/misc';
import UsedByAgents from '../settings/UsedByAgents';
import { agentUseCount } from '../utils/resourceUsage';
import { PERSONAL_WORKSPACE } from '../workspace/requestWorkspace';
import {
  selectCurrentWorkspace,
  type WorkspaceState,
} from '../workspace/workspaceSlice';
import { canEditPrompt, PRESET_PROMPT_IDS } from './promptAccess';
import {
  type PickerPrompt,
  PROMPT_KINDS,
  promptOfKind,
  promptPickerGroups,
} from './promptPickerGroups';

/**
 * The team's name when the app is in a team, else null (Personal, or a
 * store without the workspace slice).
 */
const selectTeamName = (state: { workspace?: WorkspaceState }) =>
  state.workspace && state.workspace.current !== PERSONAL_WORKSPACE
    ? selectCurrentWorkspace(state as { workspace: WorkspaceState }).name
    : null;

// The leading row's value in the list: never a prompt's id.
const LEADING_VALUE = '\u0000prompt-picker-leading';

/** A first row that is not a saved prompt ("Write a prompt for this agent"). */
export type PromptPickerLeadingOption = {
  label: string;
  /** Its muted line ("Only this agent uses it"). */
  description?: string;
  /** Before its label (a lucide icon). */
  icon?: ReactNode;
  /** The trigger's text while it is picked ("Written for this agent"). */
  selectedLabel?: string;
};

export type PromptPickerProps = {
  /** The trigger's id (the field's): a prompt view hands focus back here. */
  id: string;
  /** The field's label and the picker's title. */
  label: string;
  /**
   * Draw `label` over the search; a docked panel turns it off to fit more
   * rows, the list keeping its height.
   */
  titled?: boolean;
  /** The surface the field's floating label sits on. */
  labelSurface?: ComponentProps<typeof FormField>['labelSurface'];
  /** The prompts to list, already scoped to the holder's workspace. */
  prompts: Prompt[];
  /** The picked prompt's id; null picks `leadingOption` (no saved prompt). */
  value: string | null;
  /**
   * The trigger's text for a picked prompt no shown row holds (one the list
   * doesn't hold, or a kind filter hides); by default its name in `prompts`.
   * A shown row names itself, so this never renames a listed prompt. An
   * empty string, with no shown row, leaves the placeholder.
   */
  valueLabel?: string;
  /**
   * The picked prompt's line when the list doesn't hold it (a teammate's
   * prompt on a workflow step, "Added by …"): it gets a row of its own,
   * named by `valueLabel`, with no Edit or View, so it shows as picked
   * until another row replaces it. Without it no such row is drawn.
   */
  unlistedLine?: string;
  /** A row was picked: a prompt's id, or null for `leadingOption`. */
  onChange: (promptId: string | null) => void;
  /** A first row that is not a saved prompt; picking it sends null. */
  leadingOption?: PromptPickerLeadingOption;
  /**
   * The holder's folder (the agent's, the workflow's): its prompts lead
   * under its heading, then other folders', then the kinds.
   */
  preferredFolder?: HolderFolder | null;
  /**
   * Open a listed prompt (each row's Edit, or View for one the role can't
   * change, and the preview's button); none draws no row action.
   */
  onOpenPrompt?: (prompt: Prompt) => void;
  /** The footer's Add prompt; none leaves the footer the link alone. */
  onAddPrompt?: () => void;
  /**
   * The footer's Go to Prompts click, given the picker's `close` (a
   * builder's leave guard: `leaveGuard.onNavigate`); by default it closes
   * the picker and follows the link.
   */
  onNavigate?: (
    close?: () => void,
  ) => (event: MouseEvent<HTMLAnchorElement>) => void;
  /**
   * Under the field, the picked prompt's opening lines with Edit or View
   * and the agents that use it. Nothing shows for `leadingOption`.
   */
  showPreview?: boolean;
};

/**
 * The Prompt picker: a Combobox with the pickers' title, a kind track past
 * ten prompts, a search (which trades the folder groups for the kinds, each
 * row naming its folder), the holder's folder first, Edit or View on each
 * row, and a footer with Go to Prompts and Add prompt. A host may lead the
 * list with a row of its own (`leadingOption`), keep a row for a picked
 * prompt its list doesn't hold (`unlistedLine`), and show the picked prompt
 * under the field (`showPreview`). The prompt view a row opens is the
 * host's (`usePromptView`), drawn where the host wants it.
 */
export function PromptPicker({
  id,
  label,
  titled = true,
  labelSurface = 'background',
  prompts,
  value,
  valueLabel,
  unlistedLine,
  onChange,
  leadingOption,
  preferredFolder = null,
  onOpenPrompt,
  onAddPrompt,
  onNavigate,
  showPreview = false,
}: PromptPickerProps) {
  const { t } = useTranslation();
  const teamName = useSelector(selectTeamName);
  const [open, setOpen] = useState(false);

  // In a team its prompts are the team's, named by the team, not "Yours".
  const teamLabel =
    teamName === null ? null : teamName || t('workspace.pickers.thisTeam');
  // The kind filter, back on All each time the picker opens.
  const kinds = usePickerKindFilter(prompts as PickerPrompt[], open, {
    kinds: PROMPT_KINDS,
    matches: promptOfKind,
    labelOf: (kind) =>
      kind === 'all'
        ? t('settings.prompts.filters.all')
        : kind === 'shared'
          ? t('settings.prompts.kinds.shared')
          : kind === 'teamShared'
            ? t('workspace.page.sharedFromTeams.title')
            : kind === 'yours' && teamLabel !== null
              ? teamLabel
              : t(`settings.prompts.sections.${kind}`),
    ariaLabel: t('settings.prompts.kindFilterLabel'),
  });
  // The search: while one is typed the folder groups give way to the kinds,
  // each row naming its folder. Each open starts empty.
  const [search, setSearch] = useState('');
  const [wasOpen, setWasOpen] = useState(open);
  if (wasOpen !== open) {
    setWasOpen(open);
    if (open) setSearch('');
  }
  // A row's line, as its Prompts page card says it: a preset's purpose, else
  // the start of the prompt (the list names no sharer for a teammate's), led
  // by the team another team's prompt comes from.
  const lineOf = (prompt: Prompt): string | undefined =>
    PRESET_PROMPT_IDS.includes(prompt.id) && prompt.type === 'public'
      ? t(`settings.prompts.presets.${prompt.id}`)
      : [
          prompt.origin === 'team_shared' && prompt.shared_from?.name
            ? t('workspace.page.sharedFromTeams.from', {
                team: prompt.shared_from.name,
                interpolation: { escapeValue: false },
              })
            : null,
          prompt.preview,
        ]
          .filter(Boolean)
          .join(' · ') || undefined;
  // The groups: the holder's folder first, then other folders, then the
  // kinds as the Prompts page has them.
  const promptGroups: ComboboxGroup[] = promptPickerGroups({
    prompts: kinds.items,
    headingOf: (kind) =>
      kind === 'yours' && teamLabel !== null
        ? teamLabel
        : kind === 'teamShared'
          ? t('workspace.page.sharedFromTeams.title')
          : t(`settings.prompts.sections.${kind}`),
    lineOf,
    holderFolder: preferredFolder,
    otherFoldersHeading: t('workspace.pickers.otherFolders'),
    searching: search.trim() !== '',
  });
  const leading: ComboboxOption | null = leadingOption
    ? {
        value: LEADING_VALUE,
        label: leadingOption.label,
        description: leadingOption.description,
        leading: leadingOption.icon,
        selectedLabel: leadingOption.selectedLabel,
      }
    : null;

  // The trigger names the picked prompt from the host or the full list, so
  // a kind filter that hides it never shows another.
  const pickedLabel =
    value === null
      ? undefined
      : (valueLabel ?? prompts.find((prompt) => prompt.id === value)?.name);
  // A picked prompt the list doesn't hold keeps a row, under the host's.
  const unlisted: ComboboxOption | null =
    value !== null &&
    unlistedLine !== undefined &&
    pickedLabel &&
    !prompts.some((prompt) => prompt.id === value)
      ? { value, label: pickedLabel, description: unlistedLine || undefined }
      : null;
  const firstRows = [leading, unlisted].filter(
    (option): option is ComboboxOption => option !== null,
  );
  const groups =
    firstRows.length > 0
      ? [{ heading: undefined, options: firstRows }, ...promptGroups]
      : promptGroups;
  const valueOption =
    value === null
      ? (leading ?? undefined)
      : pickedLabel
        ? { value, label: pickedLabel }
        : undefined;
  const picked =
    value === null ? null : prompts.find((prompt) => prompt.id === value);

  /** A listed prompt's Edit, or View for one the role can't change. */
  const openAction = (prompt: Prompt) => {
    const editable = canEditPrompt(prompt);
    return {
      editable,
      label: t(
        editable ? 'settings.prompts.editNamed' : 'settings.prompts.viewNamed',
        { name: prompt.name, interpolation: { escapeValue: false } },
      ),
      icon: editable ? <Pencil /> : <Eye />,
    };
  };

  const field = (
    <FormField id={id} label={label} labelSurface={labelSurface}>
      <Combobox
        open={open}
        onOpenChange={setOpen}
        title={titled ? label : undefined}
        tall
        mobileSheet
        filters={kinds.filters}
        search={search}
        onSearchChange={setSearch}
        groups={groups}
        value={value === null ? (leading ? LEADING_VALUE : null) : value}
        valueOption={valueOption}
        onValueChange={(next) => onChange(next === LEADING_VALUE ? null : next)}
        // Any listed prompt opens in the host's prompt view from its row,
        // without picking it.
        rowAction={
          onOpenPrompt
            ? (option) => {
                const prompt = prompts.find((item) => item.id === option.value);
                if (!prompt) return undefined;
                const action = openAction(prompt);
                return {
                  label: action.label,
                  icon: action.icon,
                  onSelect: () => onOpenPrompt(prompt),
                };
              }
            : undefined
        }
        placeholder={t('settings.prompts.select')}
        searchPlaceholder={t('settings.prompts.searchPlaceholder')}
        emptyText={t('settings.prompts.noPromptsFound')}
        footer={({ close }) => (
          <PickerFooter
            to="/settings/prompts"
            linkLabel={t('settings.prompts.manage')}
            onNavigate={onNavigate ? onNavigate(close) : () => close()}
            actionLabel={
              onAddPrompt ? t('settings.prompts.addPrompt') : undefined
            }
            onAction={
              onAddPrompt
                ? () => {
                    close();
                    onAddPrompt();
                  }
                : undefined
            }
          />
        )}
      />
    </FormField>
  );
  const preview = showPreview && picked ? picked : null;
  const line = preview ? lineOf(preview) : undefined;
  const action = preview && onOpenPrompt ? openAction(preview) : null;
  const usedBy = preview ? agentUseCount(preview.used_by) > 0 : false;
  // One wrapper whether or not the preview shows, so the card coming in
  // never remounts the trigger (and drops its focus) after a pick.
  return (
    <div className="flex flex-col gap-2">
      {field}
      {preview && (line || action || usedBy) && (
        <Card variant="filled" padding="sm" data-slot="prompt-preview">
          {line && (
            <p className="text-muted-foreground line-clamp-3 text-xs">{line}</p>
          )}
          {(action || usedBy) && (
            <div className="flex flex-wrap items-center gap-3 text-xs">
              {action && (
                <Button
                  type="button"
                  variant="link"
                  size="inline"
                  aria-label={action.label}
                  onClick={() => onOpenPrompt?.(preview)}
                >
                  {action.icon}
                  {t(
                    action.editable
                      ? 'settings.prompts.editPrompt'
                      : 'settings.prompts.viewPrompt',
                  )}
                </Button>
              )}
              {usedBy && (
                <MetaLine>
                  <UsedByAgents usage={preview.used_by} />
                </MetaLine>
              )}
            </div>
          )}
        </Card>
      )}
    </div>
  );
}
