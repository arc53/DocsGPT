import { useCallback, useEffect, useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { ACTIONS } from '../components/ui/actions';
import { Label } from '../components/ui/label';
import { Modal, ModalActions } from '../components/ui/modal';
import { RadioGroup, RadioGroupItem } from '../components/ui/radio-group';
import type { McpOAuthRefusal } from './useMcpOAuth';

export type McpServerChoice =
  { on_duplicate: 'create' } | { on_duplicate: 'update'; id: string };

type Match = { id: string; display_name: string; server_url: string };
type Prompt = {
  matches: Match[];
  onChoose: (choice: McpServerChoice) => void;
};

/** Ask before resuming a personal add. Only the latest test or save can open the choice. */
export default function useMcpServerChoice(personalAdd: boolean) {
  const { t } = useTranslation();
  const groupId = useId();
  const [prompt, setPrompt] = useState<Prompt | null>(null);
  const [selected, setSelected] = useState('');
  const generation = useRef(0);

  const reset = useCallback(() => {
    generation.current++;
    setPrompt(null);
    setSelected('');
  }, []);

  useEffect(
    () => () => {
      generation.current++;
    },
    [],
  );

  const begin = () => {
    reset();
    const request = generation.current;
    return () => request === generation.current;
  };

  const offer = (
    refusal: McpOAuthRefusal | undefined,
    address: string,
    onChoose: Prompt['onChoose'],
  ) => {
    if (
      !personalAdd ||
      refusal?.status !== 409 ||
      refusal.body.code !== 'mcp_server_exists'
    )
      return false;
    const { matches } = refusal.body;
    if (
      !Array.isArray(matches) ||
      !matches.length ||
      !matches.every(
        (match) =>
          typeof match?.id === 'string' &&
          match.id &&
          typeof match.display_name === 'string' &&
          match.display_name &&
          match.server_url === address.trim(),
      )
    )
      return false;
    setPrompt({ matches, onChoose });
    return true;
  };

  const choose = (choice: McpServerChoice) => {
    reset();
    // A fresh sign-in must open its window in this click.
    prompt?.onChoose(choice);
  };

  const matches = prompt?.matches ?? [];
  const single = matches.length === 1 ? matches[0] : null;
  const target = single?.id ?? selected;
  const dialog = prompt && (
    <Modal
      open
      size="lg"
      onOpenChange={(open) => !open && reset()}
      title={t('settings.tools.mcp.duplicate.title')}
      description={t('settings.tools.mcp.duplicate.description')}
      footer={
        <ModalActions
          cancelLabel={t('cancel')}
          onCancel={reset}
          submitLabel={t('settings.tools.mcp.duplicate.create')}
          onSubmit={() => choose({ on_duplicate: 'create' })}
          extra={{
            kind: 'action',
            icon: ACTIONS.edit.icon,
            label: t('settings.tools.mcp.duplicate.update'),
            onClick: () => choose({ on_duplicate: 'update', id: target }),
            disabled: !target,
            disabledReason: t('settings.tools.mcp.duplicate.select'),
          }}
        />
      }
    >
      <div className="flex flex-col gap-5">
        <div className="flex flex-col gap-1 text-sm">
          {single && (
            <p className="font-medium wrap-anywhere">{single.display_name}</p>
          )}
          <p className="text-muted-foreground wrap-anywhere">
            {matches[0].server_url}
          </p>
        </div>
        {!single && (
          <RadioGroup
            value={selected}
            onValueChange={setSelected}
            aria-labelledby={groupId}
          >
            <p id={groupId} className="text-sm">
              {t('settings.tools.mcp.duplicate.select')}
            </p>
            {matches.map((match) => {
              const id = `${groupId}-${match.id}`;
              return (
                <div key={match.id} className="flex items-start gap-3">
                  <RadioGroupItem
                    id={id}
                    value={match.id}
                    aria-describedby={`${id}-id`}
                  />
                  <div className="flex min-w-0 flex-col gap-1">
                    <Label htmlFor={id} className="wrap-anywhere">
                      {match.display_name}
                    </Label>
                    <p
                      id={`${id}-id`}
                      className="text-muted-foreground text-sm wrap-anywhere"
                    >
                      {match.id}
                    </p>
                  </div>
                </div>
              );
            })}
          </RadioGroup>
        )}
      </div>
    </Modal>
  );

  return { begin, reset, offer, dialog };
}
