import { Bot, Eye, EyeOff, KeyRound } from 'lucide-react';
import { type ReactNode, useId, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useDispatch, useSelector } from 'react-redux';

import monitorsService from '../api/services/monitorsService';
import CopyButton from '../components/CopyButton';
import { CodeBlock } from '../components/ui/code-block';
import type { MenuOption } from '../components/ui/dropdown-menu';
import {
  InlineMessage,
  type InlineMessageLevel,
} from '../components/ui/inline-message';
import { Input } from '../components/ui/input';
import { Modal, ModalActions } from '../components/ui/modal';
import ConfirmationModal from '../modals/ConfirmationModal';
import { selectToken } from '../preferences/preferenceSlice';
import { linkSecretChanged } from './monitorsSlice';
import type { Monitor } from './types';

const SENDER_SECRET_SCHEMES = new Set(['stripe', 'slack']);

export const isSigned = (signature?: string | null): signature is string =>
  !!signature && signature !== 'none';

/** Only live signed webhooks have actions on the Monitors page. */
export function liveSignedLink(monitor: Monitor) {
  if (monitor.status !== 'active' && monitor.status !== 'paused') return;
  return monitor.links?.find(
    (link) =>
      link.kind === 'webhook' &&
      (link.state ?? 'live') === 'live' &&
      !link.revoked &&
      isSigned(link.signature),
  );
}

const PROBLEMS = {
  failed: ['danger', 'monitors.linkCard.revealFailed'],
  limited: ['warning', 'monitors.linkCard.revealLimited'],
  missing: ['info', 'monitors.linkCard.revealMissing'],
  saveFailed: ['danger', 'monitors.linkCard.setSecretFailed'],
  saveInvalid: ['danger', 'monitors.linkCard.setSecretInvalid'],
  exposeFailed: ['danger', 'monitors.linkCard.exposeFailed'],
} as const satisfies Record<string, [InlineMessageLevel, string]>;

type Props = {
  monitorId: string;
  signature?: string | null;
  hasSecret?: boolean;
  exposed?: boolean;
  place: 'chat' | 'settings';
  children: (options: MenuOption[], panel: ReactNode) => ReactNode;
};

/** Unmount the sensitive state as soon as the link changes or ends. */
export function SecretControls(props: Props) {
  if (!isSigned(props.signature)) return props.children([], null);
  return (
    <SignedControls
      key={props.monitorId}
      {...props}
      signature={props.signature}
    />
  );
}

