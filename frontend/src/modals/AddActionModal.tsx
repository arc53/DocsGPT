import { useId, useRef, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';

import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { Modal, ModalActions } from '../components/ui/modal';
import type { ActiveState } from '../models/misc';

type AddActionModalProps = {
  modalState: ActiveState;
  setModalState: (state: ActiveState) => void;
  /** Adds to the draft, returning false if the name is already in use. */
  handleSubmit: (actionName: string) => boolean;
};

const isValidFunctionName = (name: string) => /^[a-zA-Z0-9_-]+$/.test(name);

export default function AddActionModal({
  modalState,
  setModalState,
  handleSubmit,
}: AddActionModalProps) {
  const { t } = useTranslation();
  const formId = useId();
  const input = useRef<HTMLInputElement>(null);
  const [actionName, setActionName] = useState('');
  const [error, setError] = useState<'invalid' | 'duplicate' | null>(null);
  const hint = t('modals.addAction.formatHelp');

  const close = () => {
    setModalState('INACTIVE');
    setError(null);
    setActionName('');
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!isValidFunctionName(actionName)) setError('invalid');
    else if (!handleSubmit(actionName)) setError('duplicate');
    else return close();
    input.current?.focus();
  };

  return (
    <Modal
      open={modalState === 'ACTIVE'}
      onOpenChange={(open) => !open && close()}
      title={t('settings.tools.addAction')}
      footer={
        <ModalActions
          cancelLabel={t('actions.cancel')}
          onCancel={close}
          submitLabel={t('modals.addAction.addButton')}
          submitProps={{ type: 'submit', form: formId }}
        />
      }
    >
      <form id={formId} onSubmit={submit}>
        <FormField
          label={t('modals.addAction.actionNamePlaceholder')}
          required
          hint={error ? undefined : hint}
          error={
            error === 'duplicate'
              ? t('settings.tools.actionAlreadyExists')
              : error === 'invalid'
                ? hint
                : undefined
          }
        >
          <Input
            ref={input}
            type="text"
            value={actionName}
            onChange={(event) => {
              const value = event.target.value;
              setActionName(value);
              setError(isValidFunctionName(value) ? null : 'invalid');
            }}
          />
        </FormField>
      </form>
    </Modal>
  );
}
