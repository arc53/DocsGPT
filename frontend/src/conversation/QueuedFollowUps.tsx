import { Compass, CornerDownRight, Pencil, X } from 'lucide-react';
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import { Badge } from '../components/ui/badge';
import { Button } from '../components/ui/button';
import { IconButton } from '../components/ui/icon-button';
import { Textarea } from '../components/ui/textarea';
import type { QueuedMessage, SteeringNote } from './conversationModels';

type QueuedFollowUpsProps = {
  /** "Ask next" messages, oldest first. */
  queued: QueuedMessage[];
  /** Instructions handed to the answer that is running. */
  steering: SteeringNote[];
  /** An answer is running: queued rows wait for it, steering rows to be read. */
  running: boolean;
  onEditingChange?: (id: string, editing: boolean) => void;
  onEdit: (id: string, text: string) => void;
  onRemove: (id: string) => void;
  /** Start a queued message now, while no answer runs. */
  onSendNow: (id: string) => void;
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
  onEditingChange,
  onEdit,
  onRemove,
  onSendNow,
}: QueuedFollowUpsProps) {
  const { t } = useTranslation();
  const [editingId, setEditingId] = useState<string | null>(null);
  const [draft, setDraft] = useState('');

  useEffect(() => {
    if (editingId) return () => onEditingChange?.(editingId, false);
  }, [editingId, onEditingChange]);

  if (queued.length === 0 && steering.length === 0) return null;

  const startEditing = (message: QueuedMessage) => {
    onEditingChange?.(message.id, true);
    setEditingId(message.id);
    setDraft(message.text);
  };

  const stopEditing = () => {
    setEditingId(null);
    setDraft('');
  };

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
              <Badge
                role="status"
                variant={note.applied ? 'success' : 'warning'}
              >
                {note.applied
                  ? t('conversation.runControls.steering.applied')
                  : note.outcome === 'not_applied'
                    ? t('conversation.runControls.steering.notApplied')
                    : note.outcome === 'unconfirmed'
                      ? t('conversation.runControls.steering.unconfirmed')
                      : t('conversation.runControls.steering.waiting')}
              </Badge>
            </div>
          ))}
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
                    if (!draft.trim()) return;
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
                      variant="secondary"
                      size="xs"
                      disabled={!draft.trim()}
                    >
                      {t('conversation.runControls.queue.save')}
                    </Button>
                    <Button
                      type="button"
                      variant="ghost"
                      size="xs"
                      onClick={stopEditing}
                    >
                      {t('conversation.runControls.queue.cancel')}
                    </Button>
                  </div>
                </form>
              ) : (
                <>
                  <span className="min-w-0 flex-1 break-words">
                    {message.text}
                  </span>
                  <div className="flex shrink-0 items-center gap-0.5">
                    {!running && (
                      <Button
                        type="button"
                        variant="link"
                        size="text"
                        onClick={() => onSendNow(message.id)}
                      >
                        {t('conversation.runControls.queue.sendNow')}
                      </Button>
                    )}
                    <IconButton
                      label={t('conversation.runControls.queue.edit')}
                      icon={Pencil}
                      variant="ghost-muted"
                      size="icon-xs"
                      onClick={() => startEditing(message)}
                    />
                    <IconButton
                      label={t('conversation.runControls.queue.remove')}
                      icon={X}
                      variant="ghost-destructive"
                      size="icon-xs"
                      onClick={() => {
                        if (editingId === message.id) stopEditing();
                        onRemove(message.id);
                      }}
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
