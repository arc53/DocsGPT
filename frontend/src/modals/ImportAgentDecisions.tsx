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
  step_id: string;
  step_title: string;
  /** Supplying this model's key can also resolve this step. */
  create_model?: string;
};

export type ModelDecision =
  { decision: 'inherit' } | { decision: 'replace'; model_id: string };

export type ReplacementModel = { id: string; name: string };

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
                    {item.step_title && (
                      <span className="font-medium">{item.step_title} · </span>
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

/** An empty selection is never shorthand for inheriting the run's model. */
export function StepModelDecisions({
  choices,
  options,
  decisions,
  suppliedKeys,
  onChoose,
}: {
  choices: ModelChoice[];
  options: ReplacementModel[];
  decisions: Record<string, ModelDecision>;
  suppliedKeys: Set<string>;
  onChoose: (step: string, decision?: ModelDecision) => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex flex-col gap-3">
      <Alert variant="warning">
        <AlertDescription>
          {t('modals.importAgent.resolveModels')}
        </AlertDescription>
      </Alert>
      {choices.map(
        ({ step_id: step, step_title: name, create_model: create }) => {
          const picked = Object.hasOwn(decisions, step)
            ? decisions[step]
            : undefined;
          const value =
            picked?.decision === 'replace'
              ? `model:${picked.model_id}`
              : (picked?.decision ??
                (create && suppliedKeys.has(create) ? 'file' : ''));
          return (
            <FormField
              key={step}
              label={t('modals.importAgent.stepModel', { name, ...noEscape })}
              hint={
                create ? t('modals.importAgent.modelKeyAlternative') : undefined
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
                      {t('modals.importAgent.useFileModel')}
                    </SelectItem>
                  )}
                  <SelectItem value="inherit">
                    {t('modals.importAgent.inheritModel')}
                  </SelectItem>
                  {options.map((model) => (
                    <SelectItem key={model.id} value={`model:${model.id}`}>
                      {model.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </FormField>
          );
        },
      )}
    </div>
  );
}
