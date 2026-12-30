import { useId } from 'react';
import { useTranslation } from 'react-i18next';

import { Alert, AlertDescription, AlertTitle } from '../components/ui/alert';
import { Checkbox } from '../components/ui/checkbox';
import { FormField } from '../components/ui/form-field';
import { Label } from '../components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';

const noEscape = { interpolation: { escapeValue: false } };

export type ImportReview = {
  token: string;
  target_name: string;
  slug_collision: boolean;
  deletes_workflow: boolean;
  removals: {
    kind:
      | 'source'
      | 'tool'
      | 'prompt'
      | 'folder'
      | 'model'
      | 'default_model'
      | 'approver'
      | 'workflow';
    count: number;
    step_id?: string;
    step_title?: string;
  }[];
};

export type ModelChoice = {
  /** Supplying this model's key can also resolve this selection. */
  create_model?: string;
} & (
  | { step_id: string; step_title: string }
  | { workflow_default: true; step_id?: never }
);

export type ModelDecision =
  { decision: 'inherit' } | { decision: 'replace'; model_id: string };

export type ReplacementModel = {
  id: string;
  name: string;
  hosted_docsgpt?: boolean;
};

/** Append an id only when the same label refers to more than one step or model. */
function distinctLabels(entries: [string, string][]) {
  const names = new Map(entries);
  const seen = new Set<string>();
  const repeated = new Set<string>();
  for (const name of names.values()) {
    if (seen.has(name)) repeated.add(name);
    seen.add(name);
  }
  for (const [id, name] of names) {
    if (repeated.has(name)) names.set(id, [name, id].join(' · '));
  }
  return names;
}

/** Only the server knows which items would be lost on a particular live target. */
export function ImportChanges({
  review,
  confirmed,
  onConfirm,
}: {
  review: ImportReview;
  confirmed: boolean;
  onConfirm: (confirmed: boolean) => void;
}) {
  const { t } = useTranslation();
  const consentId = useId();
  const target = { name: review.target_name, ...noEscape };
  const steps = distinctLabels(
    review.removals.flatMap(({ step_id, step_title }) =>
      step_id ? [[step_id, step_title || step_id]] : [],
    ),
  );
  return (
    <div className="flex flex-col gap-3">
      <Alert variant="warning">
        <AlertTitle>{t('modals.importAgent.reviewChanges', target)}</AlertTitle>
        <AlertDescription>
          {review.slug_collision && (
            <p>{t('modals.importAgent.slugCollision', target)}</p>
          )}
          {review.removals.length > 0 && (
            <>
              <p>{t('modals.importAgent.removals')}</p>
              <ul className="list-disc space-y-1 pl-5">
                {review.removals.map((item) => (
                  <li key={`${item.step_id ?? ''}:${item.kind}`}>
                    {item.step_id && (
                      <span className="font-medium">
                        {steps.get(item.step_id)} ·{' '}
                      </span>
                    )}
                    {t(`modals.importAgent.removalKinds.${item.kind}`)} (
                    {item.count})
                  </li>
                ))}
              </ul>
            </>
          )}
        </AlertDescription>
      </Alert>
      <Label htmlFor={consentId} className="items-start">
        <Checkbox
          id={consentId}
          checked={confirmed}
          onCheckedChange={(checked) => onConfirm(checked === true)}
        />
        {t('modals.importAgent.confirmChanges', target)}
      </Label>
    </div>
  );
}

/** The workflow default has no step id. Every step may inherit it or override it. */
export function WorkflowModelDecisions({
  choices,
  options,
  decisions,
  suppliedKeys,
  onChoose,
}: {
  choices: ModelChoice[];
  options: ReplacementModel[];
  decisions: ReadonlyMap<string | undefined, ModelDecision>;
  suppliedKeys: Set<string>;
  onChoose: (step: string | undefined, decision?: ModelDecision) => void;
}) {
  const { t } = useTranslation();
  const steps = distinctLabels(
    choices.flatMap((c) =>
      'workflow_default' in c ? [] : [[c.step_id, c.step_title]],
    ),
  );
  const models = distinctLabels(
    options.map((model) => [
      model.id,
      !model.hosted_docsgpt
        ? model.name
        : model.id === 'docsgpt-local'
          ? t('conversation.models.hostedDocsGPT')
          : t('conversation.models.hostedAlias', {
              name: model.name,
              ...noEscape,
            }),
    ]),
  );
  return (
    <div className="flex flex-col gap-5">
      <Alert variant="warning">
        <AlertDescription>
          {t('modals.importAgent.resolveModels')}
        </AlertDescription>
      </Alert>
      {choices.map(({ step_id: step, create_model: create }) => {
        const picked = decisions.get(step);
        const value =
          picked?.decision === 'replace'
            ? `model:${picked.model_id}`
            : (picked?.decision ??
              (create && suppliedKeys.has(create) ? 'file' : ''));
        return (
          <FormField
            key={step === undefined ? 'default' : `step:${step}`}
            label={
              step === undefined
                ? t('modals.importAgent.workflowDefaultModel')
                : t('modals.importAgent.stepModel', {
                    name: steps.get(step),
                    ...noEscape,
                  })
            }
            hint={
              create
                ? t('modals.importAgent.modelKeyAlternative', {
                    name: create,
                    ...noEscape,
                  })
                : undefined
            }
          >
            <Select
              value={value}
              onValueChange={(selection) => {
                if (selection === 'file') onChoose(step);
                else if (selection === 'inherit')
                  onChoose(step, { decision: 'inherit' });
                else
                  onChoose(step, {
                    decision: 'replace',
                    model_id: selection.slice('model:'.length),
                  });
              }}
            >
              <SelectTrigger className="w-full">
                <SelectValue
                  placeholder={t('modals.importAgent.chooseModel')}
                />
              </SelectTrigger>
              <SelectContent>
                {create && suppliedKeys.has(create) && (
                  <SelectItem value="file">
                    {t('modals.importAgent.useFileModel', {
                      name: create,
                      ...noEscape,
                    })}
                  </SelectItem>
                )}
                <SelectItem value="inherit">
                  {step === undefined
                    ? t('modals.importAgent.useInstanceDefault')
                    : t('modals.importAgent.inheritModel')}
                </SelectItem>
                {options.map((model) => (
                  <SelectItem key={model.id} value={`model:${model.id}`}>
                    {models.get(model.id)}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>
        );
      })}
    </div>
  );
}
