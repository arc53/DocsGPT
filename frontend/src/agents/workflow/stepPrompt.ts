import type { TFunction } from 'i18next';
import { createContext } from 'react';

import { PRESET_PROMPT_IDS } from '../../prompts/promptAccess';

/**
 * The names of the prompts a workflow's steps may run, by id, provided by
 * the builder so the canvas nodes (rendered by React Flow, out of reach of
 * props) can name a step's prompt.
 */
export const WorkflowPromptNamesContext = createContext<Record<string, string>>(
  {},
);

/**
 * Prompt names by id: the workflow's `ref_details.prompts` (a teammate's
 * prompt the caller's list doesn't hold), then the caller's own list over
 * them.
 *
 * Args:
 *   prompts: The caller's prompt list; null before it loads.
 *   attached: The prompts the workflow's steps reference, named.
 *
 * Returns:
 *   Each known prompt's name by its id.
 */
export function promptNameMap(
  prompts: readonly { id: string; name: string }[] | null | undefined,
  attached: readonly { id: string; label: string }[] = [],
): Record<string, string> {
  const names: Record<string, string> = {};
  attached.forEach((item) => {
    if (item.label) names[item.id] = item.label;
  });
  (prompts ?? []).forEach((prompt) => {
    if (prompt.name) names[prompt.id] = prompt.name;
  });
  return names;
}

/**
 * The name a step's saved prompt reads by: its listed name, a preset's id
 * when nothing names it, else "Unnamed item".
 *
 * Args:
 *   t: The translation function.
 *   promptId: The step's `prompt_id`.
 *   names: Prompt names by id (`promptNameMap`).
 *
 * Returns:
 *   The label for the picker's trigger and the canvas card.
 */
export function stepPromptLabel(
  t: TFunction,
  promptId: string,
  names: Record<string, string>,
): string {
  return (
    names[promptId] ||
    (PRESET_PROMPT_IDS.includes(promptId)
      ? promptId
      : t('agents.form.sponsors.unknownItem'))
  );
}
