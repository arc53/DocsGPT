import { Plus } from 'lucide-react';
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useSelector } from 'react-redux';

import { Alert, AlertAction, AlertDescription } from '@/components/ui/alert';
import { Button } from '@/components/ui/button';
import { LoadingState } from '@/components/ui/loading-state';

import {
  analyticsOf,
  nameTaken,
  topicCapacity,
  usesTopicFolders,
} from '../../agents/analyticsConfig';
import {
  useTopicFields,
  type TopicText,
} from '../../agents/components/useTopicFields';
import { useTopicFolders } from '../../agents/hooks/useTopicFolders';
import type { Agent } from '../../agents/types';
import { selectToken } from '../../preferences/preferenceSlice';
import type { DiscoveredTopic } from '../types';
import { useAnalyticsAvailability } from './useAnalyticsAvailability';

export type PromoteError =
  'topic_limit' | 'name_taken' | 'stale_write' | 'failed';

export type Promotion = Partial<TopicText> & {
  expected_displaced_folder: string | null;
};

/** Editors see what adding the topic will change before the agent is saved. */
export default function TopicPromotion({
  agentId,
  agent,
  topic,
  pending,
  error,
  onPromote,
}: {
  agentId: string;
  agent: Agent;
  topic: DiscoveredTopic;
  pending: boolean;
  error?: PromoteError;
  onPromote: (promotion: Promotion) => void;
}) {
  const { t } = useTranslation();
  const k = (key: string) => `settings.analytics.discovered.promote.${key}`;
  const token = useSelector(selectToken);
  const { maxTopics } = useAnalyticsAvailability();
  // The first source may have been attached since the agent was loaded.
  const previewConflict = error === 'stale_write' || error === 'name_taken';
  const { folders, loading, failed, retry } = useTopicFolders(
    agentId,
    token,
    previewConflict || usesTopicFolders(agent),
    agent.updated_at,
  );
  const config = analyticsOf(agent.config?.analytics);
  const { takenNames, onePickRoom, onePickCount, pushesOut } = topicCapacity(
    folders ?? [],
    config,
    maxTopics,
  );
  // The naming job can finish while an editor is typing in this panel.
  const [startedUnnamed] = useState(!topic.name);
  const [override, setOverride] = useState<string>();
  // A new folder can claim a name between the preview and the save. Keep
  // the rejected name unavailable while the editor corrects it here.
  const rejected = error === 'name_taken' ? (override ?? topic.name) : null;
  const editing =
    startedUnnamed ||
    !topic.name ||
    !!override ||
    !!rejected ||
    nameTaken(topic.name, takenNames);
  const { fields, draft, nameRef } = useTopicFields({
    initial: topic,
    others: rejected ? [...takenNames, rejected] : takenNames,
    overlap: false,
    disabled: pending,
    labelSurface: 'background',
    takenMessage: t(k('errors.name_taken')),
  });
  const submitted = useRef(false);
  const confirmation = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!previewConflict) return;
    // A source can change the preview without changing the agent record.
    // Keep the draft in place while we read the new options.
    if (rejected) nameRef.current?.focus();
    retry();
  }, [nameRef, rejected, previewConflict, retry]);
  useEffect(() => {
    // The submit button leaves the panel on success. Keep keyboard focus
    // on the confirmation, including when it is below the fold on a phone.
    if (submitted.current && topic.promoted_topic_id)
      confirmation.current?.focus();
  }, [topic.promoted_topic_id]);

  // The promotion is confirmed before the updated agent arrives. Count the
  // new option once across both reads.
  const saved = config.topics.some(
    (item) => item.id === topic.promoted_topic_id,
  );
  const single = !loading && !failed && onePickCount + (saved ? 0 : 1) === 1;
  const singleNote = t('agents.form.analytics.notes.single');
  if (topic.promoted_topic_id)
    return (
      <Alert variant="success" ref={confirmation} tabIndex={-1}>
        <AlertDescription>
          {t(k('done'))}
          {single && <> {singleNote}</>}
        </AlertDescription>
      </Alert>
    );

  if (loading && !previewConflict)
    return <LoadingState fill="block" size="sm" />;
  if (failed)
    return (
      <Alert variant="destructive">
        <AlertDescription>
          <p>
            {t('agents.form.analytics.notes.foldersFailed')}{' '}
            <AlertAction onClick={retry}>{t('retry')}</AlertAction>
          </p>
        </AlertDescription>
      </Alert>
    );

  const full = onePickRoom === 0 || error === 'topic_limit';
  const [displaced] = pushesOut(1);
  const problem = full ? 'topic_limit' : error === 'name_taken' ? null : error;
  return (
    <form
      className="flex flex-col gap-3"
      tabIndex={-1}
      noValidate
      onSubmit={(event) => {
        event.preventDefault();
        if (full || pending || loading || !draft) return;
        // Disabling the focused input or button would send focus to the page.
        event.currentTarget.focus({ preventScroll: true });
        submitted.current = true;
        if (editing) setOverride(draft.name);
        onPromote({
          expected_displaced_folder: displaced ?? null,
          ...(editing ? draft : {}),
        });
      }}
    >
      {!full && (
        <p className="text-muted-foreground text-sm">
          {single ? singleNote : t(k('description'))}
        </p>
      )}
      {!full && editing && <div className="flex flex-col gap-5">{fields}</div>}
      {!full && displaced && (
        <Alert variant="warning" role="note">
          <AlertDescription className="wrap-anywhere">
            {t(k('displaces'), {
              name: displaced,
              interpolation: { escapeValue: false },
            })}
          </AlertDescription>
        </Alert>
      )}
      {problem && (
        <Alert variant="destructive">
          <AlertDescription>{t(k(`errors.${problem}`))}</AlertDescription>
        </Alert>
      )}
      <div>
        <Button
          type="submit"
          variant="outline"
          place="form"
          loading={pending || loading}
          disabled={full || !draft}
        >
          <Plus />
          {t(k('button'))}
        </Button>
      </div>
    </form>
  );
}
