import { useId, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import conversationService from '../api/services/conversationService';
import { TEAM_ERROR_KEYS } from '../api/services/teamsService';
import CopyButton from '../components/CopyButton';
import { Alert, AlertDescription } from '../components/ui/alert';
import { Button } from '../components/ui/button';
import { FormField } from '../components/ui/form-field';
import { Input } from '../components/ui/input';
import { Modal } from '../components/ui/modal';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '../components/ui/select';
import { SettingRow } from '../components/ui/setting-row';
import { Switch } from '../components/ui/switch';
import { Doc } from '../models/misc';
import {
  selectPrompt,
  selectSelectedDocs,
  selectSourceDocs,
  selectToken,
} from '../preferences/preferenceSlice';

type StatusType = 'loading' | 'idle' | 'fetched' | 'failed';

// A promptable link's chunk count: its default and bounds, as a source's own
// "Chunks to retrieve" and the server (`/api/share`) hold it.
const DEFAULT_SHARE_CHUNKS = 6;
const MAX_SHARE_CHUNKS = 500;

// The count typed text stands for, held to 1 to 500; null while the text is
// no number yet (an emptied field, a lone minus sign).
const parseShareChunks = (text: string): number | null => {
  const n = Number(text);
  if (text.trim() === '' || !Number.isFinite(n)) return null;
  return Math.min(MAX_SHARE_CHUNKS, Math.max(1, Math.trunc(n)));
};

export const ShareConversationModal = ({
  close,
  conversationId,
}: {
  close: () => void;
  conversationId: string;
}) => {
  const { t } = useTranslation();
  const token = useSelector(selectToken);

  const domain = window.location.origin;

  const [identifier, setIdentifier] = useState<null | string>(null);
  const [status, setStatus] = useState<StatusType>('idle');
  // The server's reason for a refused link (someone else's source, say).
  const [error, setError] = useState<string | null>(null);
  const [allowPrompt, setAllowPrompt] = useState<boolean>(false);
  // The count a link is made with, and the field's text: the text may be
  // empty or out of range while typing, and is put right when the field is
  // left or the link is made.
  const [chunks, setChunks] = useState<number>(DEFAULT_SHARE_CHUNKS);
  const [chunksText, setChunksText] = useState<string>(
    String(DEFAULT_SHARE_CHUNKS),
  );
  const promptSwitchId = useId();

  const sourceDocs = useSelector(selectSourceDocs);
  const preSelectedDoc = useSelector(selectSelectedDocs);
  const selectedPrompt = useSelector(selectPrompt);

  // Only ingested sources (rows with an id) can be shared.
  const extractDocPaths = (docs: Doc[]) =>
    docs
      ? docs
          .filter((doc: Doc) => Boolean(doc.id))
          .map((doc: Doc) => ({ label: doc.name, value: doc.id as string }))
      : [];

  const [sourcePath, setSourcePath] = useState<{
    label: string;
    value: string;
  } | null>(preSelectedDoc ? extractDocPaths(preSelectedDoc)[0] : null);

  // Which Create the dialog still waits for: a change of settings moves it
  // on, so an answer made for the old settings lands nowhere.
  const requestId = useRef(0);

  // A made link is for the settings it was made with: changing one drops it,
  // so the link shown is always the one for what the dialog shows.
  const resetLink = () => {
    requestId.current += 1;
    setStatus('idle');
    setIdentifier(null);
    setError(null);
  };

  const togglePromptPermission = () => {
    setAllowPrompt(!allowPrompt);
    resetLink();
  };

  const shareCoversationPublicly: (isPromptable: boolean) => void = (
    isPromptable = false,
  ) => {
    const request = ++requestId.current;
    setStatus('loading');
    setError(null);
    setChunksText(String(chunks));
    const payload: {
      conversation_id: string;
      prompt_id?: string;
      source?: string;
      chunks?: number;
    } = { conversation_id: conversationId };
    if (isPromptable) {
      payload.prompt_id = selectedPrompt.id;
      payload.chunks = chunks;
      sourcePath && (payload.source = sourcePath.value);
    }
    conversationService
      .shareConversation(isPromptable, payload, token)
      .then((res) => {
        return res.json();
      })
      .then((data) => {
        if (request !== requestId.current) return;
        if (data.success && data.identifier) {
          setIdentifier(data.identifier);
          setStatus('fetched');
        } else {
          // A locked team's chats stay in; the app says so in its own words.
          if (data?.error === 'team_locked')
            setError(t(TEAM_ERROR_KEYS.team_locked));
          else if (typeof data?.message === 'string' && data.message.trim())
            setError(data.message);
          setStatus('failed');
        }
      })
      .catch(() => {
        if (request === requestId.current) setStatus('failed');
      });
  };

  return (
    <Modal
      open={true}
      onOpenChange={(open) => {
        if (!open) close();
      }}
      size="xl"
      title={t('modals.shareConv.label')}
      description={t('modals.shareConv.note')}
      contentClassName="!overflow-visible"
      footer={
        status === 'fetched' ? (
          <CopyButton
            size="lg"
            textToCopy={`${domain}/share/${identifier}`}
            copyLabel={t('modals.saveKey.copy')}
            copiedLabel={t('modals.saveKey.copied')}
          />
        ) : (
          <Button
            place="footer"
            type="button"
            loading={status === 'loading'}
            onClick={() => {
              shareCoversationPublicly(allowPrompt);
            }}
          >
            {t('modals.shareConv.create')}
          </Button>
        )
      }
    >
      <div className="flex flex-col gap-2">
        {error && (
          <Alert variant="destructive">
            <AlertDescription>{error}</AlertDescription>
          </Alert>
        )}
        <SettingRow
          label={t('modals.shareConv.option')}
          htmlFor={promptSwitchId}
        >
          <Switch
            id={promptSwitchId}
            checked={allowPrompt}
            onCheckedChange={togglePromptPermission}
          />
        </SettingRow>
        {allowPrompt && (
          <FormField
            label={t('modals.createAPIKey.sourceDoc')}
            className="mt-4"
          >
            <Select
              value={sourcePath?.value}
              onValueChange={(value) => {
                const opt = extractDocPaths(sourceDocs ?? []).find(
                  (o) => o.value === value,
                );
                if (!opt) return;
                setSourcePath(opt);
                resetLink();
              }}
            >
              <SelectTrigger className="w-full" size="field">
                <SelectValue placeholder={t('modals.createAPIKey.sourceDoc')} />
              </SelectTrigger>
              <SelectContent>
                {extractDocPaths(sourceDocs ?? []).map((opt) => (
                  <SelectItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </FormField>
        )}
        {allowPrompt && (
          // A source's own "Chunks to retrieve" control; a source with
          // retrieval settings of its own keeps its own count.
          <SettingRow
            label={t('modals.shareConv.chunks')}
            description={t('modals.shareConv.chunksHint')}
            className="mb-4"
          >
            <Input
              type="number"
              min={1}
              max={MAX_SHARE_CHUNKS}
              className="w-24 text-right"
              value={chunksText}
              onChange={(e) => {
                setChunksText(e.target.value);
                const next = parseShareChunks(e.target.value);
                // Only a new count drops the link made for the old one.
                if (next === null || next === chunks) return;
                setChunks(next);
                resetLink();
              }}
              onBlur={() => setChunksText(String(chunks))}
            />
          </SettingRow>
        )}
        <span className="no-scrollbar border-border text-foreground w-full overflow-x-auto rounded-full border-2 px-4 py-3 whitespace-nowrap">
          {`${domain}/share/${identifier ?? '....'}`}
        </span>
      </div>
    </Modal>
  );
};