/** Only the existence and exposure flags go into Redux. Values stay local. */
function SignedControls({
  monitorId,
  signature,
  hasSecret,
  exposed,
  place,
  children,
}: Props & { signature: string }) {
  const { t } = useTranslation();
  const dispatch = useDispatch();
  const token = useSelector(selectToken);
  const formId = useId();
  const [secret, setSecret] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<keyof typeof PROBLEMS | null>(null);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [saved, setSaved] = useState(false);
  const [invalidReason, setInvalidReason] = useState('');
  const [confirming, setConfirming] = useState(false);
  // A new chat link can precede the first list load.
  const [localExposure, setLocalExposure] = useState(false);
  const visible = exposed ?? localExposure;
  const senderCreated = SENDER_SECRET_SCHEMES.has(signature);
  const exists = saved || (hasSecret ?? !senderCreated);

  const toggleReveal = async () => {
    setProblem(null);
    if (secret) {
      setSecret(null);
      return;
    }
    setBusy(true);
    const result = await monitorsService.revealSecret(monitorId, token);
    setBusy(false);
    if (result.state === 'ok') setSecret(result.secret);
    else setProblem(result.state === 'error' ? 'failed' : result.state);
  };
  const cancelEditing = () => {
    if (busy) return;
    setEditing(false);
    setDraft('');
    setProblem(null);
  };
  const save = async () => {
    if (busy || !draft.trim()) return;
    setBusy(true);
    setProblem(null);
    const result = await monitorsService.setSecret(
      monitorId,
      draft.trim(),
      token,
    );
    setBusy(false);
    if (result.state === 'saved') {
      setEditing(false);
      setDraft('');
      setSecret(null);
      setSaved(true);
      dispatch(linkSecretChanged({ monitorId }));
    } else if (result.state === 'invalid') {
      setInvalidReason(result.message);
      setProblem('saveInvalid');
    } else setProblem(result.state === 'error' ? 'saveFailed' : result.state);
  };
  const changeExposure = async (next: boolean) => {
    setBusy(true);
    setProblem(null);
    const ok = await monitorsService.setExposure(monitorId, next, token);
    setBusy(false);
    if (ok) {
      setLocalExposure(next);
      dispatch(linkSecretChanged({ monitorId, exposed: next }));
    } else setProblem('exposeFailed');
  };

  const options: MenuOption[] = [];
  if (senderCreated)
    options.push({
      label: t('monitors.linkCard.setSecret'),
      icon: KeyRound,
      disabled: busy,
      onClick: () => {
        setProblem(null);
        setEditing(true);
      },
    });
  if (exists)
    options.push(
      {
        label: secret
          ? t('monitors.linkCard.hideSecret')
          : t('monitors.linkCard.revealSecret'),
        icon: secret ? EyeOff : Eye,
        disabled: busy,
        onClick: () => void toggleReveal(),
      },
      {
        label: visible
          ? t('monitors.linkCard.unexposeSecret')
          : t('monitors.linkCard.exposeSecret'),
        icon: Bot,
        disabled: busy,
        onClick: () => {
          if (visible) void changeExposure(false);
          else {
            setProblem(null);
            setConfirming(true);
          }
        },
      },
    );

  const feedback = problem && (
    <InlineMessage level={PROBLEMS[problem][0]}>
      {t(PROBLEMS[problem][1], {
        reason: invalidReason,
        interpolation: { escapeValue: false },
      })}
    </InlineMessage>
  );
  const panel = (
    <>
      {senderCreated && !exists && !editing && (
        <p className="text-muted-foreground text-xs">
          {t('monitors.linkCard.senderSecretNote', {
            sender: signature === 'stripe' ? 'Stripe' : 'Slack',
            interpolation: { escapeValue: false },
          })}
        </p>
      )}
      {saved && !editing && (
        <p className="text-muted-foreground text-xs" role="status">
          {t('monitors.linkCard.secretSaved')}
        </p>
      )}
      {visible && (
        <InlineMessage
          level="warning"
          role="status"
          data-testid="monitor-secret-exposed"
        >
          {t('monitors.linkCard.exposedNote')}
        </InlineMessage>
      )}
      {secret && (
        <>
          <div className="flex w-full min-w-0 items-start gap-1">
            <CodeBlock
              surface="subtle"
              wrap="anywhere"
              className="min-w-0 flex-1"
            >
              <span data-testid="monitor-link-secret">{secret}</span>
            </CodeBlock>
            <CopyButton
              textToCopy={secret}
              copyLabel={t('monitors.linkCard.copySecret')}
            />
          </div>
          {!visible && (
            <p
              className="text-muted-foreground text-xs"
              data-testid="monitor-secret-note"
            >
              {place === 'settings'
                ? t('monitors.linkCard.secretNoteSettings')
                : t('monitors.linkCard.secretNote')}
            </p>
          )}
        </>
      )}
      {!editing && feedback}
      {editing && (
        <Modal
          open
          size="sm"
          onOpenChange={(open) => {
            if (!open) cancelEditing();
          }}
          title={t('monitors.linkCard.setSecret')}
          isPerformingTask={busy}
          footer={
            <ModalActions
              cancelLabel={t('monitors.linkCard.cancelSecret')}
              onCancel={cancelEditing}
              submitLabel={t('monitors.linkCard.saveSecret')}
              submitProps={{ type: 'submit', form: formId }}
              pending={busy}
              disabled={!draft.trim()}
              cancelProps={{ disabled: busy }}
            />
          }
        >
          <form
            id={formId}
            className="flex w-full min-w-0 flex-col gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              void save();
            }}
          >
            <Input
              type="password"
              autoComplete="off"
              spellCheck={false}
              variant="filled"
              className="w-full"
              value={draft}
              disabled={busy}
              placeholder={t('monitors.linkCard.secretPlaceholder')}
              aria-label={t('monitors.linkCard.secretPlaceholder')}
              onChange={(event) => setDraft(event.target.value)}
            />
            {feedback}
          </form>
        </Modal>
      )}
      {confirming && (
        <ConfirmationModal
          message={t('monitors.linkCard.exposeTitle')}
          description={t('monitors.linkCard.exposeDescription')}
          modalState="ACTIVE"
          setModalState={(state) => setConfirming(state === 'ACTIVE')}
          handleSubmit={() => changeExposure(true)}
          submitLabel={t('monitors.linkCard.exposeConfirm')}
          cancelLabel={t('monitors.linkCard.cancelSecret')}
          variant="destructive"
        >
          <InlineMessage level="warning" data-testid="monitor-expose-confirm">
            {t('monitors.linkCard.exposeWarning')}
          </InlineMessage>
        </ConfirmationModal>
      )}
    </>
  );
  return children(options, panel);
}
