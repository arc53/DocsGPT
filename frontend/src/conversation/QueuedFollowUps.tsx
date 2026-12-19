import { Compass, CornerDownRight } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { ACTIONS } from '../components/ui/actions';
import { Button } from '../components/ui/button';
import { IconButton } from '../components/ui/icon-button';
import { InlineMessage } from '../components/ui/inline-message';
import { StatusTag } from '../components/ui/status-mark';
import { Textarea } from '../components/ui/textarea';
import type { QueuedMessage, SteeringNote } from './conversationModels';

type QueuedFollowUpsProps = {
  /** "Ask next" messages, oldest first. */
  queued: QueuedMessage[];
  /** Instructions handed to the answer that is running. */
  steering: SteeringNote[];
  /** An answer is running: queued rows wait for it, steering rows to be read. */
  running: boolean;
  /**
   * The chat is switching (its URL is loading another one): leave the rows
   * visible, keep an edit in place, but let no control act on the previous
   * conversation.
   */
  disabled?: boolean;
  onEditingChange?: (id: string, editing: boolean) => void;
  onEdit: (id: string, text: string) => void;
  onRemove: (id: string) => void;
  /** Submit a queued message at the user's request. */
  onSendNow: (id: string) => void;
  onAskNext?: (id: string) => void;
};

/**
 * What the user lined up behind the answer that is running: instructions
 * already handed to it ("Steer now"), and messages waiting for it to finish
 * ("Ask next"). A queued message is not a sent one until the chat submits it,
 * so it stays editable and removable here.
 */
export default function QueuedFollowUps({
  queued,
  steering,
  running,
  disabled = false,
  onEditingChange,
  onEdit,
  onRemove,
  onSendNow,
  onAskNext,
}: QueuedFollowUpsProps) {
  const { t } = useTranslation();
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draft, setDraft] = useState('');
  const editingChangeRef = useRef(onEditingChange);
  editingChangeRef.current = onEditingChange;

  useEffect(() => {
    if (editingId) return () => editingChangeRef.current?.(editingId, false);
  }, [editingId]);

  if (queued.length === 0 && steering.length === 0) return null;

  const startEditing = (message: QueuedMessage) => {
    if (disabled) return;
    onEditingChange?.(message.id, true);
    setEditingId(message.id);
    setDraft(message.text);
  };

  const stopEditing = () => {
    setEditingId(null);
    setDraft('');
  };

  const outcomeLabel = (note: SteeringNote) =>
    note.applied
      ? t('conversation.runControls.steering.applied')
      : note.outcome === 'not_applied'
        ? t('conversation.runControls.steering.notApplied')
        : note.outcome === 'unconfirmed'
          ? t('conversation.runControls.steering.unconfirmed')
          : t('conversation.runControls.steering.waiting');

  return (
    <div className="border-border bg-card text-foreground flex max-h-44 w-full flex-col gap-2 overflow-y-auto rounded-2xl border px-3 py-2 text-sm">
      {steering.length > 0 && (
        <div className="flex flex-col gap-1">
          <span className="text-muted-foreground text-xs font-semibold">
            {t('conversation.runControls.steering.title')}
          </span>
          {steering.map((note) => (
            <div key={note.id} className="flex items-start gap-2">
              <Compass
                className="text-muted-foreground mt-0.5 size-3.5 shrink-0"
                aria-hidden="true"
              />
              <span className="min-w-0 flex-1 break-words">{note.text}</span>
              <StatusTag
                level={note.applied ? 'success' : 'warning'}
                label={outcomeLabel(note)}
              />
              {onAskNext &&
                note.text &&
                !note.applied &&
                note.outcome === 'not_applied' && (
                  <Button
                    variant="outline"
                    place="row"
                    disabled={disabled}
                    onClick={() => onAskNext(note.id)}
                  >
                    {t('conversation.runControls.askNext')}
                  </Button>
                )}
            </div>
          ))}
          {/* A dedicated polite live region: outcomes change in place while
              the row itself holds edit/remove controls, so announcing the row
              would also announce those controls. */}
          <div className="sr-only" role="status" aria-live="polite">
            {steering.map((note) => (
              <span key={note.id}>
                {note.text}: {outcomeLabel(note)}.{' '}
              </span>
            ))}
          </div>
        </div>
      )}

      {queued.length > 0 && (
        <div className="flex flex-col gap-1">
          <span className="text-muted-foreground text-xs font-semibold">
            {t('conversation.runControls.queue.title')}
          </span>
          {queued.map((message) => (
            <div key={message.id} className="flex items-start gap-2">
              <CornerDownRight
                className="text-muted-foreground mt-0.5 size-3.5 shrink-0"
                aria-hidden="true"
              />
              {editingId === message.id ? (
                <form
                  className="flex min-w-0 flex-1 flex-col gap-1"
                  onSubmit={(event) => {
                    event.preventDefault();
                    if (disabled || !draft.trim()) return;
                    onEdit(message.id, draft);
                    stopEditing();
                  }}
                >
                  <Textarea
                    value={draft}
                    autoFocus
                    rows={2}
                    size="sm"
                    resize="none"
                    aria-label={t('conversation.runControls.queue.placeholder')}
                    placeholder={t(
                      'conversation.runControls.queue.placeholder',
                    )}
                    onChange={(event) => setDraft(event.target.value)}
                  />
                  <div className="flex items-center gap-1">
                    <Button
                      type="submit"
                      variant="outline"
                      place="row"
                      disabled={disabled || !draft.trim()}
                    >
                      {t('conversation.runControls.queue.save')}
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      place="row"
                      onClick={stopEditing}
                      disabled={disabled}
                    >
                      {t('conversation.runControls.queue.cancel')}
                    </Button>
                  </div>
                </form>
              ) : (
                <>
                  <div className="min-w-0 flex-1 break-words">
                    {message.text}
                    {message.error && (
                      <InlineMessage level="danger">
                        {message.error}
                      </InlineMessage>
                    )}
                    {message.uncertain && (
                      <span className="text-muted-foreground block text-xs">
                        {t('conversation.runControls.queue.uncertain')}
                      </span>
                    )}
                  </div>
                  <div className="flex shrink-0 items-center gap-0.5">
                    {(!running || message.uncertain) && (
                      <Button
                        type="button"
                        variant="link"
                        size="text"
                        onClick={() => onSendNow(message.id)}
                        disabled={disabled}
                      >
                        {t('conversation.runControls.queue.sendNow')}
                      </Button>
                    )}
                    <IconButton
                      label={t('conversation.runControls.queue.edit')}
                      icon={ACTIONS.edit.icon}
                      variant="ghost-muted"
                      place="row"
                      onClick={() => startEditing(message)}
                      disabled={disabled}
                    />
                    <IconButton
                      label={t('conversation.runControls.queue.remove')}
                      icon={ACTIONS.remove.icon}
                      variant="ghost-destructive"
                      place="row"
                      onClick={() => {
                        if (disabled) return;
                        if (editingId === message.id) stopEditing();
                        onRemove(message.id);
                      }}
                      disabled={disabled}
                    />
                  </div>
                </>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}
