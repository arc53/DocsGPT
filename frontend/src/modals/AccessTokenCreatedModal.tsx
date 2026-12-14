import { ACTIONS } from '@/components/ui/actions';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { baseURL } from '../api/client';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { CopyField } from '../components/ui/code-block';
import { Modal } from '../components/ui/modal';
import { SectionHeader } from '../components/ui/section-header';
import { NO_ESCAPE } from '../settings/accessTokenUtils';

interface AccessTokenCreatedModalProps {
  /** Plaintext secret; `null` keeps the modal closed. Held only in the parent's component state. */
  token: string | null;
  name: string;
  /** The secret replaces an existing token's secret rather than belonging to a new token. */
  regenerated?: boolean;
  /**
   * Creates an API tool that lets agents work in the account with this token,
   * and resolves to the actions that start switched off. Unset hides the option.
   */
  onCreateTool?: () => Promise<string[] | void>;
  onClose: () => void;
}

export default function AccessTokenCreatedModal({
  token,
  name,
  regenerated = false,
  onCreateTool,
  onClose,
}: AccessTokenCreatedModalProps) {
  const { t } = useTranslation();
  const [toolState, setToolState] = useState<
    'idle' | 'creating' | 'created' | 'failed'
  >('idle');
  const [toolError, setToolError] = useState('');
  const [someOff, setSomeOff] = useState(false);
  const createTool = async () => {
    if (!onCreateTool) return;
    setToolState('creating');
    try {
      const inactive = await onCreateTool();
      setSomeOff(Boolean(inactive?.length));
      setToolState('created');
    } catch (err) {
      setToolError(err instanceof Error ? err.message : '');
      setToolState('failed');
    }
  };
  const close = () => {
    setToolState('idle');
    setToolError('');
    setSomeOff(false);
    onClose();
  };
  const copy = regenerated
    ? 'settings.accessTokens.regenerate.done'
    : 'settings.accessTokens.created';
  const exportSnippet = `export DOCSGPT_TOKEN=${token ?? ''}`;
  const curlSnippet = `curl -H "Authorization: Bearer $DOCSGPT_TOKEN" ${baseURL}/api/get_agents`;

  return (
    <Modal
      open={token !== null}
      onOpenChange={(o) => !o && close()}
      title={t(`${copy}.title`)}
      description={
        <span className="break-words">
          {t(`${copy}.subtitle`, {
            name,
            ...NO_ESCAPE,
          })}
        </span>
      }
      size="lg"
      // The secret cannot be shown again, so a stray click outside must not
      // dismiss it; closing takes the explicit button (or Esc).
      isPerformingTask
      footer={
        <Button place="footer" type="button" onClick={close}>
          {t('settings.accessTokens.created.done')}
        </Button>
      }
    >
      <div className="flex flex-col gap-5">
        <Alert variant="warning">
          <AlertDescription>
            <p>{t('settings.accessTokens.created.warning')}</p>
          </AlertDescription>
        </Alert>

        <div className="flex flex-col gap-1.5">
          <SectionHeader
            as="h3"
            size="xs"
            title={t('settings.accessTokens.created.tokenLabel')}
          />
          <CopyField
            value={token ?? ''}
            wrap="anywhere"
            data-testid="pat-plaintext"
          />
        </div>

        <div className="flex flex-col gap-2">
          <SectionHeader
            as="h3"
            size="xs"
            title={t('settings.accessTokens.created.usageTitle')}
          />
          <p className="text-muted-foreground text-xs">
            {t('settings.accessTokens.created.usageHint')}
          </p>
          {[exportSnippet, curlSnippet].map((snippet, index) => (
            <CopyField key={index} value={snippet} />
          ))}
        </div>

        {onCreateTool && (
          <div className="flex flex-col gap-2">
            {toolState === 'created' ? (
              <Alert variant="success">
                <AlertDescription>
                  <p>{t('settings.accessTokens.created.toolCreated')}</p>
                  {someOff && (
                    <p>{t('settings.accessTokens.created.toolSomeOff')}</p>
                  )}
                </AlertDescription>
              </Alert>
            ) : (
              <Button
                place="row"
                type="button"
                variant="outline"
                className="w-fit"
                disabled={toolState === 'creating'}
                onClick={createTool}
              >
                <ACTIONS.add.icon />
                {t('settings.accessTokens.created.createTool')}
              </Button>
            )}
            {toolState === 'failed' && (
              <Alert variant="destructive">
                <AlertDescription>
                  <p>
                    {toolError || t('settings.accessTokens.created.toolFailed')}
                  </p>
                </AlertDescription>
              </Alert>
            )}
          </div>
        )}
      </div>
    </Modal>
  );
}
