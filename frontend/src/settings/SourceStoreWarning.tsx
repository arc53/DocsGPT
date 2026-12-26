import { useTranslation } from 'react-i18next';

import {
  Alert,
  AlertAction,
  AlertDescription,
  AlertTitle,
} from '../components/ui/alert';
import type { Doc } from '../models/misc';
import { storeUnchecked } from './sourceKinds';

const guide =
  'https://docs.docsgpt.cloud/Deploying/Vector-Stores#rebuild-a-source-after-changing-stores';

/** The same destination and cost warning before a settings change and when confirming it. */
export default function SourceStoreWarning({
  change,
  confirming = false,
  onSettings,
  className,
}: {
  change: NonNullable<Doc['vector_store_mismatch']>;
  confirming?: boolean;
  onSettings?: (() => void) | null;
  className?: string;
}) {
  const { t } = useTranslation();
  if (storeUnchecked(change))
    return (
      <Alert
        variant="warning"
        role="note"
        className={className}
        data-store-change
      >
        <AlertTitle>{t('settings.sources.storeChange.unchecked')}</AlertTitle>
        <AlertDescription>
          <p>{t('settings.sources.storeChange.uncheckedHelp')}</p>
        </AlertDescription>
      </Alert>
    );
  return (
    <Alert
      variant="warning"
      role="note"
      className={className}
      data-store-change
    >
      <AlertTitle>
        {t('settings.sources.storeChange.paused', change)}
      </AlertTitle>
      <AlertDescription>
        <p>
          {confirming
            ? t('settings.sources.storeChange.confirm', change)
            : t('settings.sources.storeChange.instructions')}{' '}
          {onSettings && (
            <AlertAction onClick={onSettings}>
              {t('settings.sources.editConfig')}
            </AlertAction>
          )}
        </p>
        <p>
          {t('settings.sources.storeChange.risks', change)}{' '}
          <AlertAction asChild>
            <a href={guide} target="_blank" rel="noopener noreferrer">
              {t('settings.sources.storeChange.guide')}
            </a>
          </AlertAction>
        </p>
      </AlertDescription>
    </Alert>
  );
}
